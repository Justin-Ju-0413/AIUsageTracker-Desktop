"""Build a portable overlay ZIP and its release metadata from an explicit allowlist."""

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "overlay"))
from ota_release import BOOTSTRAP_API, MANIFEST_NAME, RUNTIME_REQUIRED, version_key  # noqa: E402

FILES = (
    "LICENSE",
    "CHANGELOG.md",
    "README.md",
    "docs/assets/dashboard-demo.png",
    "docs/release.md",
    "overlay/claude_collector.py",
    "overlay/claude_daemon.py",
    "overlay/codex_check.py",
    "overlay/dashboard.html",
    "overlay/dashboard.py",
    "overlay/launch.pyw",
    "overlay/logo.png",
    "overlay/monitor_backup.py",
    "overlay/ota_release.py",
    "overlay/ota_state.py",
    "overlay/start-monitor.vbs",
    "overlay/start-silent.vbs",
    "overlay/update_ui.js",
    "overlay/usage_charts.js",
    "overlay/widget_host.py",
    "tools/demo.py",
    "upstream/LICENSE",
)
VERSION_PATTERN = r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:-[0-9A-Za-z]+(?:[.-][0-9A-Za-z]+)*)?"
RELEASE_MANIFEST_ASSET = "update-manifest.json"


def build_package(version, output_dir):
    if not re.fullmatch(VERSION_PATTERN, version):
        raise ValueError("Version must be a tag such as v0.1.0 or v0.1.0-rc.1")

    entries = {}
    for name in FILES:
        source = ROOT / name
        if not source.is_file() or source.is_symlink() or not source.resolve().is_relative_to(ROOT):
            raise ValueError(f"Missing or unsafe release input: {name}")
        contents = source.read_bytes()
        if source.suffix != ".png":
            # Windows and Unix checkouts can have different Git line endings.
            contents = contents.replace(b"\r\n", b"\n")
        entries[name] = contents

    entries["VERSION"] = f"{version}\n".encode("ascii")
    if "-" not in version:
        version_key(version)
        metadata = {
            "schema": 1,
            "version": version,
            "platform": "windows-x64",
            "bootstrap_api": BOOTSTRAP_API,
            "files": {name: hashlib.sha256(entries[f"overlay/{name}"]).hexdigest() for name in sorted(RUNTIME_REQUIRED)},
        }
        entries[f"overlay/{MANIFEST_NAME}"] = (json.dumps(metadata, sort_keys=True, indent=2) + "\n").encode("utf-8")

    output_dir.mkdir(parents=True, exist_ok=True)
    archive_path = output_dir / f"AIUsageTracker-Desktop-{version}-windows-x64-overlay.zip"
    with ZipFile(archive_path, "w") as archive:
        for name, contents in entries.items():
            member = ZipInfo(name)
            member.create_system = 3
            member.external_attr = 0o100644 << 16
            # Fixed timestamps and no compressor dependencies keep the archive reproducible.
            archive.writestr(member, contents, compress_type=ZIP_STORED)

    digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    checksum_path = archive_path.with_suffix(".zip.sha256")
    checksum_path.write_bytes(f"{digest}  {archive_path.name}\n".encode("ascii"))
    if "-" not in version:
        release_manifest = {
            "schema": 1, "version": version, "platform": "windows-x64", "bootstrap_api": BOOTSTRAP_API,
            "size": archive_path.stat().st_size, "sha256": digest,
        }
        (output_dir / RELEASE_MANIFEST_ASSET).write_bytes(
            (json.dumps(release_manifest, sort_keys=True, indent=2) + "\n").encode("ascii")
        )
    return archive_path, checksum_path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", default=(ROOT / "VERSION").read_text(encoding="utf-8").strip(),
                        help="Release tag (defaults to VERSION).")
    parser.add_argument("--output-dir", required=True, type=Path, help="Directory for the ZIP and release metadata.")
    args = parser.parse_args()
    try:
        archive, checksum = build_package(args.version, args.output_dir)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(archive.resolve())
    print(checksum.resolve())
    if "-" not in args.version:
        print(archive.with_name(RELEASE_MANIFEST_ASSET).resolve())


if __name__ == "__main__":
    main()
