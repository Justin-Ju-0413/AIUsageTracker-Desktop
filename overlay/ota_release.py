"""Read the project's stable GitHub releases and stage verified OTA assets."""

import hashlib
import io
import json
import os
import re
import stat
import time
import zlib
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile


REPOSITORY = "Justin-Ju-0413/AIUsageTracker-Desktop"
RELEASES_URL = f"https://github.com/{REPOSITORY}/releases"
LATEST_URL = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
ASSET_HOSTS = {"release-assets.githubusercontent.com", "objects.githubusercontent.com"}
MANIFEST_NAME = "ota_manifest.json"
BOOTSTRAP_API = 1
RUNTIME_REQUIRED = frozenset({
    "dashboard.py", "dashboard.html", "usage_charts.js", "logo.png", "codex_check.py", "update_ui.js",
})
MAX_ARCHIVE_SIZE = 16 * 1024 * 1024
MAX_EXPANDED_SIZE = 32 * 1024 * 1024
MAX_ENTRY_SIZE = 8 * 1024 * 1024
MAX_MANIFEST_SIZE = 16 * 1024
MAX_METADATA_SIZE = 512 * 1024
MAX_CHECKSUM_SIZE = 1024
MAX_NOTES_LENGTH = 6000
VERSION_PATTERN = re.compile(r"v(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")
DIGEST_PATTERN = re.compile(r"[0-9a-f]{64}")
PATH_PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}")
RESERVED_PATH_PART = re.compile(r"(?:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])(?:\..*)?", re.IGNORECASE)


class ReleaseError(ValueError):
    """The official update could not be obtained or verified."""


class IncompatibleRelease(ReleaseError):
    def __init__(self, version=None, notes=""):
        super().__init__("此版本需要手动下载安装。")
        self.version = version
        self.notes = notes
        self.url = f"{RELEASES_URL}/tag/{version}" if version is not None else RELEASES_URL


class RateLimited(ReleaseError):
    def __init__(self, retry_after):
        super().__init__("GitHub 暂时限制了更新检查，请稍后重试。")
        self.retry_after = retry_after


def version_key(tag):
    match = VERSION_PATTERN.fullmatch(tag) if isinstance(tag, str) else None
    if not match:
        raise ValueError("Expected a stable version tag such as v0.2.0")
    return tuple(map(int, match.groups()))


def _read_bounded(stream, limit):
    received = bytearray()
    deadline = time.monotonic() + 25
    read = getattr(stream, "read1", stream.read)
    while len(received) <= limit:
        if time.monotonic() >= deadline:
            raise ReleaseError("读取更新文件超时。")
        chunk = read(min(65536, limit + 1 - len(received)))
        if not chunk:
            return bytes(received)
        received.extend(chunk)
    raise ReleaseError("更新文件超过大小限制。")


