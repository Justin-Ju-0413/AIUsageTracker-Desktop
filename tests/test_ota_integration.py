"""Exercise two real dashboard packages on a disposable loopback port."""

import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import date, timedelta
from email.message import Message
from http import HTTPStatus
from http.client import HTTPConnection
from unittest.mock import patch
from urllib.request import BaseHandler, ProxyHandler, build_opener
from urllib.response import addinfourl
from zipfile import ZipFile

from tools.package_release import RELEASE_MANIFEST_ASSET, build_package

import ota_state as ota
from dashboard import StaticReleaseSource
from ota_release import LATEST_URL, RELEASES_URL, IncompatibleRelease, RateLimited, ReleaseError, _GitHubRedirect


BASELINE = "v0.2.2"
TARGET = (Path(__file__).resolve().parents[1] / "VERSION").read_text(encoding="utf-8").strip()
LATEST_MANIFEST = f"{RELEASES_URL}/latest/download/{RELEASE_MANIFEST_ASSET}"
TAG_MANIFEST = f"{RELEASES_URL}/download/{TARGET}/{RELEASE_MANIFEST_ASSET}"
CDN_MANIFEST = "https://release-assets.githubusercontent.com/fixtures/manifest"
VALID_MANIFEST = {
    "schema": 1, "version": TARGET, "platform": "windows-x64", "bootstrap_api": 1, "size": 1024, "sha256": "a" * 64,
}


class GitHubFixture(BaseHandler):
    handler_order = 100

    def __init__(self, manifest):
        self.requests = []
        self.replies = {
            LATEST_MANIFEST: (302, {"Location": TAG_MANIFEST}, b""),
            TAG_MANIFEST: (302, {"Location": CDN_MANIFEST}, b""),
            CDN_MANIFEST: (200, {}, manifest),
        }

    def https_open(self, request):
        url = request.full_url
        self.requests.append(url)
        status, values, payload = self.replies[url]
        headers = Message()
        for name, value in values.items():
            headers[name] = value
        response = addinfourl(io.BytesIO(payload), headers, url, status)
        response.msg = HTTPStatus(status).phrase
        return response

    def opener(self, *handlers):
        return build_opener(ProxyHandler({}), self, *handlers)

    def source(self):
        source = StaticReleaseSource()
        source.github.opener = self.opener(_GitHubRedirect())
        return source


class StaticUpdateManifestTests(unittest.TestCase):
    def test_reads_the_static_asset_without_using_the_rest_api(self):
        fixture = GitHubFixture(json.dumps(VALID_MANIFEST).encode())
        with patch("dashboard.urllib.request.build_opener", side_effect=fixture.opener):
            release = fixture.source().latest()
        self.assertEqual(fixture.requests, [LATEST_MANIFEST, TAG_MANIFEST, CDN_MANIFEST])
        self.assertEqual(release, {
            "version": TARGET, "size": 1024, "digest": "a" * 64, "url": f"{RELEASES_URL}/tag/{TARGET}",
        })

    def test_legacy_release_fallback_only_for_missing_manifest(self):
        fixture = GitHubFixture(b"")
        fixture.replies[TAG_MANIFEST] = (404, {}, b"")
        old = "v0.2.0"
        archive = f"AIUsageTracker-Desktop-{old}-windows-x64-overlay.zip"
        fallback = {
            "tag_name": old, "draft": False, "prerelease": False,
            "assets": [
                {"name": name, "state": "uploaded", "size": 123, "digest": "sha256:" + "a" * 64,
                 "browser_download_url": f"{RELEASES_URL}/download/{old}/{name}"}
                for name in (archive, archive + ".sha256")
            ],
        }
        fixture.replies[LATEST_URL] = (200, {}, json.dumps(fallback).encode())
        with patch("dashboard.urllib.request.build_opener", side_effect=fixture.opener):
            source = fixture.source()
            self.assertEqual(source.latest()["version"], old)
            self.assertEqual(fixture.requests, [LATEST_MANIFEST, TAG_MANIFEST, LATEST_URL])
            fixture.replies[TAG_MANIFEST] = (429, {"Retry-After": "180"}, b"")
            fixture.requests.clear()
            with self.assertRaises(RateLimited) as error:
                source.latest()
            self.assertEqual(error.exception.retry_after, 180)
            self.assertEqual(fixture.requests, [LATEST_MANIFEST, TAG_MANIFEST])

    def test_rejects_unsafe_redirects_and_versions(self):
        for origin, target, expected in (
            (LATEST_MANIFEST, "https://example.org/update-manifest.json", [LATEST_MANIFEST]),
            (LATEST_MANIFEST, TAG_MANIFEST.replace(TARGET, TARGET + "-rc.1"), [LATEST_MANIFEST]),
            (TAG_MANIFEST, "https://example.org/update-manifest.json", [LATEST_MANIFEST, TAG_MANIFEST]),
        ):
            with self.subTest(target=target):
                fixture = GitHubFixture(json.dumps(VALID_MANIFEST).encode())
                fixture.replies[origin] = (302, {"Location": target}, b"")
                with patch("dashboard.urllib.request.build_opener", side_effect=fixture.opener):
                    with self.assertRaises(ReleaseError):
                        fixture.source().latest()
                self.assertEqual(fixture.requests, expected)

    def test_invalid_metadata_and_incompatible_bootstrap(self):
        for overrides, error_type in (
            ({"version": "v0.2.3"}, ReleaseError), ({"sha256": "incorrect"}, ReleaseError),
            ({"size": True}, ReleaseError), ({"bootstrap_api": 2}, IncompatibleRelease),
        ):
            with self.subTest(overrides=overrides):
                fixture = GitHubFixture(json.dumps({**VALID_MANIFEST, **overrides}).encode())
                with patch("dashboard.urllib.request.build_opener", side_effect=fixture.opener):
                    with self.assertRaises(error_type):
                        fixture.source().latest()


