import hashlib
import io
import json
import stat
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request
from zipfile import ZipFile, ZipInfo

from overlay.ota_release import (
    BOOTSTRAP_API,
    LATEST_URL,
    MANIFEST_NAME,
    RELEASES_URL,
    RUNTIME_REQUIRED,
    IncompatibleRelease,
    RateLimited,
    ReleaseError,
    ReleaseSource,
    _GitHubRedirect,
    read_manifest,
    verify_runtime,
    version_key,
)


TAG = "v0.2.1"
ZIP_NAME = f"AIUsageTracker-Desktop-{TAG}-windows-x64-overlay.zip"
ZIP_URL = f"{RELEASES_URL}/download/{TAG}/{ZIP_NAME}"
CHECKSUM_URL = ZIP_URL + ".sha256"


class Response(io.BytesIO):
    def __init__(self, data, url):
        super().__init__(data)
        self.url = url

    def geturl(self):
        return self.url


class FakeOpener:
    def __init__(self, replies):
        self.replies = replies
        self.requests = []

    def open(self, request, timeout):
        self.requests.append((request, timeout))
        value = self.replies[request.full_url]
        if isinstance(value, Exception):
            raise value
        if isinstance(value, bytes):
            value = Response(value, request.full_url)
        return value


def make_manifest(names=None, **overrides):
    if names is None:
        names = RUNTIME_REQUIRED
    manifest = {
        "schema": 1, "version": TAG, "platform": "windows-x64", "bootstrap_api": BOOTSTRAP_API,
        "files": {name: hashlib.sha256(name.encode()).hexdigest() for name in sorted(names)},
    }
    manifest.update(overrides)
    return manifest


def make_zip(*, manifest=None, extra=None, replacements=None):
    if manifest is None:
        manifest = make_manifest()
    replacements = replacements or {}
    payload = io.BytesIO()
    with ZipFile(payload, "w") as archive:
        archive.writestr(f"overlay/{MANIFEST_NAME}", json.dumps(manifest))
        for name in sorted(RUNTIME_REQUIRED):
            archive.writestr(f"overlay/{name}", replacements.get(name, name.encode()))
        archive.writestr("README.md", b"A safe package-only file")
        if extra is not None:
            archive.writestr(extra, b"ignored")
    return payload.getvalue()


def make_source(payload, *, metadata=None, checksum=None, download=None):
    digest = hashlib.sha256(payload).hexdigest()
    if checksum is None:
        checksum = f"{digest}  {ZIP_NAME}\n".encode()
    release = {
        "tag_name": TAG, "draft": False, "prerelease": False, "body": "Example release\nNew in this version.",
        "assets": [
            {"name": ZIP_NAME, "state": "uploaded", "size": len(payload),
             "browser_download_url": ZIP_URL, "digest": "sha256:" + digest},
            {"name": ZIP_NAME + ".sha256", "state": "uploaded", "size": len(checksum),
             "browser_download_url": CHECKSUM_URL},
        ],
    }
    if metadata is not None:
        metadata(release)
    return ReleaseSource(FakeOpener({
        LATEST_URL: json.dumps(release).encode(), CHECKSUM_URL: checksum,
        ZIP_URL: payload if download is None else download,
    }))


