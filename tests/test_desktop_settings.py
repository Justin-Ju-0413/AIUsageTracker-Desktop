import json
import os
import sys
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "overlay"))
import dashboard as app


class SettingsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.original = self.root / "original.json"
        self.other = self.root / "其他记录.json"
        self.tool = self.root / "ccusage.exe"
        self.tool.touch()
        for path, count in ((self.original, 100), (self.other, 200)):
            path.write_text(json.dumps({"days":{"2024-02-01":{"codex":{"demo":{"tokens":count}}}}}),
                            encoding="utf-8")
        self.patch = patch.object(app, "HISTORY", str(self.original))
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.picker = Mock(side_effect=lambda field: str(self.other if field=="history" else self.tool))
        self.body = {"history":"current", "tool":"current", "timezone":"Asia/Shanghai", "enabled":False}
        self.settings = self.open()

    def open(self, env=None):
        result = app.DesktopSettings(self.root/"data", "http://127.0.0.1:9999", False,
                                     picker=self.picker, env=env or {})
        self.addCleanup(lambda: result.current.close())
        return result

    def test_select_history_previews_then_rotates_key_and_keeps_libraries_separate(self):
        prefs = self.settings
        old = prefs.current
        original_token = prefs.token
        old.library.backup()
        old.library.automation({"week":False, "auto":False})
        choice = prefs.pick("history")
        self.assertEqual(choice["summary"]["tokens"],200)
        self.assertIs(prefs.current,old)
        updated = prefs.save(dict(self.body,history=choice["choice"]))
        self.assertNotEqual(original_token,updated["token"])
        self.assertNotEqual(old.library.path,prefs.current.library.path)
        self.assertTrue(updated["automation"]["week"])
        self.assertEqual(prefs.current.library.load()["days"]["2024-02-01"]["codex"]["demo"]["tokens"],200)
        self.assertEqual(old.library.load()["days"]["2024-02-01"]["codex"]["demo"]["tokens"],100)
        self.assertEqual(self.open().config["history"],str(self.other))
        with self.assertRaises(ValueError):
            prefs.save(dict(self.body,history=choice["choice"]))
        reset=prefs.save(dict(self.body,history="default"))
        self.assertFalse(reset["automation"]["week"])
        self.assertFalse(reset["automation"]["auto"])
        self.assertEqual(prefs.current.library.status()["backups"][0]["tokens"],100)

    def test_cancel_wrong_file_stale_or_unapproved_paths_never_change_preference(self):
        prefs=self.settings
        for invalid in (dict(self.body,history=str(self.other)),dict(self.body,tool=str(self.tool)),
                        dict(self.body,enabled="yes"),dict(self.body,extra=1)):
            with self.assertRaises(ValueError):
                prefs.save(invalid)
        for invalid in (dict(self.body,enabled=True),dict(self.body,timezone="--untrusted"),
                        dict(self.body,timezone="Invalid/NotAZone")):
            with self.assertRaises(app.LibraryError):
                prefs.save(invalid)
        selection=prefs.pick("history")
        self.other.write_text("not JSON",encoding="utf-8")
        with self.assertRaises(app.LibraryError):
            prefs.save(dict(self.body,history=selection["choice"]))
        with self.assertRaises(app.LibraryError):
            prefs.pick("history")
        self.picker.side_effect=lambda _:str(self.original)
        with self.assertRaises(app.LibraryError):
            prefs.pick("tool")
        self.picker.side_effect=lambda _:None
        self.assertTrue(prefs.pick("history")["cancelled"])
        self.assertFalse(prefs.path.exists())
        self.assertEqual(prefs.config["history"],str(self.original))

    @unittest.skipUnless(os.name == "nt","Windows native file picker")
    def test_windows_dialog_cancel_and_failure_do_not_choose_files(self):
        dialog=Mock()
        dialog.GetOpenFileNameW.return_value=0
        dialog.CommDlgExtendedError.return_value=0
        with patch("ctypes.WinDLL",return_value=dialog):
            self.assertIsNone(app.choose_local_file("history"))
            args=dialog.GetOpenFileNameW.call_args.args[0]._obj
            self.assertIn("JSON",args.lpstrFilter.upper())
            self.assertTrue(args.Flags & 0x8)
            dialog.CommDlgExtendedError.return_value=1
            with self.assertRaises(app.LibraryError):
                app.choose_local_file("tool")

    @unittest.skipUnless(os.name == "nt","Windows sync profiles")
    def test_sync_store_and_reader_are_bound_to_the_selected_source(self):
        with patch.dict(os.environ,{"LOCALAPPDATA":str(self.root/"private")}):
            cloud = Mock(url="https://pilot.example")
            a=app.SyncController.configured("http://127.0.0.1:8765",str(self.original),cloud=cloud)
            b=app.SyncController.configured("http://127.0.0.1:8765",str(self.other),cloud=cloud)
            self.assertNotEqual(a.store.path,b.store.path)
            self.assertNotEqual(a.store.identity()[0],b.store.identity()[0])
            self.assertNotEqual(a.load_history(),b.load_history())
            self.assertFalse(a.enabled or b.enabled)

    def test_local_release_does_not_open_a_previous_pilot_session_or_connect_on_reload(self):
        private = self.root / "profile" / "AIUsageTracker"
        pilot = private / "sync" / "old-session.sqlite3"
        pilot.parent.mkdir(parents=True)
        pilot.write_bytes(b"preserved pilot fixture")
        with patch.dict(os.environ, {"LOCALAPPDATA":str(private.parent)}), \
                patch.object(app.SyncController,"configured",side_effect=AssertionError("pilot enabled")), \
                patch.object(app,"SyncCloud",side_effect=AssertionError("cloud created")):
            prefs = app.DesktopSettings(private, self.settings.origin, True, picker=self.picker, env={})
            try:
                self.assertIsNone(prefs.current.sync)
                choice = prefs.pick("history")
                prefs.save(dict(self.body,history=choice["choice"]))
                self.assertIsNone(prefs.current.sync)
            finally:
                prefs.current.close()
        self.assertEqual(list(pilot.parent.iterdir()),[pilot])
        self.assertEqual(pilot.read_bytes(),b"preserved pilot fixture")

    def test_source_change_requires_signed_out_and_no_login_in_progress(self):
        prefs=self.settings
        sync=Mock(lock=threading.RLock())
        prefs.current.sync=sync
        for session,pending in (({"owner":"test"},None),(None,{"ticket":"test"})):
            sync.session, sync.pending=session,pending
            choice=prefs.pick("history")
            with self.assertRaisesRegex(app.LibraryError,"退出同步"):
                prefs.save(dict(self.body,history=choice["choice"]))
        self.assertFalse(prefs.path.exists())
        sync.stop.assert_not_called()

    def test_detect_fnm_native_program_then_enable_and_disable_checker(self):
        binary=(self.root/"node-versions"/"v24.21.0"/"installation"/"node_modules"/"ccusage"/
                "node_modules"/"@ccusage"/"ccusage-win32-x64"/"bin"/"ccusage.exe")
        binary.parent.mkdir(parents=True)
        binary.touch()
        with patch("dashboard.shutil.which",return_value=None),patch.dict(os.environ,{"FNM_DIR":str(self.root)}):
            pick=self.settings.pick("tool",discover=True)
        self.assertEqual(pick["path"],str(binary))
        with patch("codex_check.CodexChecker.start") as start:
            with patch.object(app.HistoryLibrary,"start"):
                result=self.settings.save(dict(self.body,tool=pick["choice"],enabled=True,timezone="Asia/Hong_Kong"))
                self.assertTrue(result["config"]["enabled"])
                self.assertEqual(self.settings.current.codex_checker.timezone_name,"Asia/Hong_Kong")
                self.assertEqual(self.open().config["tool"],str(binary))
                self.settings.save(self.body)
                self.assertIsNone(self.settings.current.codex_checker)
            start.assert_called_once()

    def test_environment_source_is_pinned_and_write_failure_keeps_profile(self):
        prefs=self.open({"AI_USAGE_TRACKER_HISTORY":str(self.other)})
        self.assertTrue(prefs.status()["pinned"])
        with self.assertRaises(app.LibraryError):
            prefs.pick("history")
        old=prefs.current
        with patch("dashboard.os.replace",side_effect=OSError("disk full")),self.assertRaises(OSError):
            prefs.save(self.body)
        self.assertIs(prefs.current,old)
        self.assertFalse(prefs.path.exists())
        self.assertFalse(list(prefs.directory.glob("*.tmp")))

    def test_loopback_routes_cannot_select_arbitrary_paths_and_reject_stale_tokens(self):
        server=ThreadingHTTPServer(("127.0.0.1",0),app.Handler)
        settings=self.settings
        settings.origin=f"http://127.0.0.1:{server.server_port}"
        server.preferences=settings
        threading.Thread(target=server.serve_forever,kwargs={"poll_interval":.01},daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def request(path, data=None, **override):
            client=HTTPConnection("127.0.0.1",server.server_port,timeout=4)
            try:
                headers={"Content-Type":"application/json","Origin":settings.origin,
                         "X-Settings-Token":settings.token,**override}
                client.request("GET" if data is None else "POST",path,None if data is None else json.dumps(data),headers)
                result=client.getresponse()
                return result.status,json.load(result)
            finally:
                client.close()

        self.assertEqual(request("/settings/status",Origin="https://foreign.example")[0],403)
        self.assertEqual(request("/sync/status"),(200,{"configured":False}))
        for route in ("login","enable","now","rename","logout"):
            self.assertEqual(request("/sync/"+route,{})[0],403)
        self.assertEqual(request("/sync/auth/callback?code=fixture")[0],403)
        self.assertEqual(request("/sync/analytics")[0],403)
        self.assertEqual(request("/settings/select",{"field":"tool","path":"fake"})[0],400)
        self.assertEqual(request("/settings/select",{"field":"tool"},**{"X-Settings-Token":"bad"})[0],403)
        self.picker.assert_not_called()
        token=request("/settings/status")[1]["token"]
        self.assertEqual(request("/settings/automation",{"week":False})[0],200)
        self.assertFalse(settings.current.library.automation()["week"])
        self.assertEqual(request("/settings/automation",{"month":"false"})[0],400)
        picked=request("/settings/select",{"field":"history"})[1]
        self.assertEqual(request("/settings/apply",dict(self.body,history=picked["choice"]))[0],200)
        self.assertEqual(request("/settings/apply",self.body,**{"X-Settings-Token":token})[0],403)
        endpoint="/analytics.json?start=2024-02-01&end=2024-02-01"
        self.assertEqual(request(endpoint)[1]["days"][0]["rows"][0]["tokens"],200)
        self.assertTrue(request("/analytics.json")[1]["settings_enabled"])


if __name__ == "__main__":
    unittest.main()
