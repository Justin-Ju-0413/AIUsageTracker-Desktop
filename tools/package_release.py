"""Build a portable overlay ZIP and its SHA-256 manifest from an explicit allowlist."""

import argparse
import hashlib
import re
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[1]
FILES = (
    "LICENSE",
    "README.md",
    "docs/assets/dashboard-demo.png",
    "docs/release.md",
    "overlay/codex_check.py",
    "overlay/dashboard.html",
    "overlay/dashboard.py",
    "overlay/launch.pyw",
    "overlay/logo.png",
    "overlay/monitor_backup.py",
    "overlay/start-monitor.vbs",
    "overlay/start-silent.vbs",
    "overlay/usage_charts.js",
    "overlay/widget_host.py",
    "tools/demo.py",
    "upstream/LICENSE",
)
VERSION_PATTERN = r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:-[0-9A-Za-z]+(?:[.-][0-9A-Za-z]+)*)?"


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
    return archive_path, checksum_path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True, help="Release tag, such as v0.1.0.")
    parser.add_argument("--output-dir", required=True, type=Path, help="Directory for the ZIP and checksum.")
    args = parser.parse_args()
    try:
        archive, checksum = build_package(args.version, args.output_dir)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(archive.resolve())
    print(checksum.resolve())


if __name__ == "__main__":
    main()