class ReleaseSourceTests(unittest.TestCase):
    def test_stable_versions_compare_numerically(self):
        self.assertGreater(version_key("v0.10.0"), version_key("v0.9.9"))
        for tag in ("0.2.1", "v01.2.3", "v1.2.3-rc.1", "v1.2.3+build", "v1.2.3/next", "v１.2.3", None):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                version_key(tag)

    def test_latest_ignores_draft_prerelease_and_nonstable_tag(self):
        for fields in ({"draft": True}, {"prerelease": True}, {"tag_name": "v0.2.1-rc.1"}):
            with self.subTest(fields=fields):
                source = make_source(b"zip", metadata=lambda release: release.update(fields))
                self.assertIsNone(source.latest())
                self.assertEqual(len(source.opener.requests), 1)

    def test_latest_requires_trusted_asset_url_and_digest(self):
        invalid_fields = {"browser_download_url": "https://other.example/asset", "digest": None, "state": "starter"}
        for field, value in invalid_fields.items():
            with self.subTest(field=field):
                source = make_source(b"zip", metadata=lambda release: release["assets"][0].update({field: value}))
                with self.assertRaises(IncompatibleRelease) as error:
                    source.latest()
                self.assertEqual(error.exception.url, f"{RELEASES_URL}/tag/{TAG}")
                self.assertEqual(error.exception.version, TAG)

    def test_rate_limit_is_reported_for_manual_and_background_backoff(self):
        for code, headers in ((429, {"Retry-After": "180"}),
                              (403, {"Retry-After": "180", "X-RateLimit-Remaining": "0"})):
            with self.subTest(code=code), self.assertRaises(RateLimited) as error:
                response = HTTPError(LATEST_URL, code, "limited", headers, io.BytesIO())
                ReleaseSource(FakeOpener({LATEST_URL: response})).latest()
            self.assertEqual(error.exception.retry_after, 180)

    def test_stable_release_missing_is_treated_as_no_notification(self):
        response = HTTPError(LATEST_URL, 404, "not found", {}, io.BytesIO())
        self.assertIsNone(ReleaseSource(FakeOpener({LATEST_URL: response})).latest())

    def test_offline_checks_and_downloads_fail_cleanly(self):
        source = ReleaseSource(FakeOpener({LATEST_URL: URLError("network unavailable")}))
        with self.assertRaises(ReleaseError):
            source.latest()
        source = make_source(make_zip(), download=TimeoutError("transfer stalled"))
        with tempfile.TemporaryDirectory() as path:
            destination = Path(path).resolve() / "runtime"
            destination.mkdir()
            with self.assertRaises(ReleaseError):
                source.stage(source.latest(), destination)
            self.assertEqual(list(destination.iterdir()), [])

    def test_redirects_allow_only_https_github_asset_hosts(self):
        redirect = _GitHubRedirect()
        github_asset = "https://release-assets.githubusercontent.com/example?token=test"
        self.assertEqual(redirect.redirect_request(Request(ZIP_URL), None, 302, "", {}, github_asset).full_url,
                         github_asset)
        for original, target in ((LATEST_URL, github_asset),
                                 (ZIP_URL, "http://release-assets.githubusercontent.com/example"),
                                 (ZIP_URL, "https://release-assets.githubusercontent.com.other.example/example"),
                                 (ZIP_URL, "https://account@release-assets.githubusercontent.com/example"),
                                 (ZIP_URL, "https://release-assets.githubusercontent.com:8080/example")):
            with self.subTest(target=target), self.assertRaises(ReleaseError):
                redirect.redirect_request(Request(original), None, 302, "", {}, target)

    def test_only_verified_runtime_files_are_written(self):
        source = make_source(make_zip())
        release = source.latest()
        self.assertEqual(release["version"], TAG)
        self.assertEqual(release["url"], f"{RELEASES_URL}/tag/{TAG}")
        self.assertIn("Example release", release["notes"])
        with tempfile.TemporaryDirectory() as path:
            destination = Path(path).resolve() / "runtime"
            destination.mkdir()
            manifest = source.stage(release, destination)
            self.assertEqual({item.name for item in destination.iterdir()}, {*RUNTIME_REQUIRED, MANIFEST_NAME})
            self.assertEqual(manifest, verify_runtime(destination))
            self.assertEqual(manifest, read_manifest(destination / MANIFEST_NAME))
            (destination / "dashboard.html").write_text("modified", encoding="utf-8")
            with self.assertRaises(ReleaseError):
                verify_runtime(destination)
        self.assertEqual([request.full_url for request, _ in source.opener.requests],
                         [LATEST_URL, CHECKSUM_URL, ZIP_URL])
        self.assertTrue(all(not request.has_header("Authorization") for request, _ in source.opener.requests))

    def test_bad_checksum_or_zip_digest_leaves_destination_empty(self):
        payload = make_zip()
        sources = (make_source(payload, checksum=f"{'0' * 64}  {ZIP_NAME}\n".encode()),
                   make_source(payload, download=bytes([payload[0] ^ 1]) + payload[1:]))
        for source in sources:
            with self.subTest(source=source), tempfile.TemporaryDirectory() as path:
                destination = Path(path).resolve() / "runtime"
                destination.mkdir()
                with self.assertRaises(ReleaseError):
                    source.stage(source.latest(), destination)
                self.assertEqual(list(destination.iterdir()), [])

    def test_bad_names_and_zip_symlinks_are_rejected_even_when_not_extracted(self):
        symlink = ZipInfo("docs/link")
        symlink.create_system = 3
        symlink.external_attr = (stat.S_IFLNK | 0o777) << 16
        for entry in ("../escaped.txt", "docs/CON.txt", "overlay/DASHBOARD.py", "C:/file", "docs/file.", symlink):
            with self.subTest(entry=entry), tempfile.TemporaryDirectory() as path:
                source = make_source(make_zip(extra=entry))
                destination = Path(path).resolve() / "runtime"
                destination.mkdir()
                with self.assertRaises(ReleaseError):
                    source.stage(source.latest(), destination)
                self.assertEqual(list(destination.iterdir()), [])

    def test_wrong_release_manifest_and_tampered_runtime_are_rejected_before_extraction(self):
        cases = (make_zip(manifest=make_manifest(version="v0.2.0")),
                 make_zip(manifest=make_manifest(names={*RUNTIME_REQUIRED, "otherwise.py"})),
                 make_zip(replacements={"dashboard.py": b"different"}))
        for payload in cases:
            with tempfile.TemporaryDirectory() as path:
                source = make_source(payload)
                destination = Path(path).resolve() / "runtime"
                destination.mkdir()
                with self.assertRaises(ReleaseError):
                    source.stage(source.latest(), destination)
                self.assertEqual(list(destination.iterdir()), [])

    def test_future_bootstrap_protocol_preserves_manual_install_details(self):
        source = make_source(make_zip(manifest=make_manifest(bootstrap_api=BOOTSTRAP_API + 1)))
        with tempfile.TemporaryDirectory() as path:
            destination = Path(path).resolve() / "runtime"
            destination.mkdir()
            with self.assertRaises(IncompatibleRelease) as error:
                source.stage(source.latest(), destination)
            self.assertEqual(error.exception.url, f"{RELEASES_URL}/tag/{TAG}")
            self.assertIn("Example release", error.exception.notes)
            self.assertEqual(list(destination.iterdir()), [])