def _unique_json(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ReleaseError("更新清单包含重复字段。")
    return result


def _read_json(raw):
    try:
        return json.loads(raw, object_pairs_hook=_unique_json)
    except ReleaseError:
        raise
    except (ValueError, RecursionError) as error:
        raise ReleaseError("更新清单不是有效的 JSON。") from error


def _parse_manifest(raw):
    manifest = _read_json(raw)
    keys = {"schema", "version", "platform", "bootstrap_api", "files"}
    if not isinstance(manifest, dict) or not keys <= manifest.keys():
        raise ReleaseError("更新清单缺少必需字段。")
    try:
        version_key(manifest["version"])
    except ValueError as error:
        raise ReleaseError("更新清单中的版本无效。") from error
    if (type(manifest["schema"]) is not int or type(manifest["bootstrap_api"]) is not int
            or manifest["platform"] != "windows-x64"):
        raise ReleaseError("更新清单的格式无效。")
    if manifest["schema"] != 1 or manifest["bootstrap_api"] != BOOTSTRAP_API:
        raise IncompatibleRelease(manifest["version"])
    files = manifest["files"]
    if (manifest.keys() != keys or not isinstance(files, dict) or files.keys() != RUNTIME_REQUIRED
            or not all(isinstance(digest, str) and DIGEST_PATTERN.fullmatch(digest) for digest in files.values())):
        raise ReleaseError("更新清单的文件列表无效。")
    return manifest


def _plain_path(path, required_type):
    info = path.lstat()
    reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if reparse or not required_type(info.st_mode) or path.resolve(strict=True) != path.absolute():
        raise ReleaseError("更新目录或文件不是可验证的普通路径。")
    return info


def read_manifest(path):
    """Read and validate the metadata without opening its runtime files."""
    path = Path(path)
    _plain_path(path, stat.S_ISREG)
    with path.open("rb") as stream:
        return _parse_manifest(_read_bounded(stream, MAX_MANIFEST_SIZE))


def verify_runtime(directory):
    """Validate a deployed manifest and each runtime file before switching slots."""
    directory = Path(directory)
    _plain_path(directory, stat.S_ISDIR)
    manifest = read_manifest(directory / MANIFEST_NAME)
    for name, digest in manifest["files"].items():
        path = directory / name
        if _plain_path(path, stat.S_ISREG).st_size > MAX_ENTRY_SIZE:
            raise ReleaseError("更新文件超过大小限制。")
        with path.open("rb") as stream:
            if hashlib.sha256(_read_bounded(stream, MAX_ENTRY_SIZE)).hexdigest() != digest:
                raise ReleaseError("更新文件校验失败。")
    return manifest


def _archive_name(version):
    return f"AIUsageTracker-Desktop-{version}-windows-x64-overlay.zip"


def _asset_url(version, name):
    return f"{RELEASES_URL}/download/{version}/{name}"


def _check_url(url, origin):
    if url == origin:
        return
    try:
        target = urlsplit(url)
        trusted = (origin != LATEST_URL and target.scheme == "https" and target.hostname in ASSET_HOSTS
                   and target.port in (None, 443) and target.username is None and target.password is None
                   and target.path.startswith("/") and not target.fragment)
    except (TypeError, ValueError):
        trusted = False
    if not trusted:
        raise ReleaseError("更新请求跳转到了不受信任的地址。")


class _GitHubRedirect(HTTPRedirectHandler):
    max_redirections = 4
    max_repeats = 1

    def redirect_request(self, request, response, status, message, headers, newurl):
        origin = getattr(request, "ota_origin", request.full_url)
        _check_url(newurl, origin)
        redirected = super().redirect_request(request, response, status, message, headers, newurl)
        if redirected is not None:
            redirected.ota_origin = origin
        return redirected


def _rate_limit_seconds(headers):
    retry_after = headers.get("Retry-After", "")
    reset_at = headers.get("X-RateLimit-Reset", "")
    if re.fullmatch(r"[0-9]{1,10}", retry_after):
        seconds = int(retry_after)
    elif re.fullmatch(r"[0-9]{1,10}", reset_at):
        seconds = int(reset_at) - int(time.time())
    else:
        seconds = 3600
    return min(86400, max(60, seconds))


def _archive_entries(archive):
    entries = {}
    folded = set()
    expanded = 0
    for entry in archive.infolist():
        name = entry.filename
        mode = stat.S_IFMT(entry.external_attr >> 16)
        if (name != entry.orig_filename or len(name) > 240 or name.casefold() in folded
                or any(not PATH_PART.fullmatch(part) or part.endswith(".") or RESERVED_PATH_PART.fullmatch(part)
                       for part in name.split("/"))
                or mode not in (0, stat.S_IFREG)
                or entry.external_attr & (stat.FILE_ATTRIBUTE_DIRECTORY | stat.FILE_ATTRIBUTE_REPARSE_POINT)
                or entry.flag_bits & 1 or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
                or entry.file_size > MAX_ENTRY_SIZE):
            raise ReleaseError("ZIP 含有不安全或不受支持的文件。")
        folded.add(name.casefold())
        expanded += entry.file_size
        entries[name] = entry
        if expanded > MAX_EXPANDED_SIZE or len(entries) > 128:
            raise ReleaseError("ZIP 解压后的内容超过大小限制。")
    return entries


def _verified_contents(payload, version):
    try:
        with ZipFile(io.BytesIO(payload)) as archive:
            entries = _archive_entries(archive)
            entry = entries.get(f"overlay/{MANIFEST_NAME}")
            if entry is None:
                raise IncompatibleRelease(version)
            if entry.file_size > MAX_MANIFEST_SIZE:
                raise ReleaseError("更新清单超过大小限制。")
            with archive.open(entry) as stream:
                raw_manifest = _read_bounded(stream, MAX_MANIFEST_SIZE)
            manifest = _parse_manifest(raw_manifest)
            if manifest["version"] != version:
                raise ReleaseError("更新清单与发布版本不一致。")
            contents = {MANIFEST_NAME: raw_manifest}
            for name, expected in manifest["files"].items():
                item = entries.get(f"overlay/{name}")
                if item is None:
                    raise ReleaseError("ZIP 缺少更新清单中的文件。")
                with archive.open(item) as stream:
                    data = _read_bounded(stream, MAX_ENTRY_SIZE)
                if hashlib.sha256(data).hexdigest() != expected:
                    raise ReleaseError("更新文件校验失败。")
                contents[name] = data
            return manifest, contents
    except (BadZipFile, RuntimeError, EOFError, zlib.error) as error:
        raise ReleaseError("下载的更新 ZIP 无法读取。") from error


class ReleaseSource:
    """Stable releases from a fixed public GitHub repository."""

    def __init__(self, opener=None):
        self.opener = opener if opener is not None else build_opener(_GitHubRedirect())

    def _download(self, url, limit, *, missing_ok=False):
        headers = {"Accept-Encoding": "identity", "User-Agent": "AIUsageTracker-Desktop-OTA/1"}
        if url == LATEST_URL:
            headers["Accept"] = "application/vnd.github+json"
        request = Request(url, headers=headers)
        try:
            with self.opener.open(request, timeout=8) as response:
                _check_url(response.geturl(), url)
                return _read_bounded(response, limit)
        except HTTPError as error:
            with error:
                if missing_ok and error.code == 404:
                    return None
                if error.code == 429 or (error.code == 403 and (
                        error.headers.get("X-RateLimit-Remaining") == "0" or error.headers.get("Retry-After"))):
                    raise RateLimited(_rate_limit_seconds(error.headers)) from error
            raise ReleaseError(f"GitHub 更新请求失败（HTTP {error.code}）。") from error
        except (OSError, HTTPException) as error:
            raise ReleaseError("无法连接 GitHub，请稍后重试。") from error

    def latest(self):
        fetched = self._download(LATEST_URL, MAX_METADATA_SIZE, missing_ok=True)
        if fetched is None:
            return None
        release = _read_json(fetched)
        if not isinstance(release, dict):
            raise ReleaseError("GitHub 发布信息格式无效。")
        if release.get("draft") is not False or release.get("prerelease") is not False:
            return None
        version = release.get("tag_name")
        try:
            version_key(version)
        except ValueError:
            return None
        notes = release.get("body")
        if isinstance(notes, str):
            notes = notes[:MAX_NOTES_LENGTH].encode("utf-8", errors="replace").decode()
        else:
            notes = ""
        archive_name = _archive_name(version)
        archive, checksum = self._assets(release.get("assets"), version, archive_name, notes)
        digest, size = archive.get("digest"), archive.get("size")
        if (not isinstance(digest, str) or not digest.startswith("sha256:") or not DIGEST_PATTERN.fullmatch(digest[7:])
                or type(size) is not int or not 0 < size <= MAX_ARCHIVE_SIZE
                or type(checksum.get("size")) is not int or not 0 < checksum["size"] <= MAX_CHECKSUM_SIZE):
            raise IncompatibleRelease(version, notes)
        return {"version": version, "url": f"{RELEASES_URL}/tag/{version}", "notes": notes,
                "digest": digest[7:], "size": size}

    @staticmethod
    def _assets(assets, version, archive_name, notes):
        if not isinstance(assets, list):
            raise IncompatibleRelease(version, notes)
        result = []
        for name in (archive_name, archive_name + ".sha256"):
            matches = [asset for asset in assets if isinstance(asset, dict) and asset.get("name") == name]
            if (len(matches) != 1 or matches[0].get("state") != "uploaded"
                    or matches[0].get("browser_download_url") != _asset_url(version, name)):
                raise IncompatibleRelease(version, notes)
            result.append(matches[0])
        return result

    def stage(self, release, destination):
        destination = Path(destination)
        _plain_path(destination, stat.S_ISDIR)
        if any(destination.iterdir()):
            raise ReleaseError("更新暂存目录必须为空。")
        version, digest, size = release["version"], release["digest"], release["size"]
        version_key(version)
        if (not isinstance(digest, str) or not DIGEST_PATTERN.fullmatch(digest)
                or type(size) is not int or not 0 < size <= MAX_ARCHIVE_SIZE):
            raise ReleaseError("更新资产信息无效。")
        archive_name = _archive_name(version)
        checksum = self._download(_asset_url(version, archive_name + ".sha256"), MAX_CHECKSUM_SIZE)
        expected = f"{digest}  {archive_name}".encode("ascii")
        if checksum.rstrip(b"\r\n") != expected:
            raise ReleaseError("发布的 SHA‑256 与 GitHub 资产摘要不一致。")
        payload = self._download(_asset_url(version, archive_name), size)
        if len(payload) != size or hashlib.sha256(payload).hexdigest() != digest:
            raise ReleaseError("下载的 ZIP 未通过 SHA‑256 校验。")
        try:
            manifest, contents = _verified_contents(payload, version)
        except IncompatibleRelease as error:
            raise IncompatibleRelease(version, release.get("notes", "")) from error
        _plain_path(destination, stat.S_ISDIR)
        for name, data in contents.items():
            with (destination / name).open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        return manifest