class PackagedOTAIntegrationTests(unittest.TestCase):
    def test_dashboard_packages_activate_and_roll_back_without_touching_usage(self):
        with tempfile.TemporaryDirectory(prefix="ota-integration-") as temporary:
            temp = Path(temporary).resolve()
            app = temp / "portable"
            app.mkdir()
            current, _ = build_package(BASELINE, temp / "baseline")
            archive, checksum = build_package(TARGET, temp / "candidate")
            github = GitHubFixture(archive.with_name(RELEASE_MANIFEST_ASSET).read_bytes())
            for path in (archive, checksum):
                github.replies[f"{RELEASES_URL}/download/{TARGET}/{path.name}"] = (200, {}, path.read_bytes())
            with patch("dashboard.urllib.request.build_opener", side_effect=github.opener):
                source = github.source()
                release = source.latest()
            self.assertEqual(release["digest"], hashlib.sha256(archive.read_bytes()).hexdigest())
            self.assertEqual(release["size"], archive.stat().st_size)
            with ZipFile(current) as package:
                for name in package.namelist():
                    if name.startswith("overlay/"):
                        (app / Path(name).name).write_bytes(package.read(name))
            local_data = temp / "Local"
            roaming = temp / "Roaming"
            closed_day = (date.today() - timedelta(days=35)).isoformat()
            sentinels = {
                local_data / "AIUsageTracker" / "usage.db": b"monitor database fixture",
                roaming / "token-usage-widget" / "history.json":
                    json.dumps({"days":{closed_day:{"codex":{"fixture":{"tokens":125}}}}}).encode(),
                app / "widget-pos.json": b'{"x": 123, "y": 456}',
            }
            for path, value in sentinels.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(value)
            store = ota.UpdateStore(app)
            store.write_preferences({"autoCheck": False})
            with socket.socket() as test_socket:
                test_socket.bind(("127.0.0.1", 0))
                port = test_socket.getsockname()[1]
            nonce = secrets.token_urlsafe(32)
            identities = [(BASELINE, nonce)]
            with patch.dict(os.environ, {
                "LOCALAPPDATA": str(local_data), "APPDATA": str(roaming),
                "AI_USAGE_TRACKER_HISTORY": str(roaming / "token-usage-widget" / "history.json"),
                "AI_USAGE_TRACKER_CCUSAGE": "", "AI_USAGE_TRACKER_CODEX_TIMEZONE": "",
            }):
                initial = ota._launch(store, store.runtime(), nonce, port)
                try:
                    self.assertTrue(ota._wait_for_dashboard(initial, port, BASELINE, nonce))
                    store.stage(source, release)
                    target, nonce = self.apply(store, port, identities, TARGET, nonce)
                    self.assertEqual(store.runtime(), store.locate(target))
                    self.assertEqual(store.view()["previous"], BASELINE)
                    if os.name == "nt":
                        def request(path, token=None, kind=None):
                            with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as client:
                                if token:
                                    client.request("POST",path,json.dumps({"kind":kind}),{
                                        "Content-Type":"application/json","Origin":f"http://127.0.0.1:{port}",
                                        "X-Library-Token":token})
                                else:
                                    client.request("GET",path)
                                response = client.getresponse()
                                self.assertEqual(response.status, 200)
                                return json.load(response)

                        def has_reports():
                            info = request("/library/status")
                            if not info["backups"]:
                                return False
                            self.assertEqual(len(info["backups"]), 1)
                            self.assertEqual(info["backups"][0]["tokens"], 125)
                            self.assertTrue(info["backups"][0]["valid"])
                            for kind in ("week", "month"):
                                report = request("/library/reports",info["token"],kind)["report"]
                                if not report:
                                    return False
                                self.assertEqual(report["tokens"],125)
                                self.assertEqual(report["recorded"],1)
                            return True

                        self.assertTrue(request("/settings/status")["pinned"])
                        self.assertEqual(request("/sync/status"), {"configured": False})
                        self.assertTrue(ota._wait_for(has_reports, 5))
                    version, nonce = self.apply(store, port, identities, BASELINE, nonce, rollback=True)
                    self.assertEqual(version, BASELINE)
                    self.assertEqual(store.runtime(), app)
                    self.assertEqual(store.view()["previous"], target)
                    self.assertEqual({path: path.read_bytes() for path in sentinels}, sentinels)
                finally:
                    for version, secret in reversed(identities):
                        if ota._stopped(port, version, secret):
                            break
                    if initial.poll() is None:
                        initial.kill()
                        initial.wait(timeout=4)

    def apply(self, store, port, identities, version, nonce, *, rollback=False):
        token = store.begin(version, nonce, rollback=rollback)
        pending = store._read()["pending"]
        identities.extend(((pending["old"], pending["restore_nonce"]), (version, pending["trial_nonce"])))
        result = subprocess.run(
            [sys.executable, str(store.root / "ota_state.py"), "apply", token, str(port)],
            cwd=store.root, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr or json.dumps(store.view(), ensure_ascii=False))
        self.assertTrue(ota._healthy(port, version, pending["trial_nonce"]))
        return version, pending["trial_nonce"]


if __name__ == "__main__":
    unittest.main()
