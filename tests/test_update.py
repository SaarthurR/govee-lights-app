"""Release checks and the Update button. Local JSON files and a mocked installer only, never GitHub."""
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

os.environ["GOVEE_DRY"] = "1"
import server as app

update = app.update


class Releases(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="lights-update-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        patcher = patch.object(update, "HERE", self.root)
        patcher.start(); self.addCleanup(patcher.stop)
        (self.root / ".version").write_text("a" * 40)
        self.release = {"tag_name": "v1.4.0", "body": "## New\n- **Faster** scenes", "html_url": update.RELEASES + "/tag/v1.4.0"}
        self.write("release.json", self.release)
        self.write("commit-v1.4.0.json", {"sha": "b" * 40})
        self.write("compare.json", {"status": "ahead"})
        self.config = {"release_url": (self.root / "release.json").as_uri(), "commit_url": self.root.as_uri() + "/commit-{tag}.json",
                       "compare_url": (self.root / "compare.json").as_uri(), "update_archive": self.root.as_uri() + "/{sha}",
                       "env": {"GOVEE_DRY": "1"}, "home": str(self.root), "label": "test", "service": "foreground"}
        (self.root / ".launcher.json").write_text(json.dumps(self.config))

    def write(self, name, value):
        (self.root / name).write_text(json.dumps(value))

    def call(self, method, path, body=None):
        raw = json.dumps(body or {}).encode()
        handler = app.H.__new__(app.H)
        handler.path = path
        handler.headers = {"Content-Type": "application/json", "Content-Length": str(len(raw))}
        handler.rfile = io.BytesIO(raw); handler.allowed = lambda: True
        with patch.object(handler, "reply") as reply:
            getattr(handler, "do_" + method)()
        return reply.call_args.args[:2]

    def test_release_is_found_but_not_installed(self):
        with patch.object(update.subprocess, "Popen", side_effect=AssertionError("must not install")), \
                patch.object(update.subprocess, "run", side_effect=AssertionError("must not install")):
            found = update.find(self.config, force=True)
        self.assertEqual(found, {"version": "v1.4.0", "notes": "## New\n- **Faster** scenes", "url": update.RELEASES + "/tag/v1.4.0"})
        self.assertEqual(json.loads((self.root / ".update-available").read_text())["sha"], "b" * 40)
        self.assertEqual((self.root / ".version").read_text(), "a" * 40)
        self.assertEqual(update.settings()["available"], found)
        self.assertIsNone(update.settings()["progress"])
        with patch.object(update, "urlopen", side_effect=AssertionError("checked again within a day")):
            self.assertIsNone(update.find(self.config))
        self.assertEqual(update.settings()["available"], found, "the found release stays on offer between checks")

    def test_same_or_newer_install_is_up_to_date(self):
        self.write("commit-v1.4.0.json", {"sha": "a" * 40})
        self.assertIsNone(update.find(self.config, force=True))
        self.assertEqual((self.root / ".version-name").read_text(), "v1.4.0", "the running version learns its release name")
        self.write("commit-v1.4.0.json", {"sha": "b" * 40})
        self.write("compare.json", {"status": "behind"})  # installed from main after this release
        self.assertIsNone(update.find(self.config, force=True))
        self.assertFalse((self.root / ".update-available").exists())
        real = update.fetch
        def unknown_commit(url):
            if "compare" in url:
                raise HTTPError(url, 404, "Not Found", None, None)
            return real(url)
        (self.root / "compare.json").unlink()
        with patch.object(update, "fetch", side_effect=unknown_commit):
            self.assertIsNotNone(update.find(self.config, force=True), "a local build GitHub doesn't know still gets the release")

    def test_bad_release_data_and_offline_retry_in_an_hour(self):
        for case, release, commit in (("tag", dict(self.release, tag_name="../x"), {"sha": "b" * 40}),
                                      ("sha", self.release, {"sha": "nope"}), ("offline", None, {"sha": "b" * 40})):
            with self.subTest(case=case):
                if release:
                    self.write("release.json", release)
                else:
                    (self.root / "release.json").unlink()
                self.write("commit-v1.4.0.json", commit)
                with self.assertRaises(Exception):
                    update.find(self.config, force=True)
                stamp = (self.root / ".last-update-check").stat().st_mtime
                self.assertAlmostEqual(time.time() - stamp, 86400 - 3600, delta=2)
                self.assertFalse((self.root / ".update-available").exists())
        self.assertIn("Update check failed", (self.root / "lights.log").read_text())
        self.write("release.json", dict(self.release, html_url="https://evil.example/x", body=None))
        found = update.find(self.config, force=True)
        self.assertEqual((found["url"], found["notes"]), (update.RELEASES, ""))

    def test_check_and_install_through_the_page(self):
        code, answer = self.call("POST", "/api/update/check")
        self.assertEqual((code, answer["available"]["version"]), (200, "v1.4.0"))
        with patch.dict(os.environ, {"GOVEE_SELF_UPDATE": ""}):
            code, answer = self.call("POST", "/api/update/install")
        self.assertEqual(code, 400)
        self.assertIn("can't update itself", answer["error"])
        self.assertFalse((self.root / ".install-update").exists())
        with patch.dict(os.environ, {"GOVEE_SELF_UPDATE": "1"}):
            self.assertEqual(self.call("POST", "/api/update/install"), (200, {"ok": True}))
            self.assertTrue((self.root / ".install-update").exists(), "launch.py picks this up")
            u = self.call("GET", "/api/state")[1]["update"]
            self.assertEqual((u["can_install"], u["available"]["version"], u["progress"]["stage"]), (True, "v1.4.0", "downloading"))
            # launch.py's side, with the network and the installer mocked
            for kind in (".tar.gz", ".zip"):  # Windows downloads the zip
                (self.root / ("b" * 40 + kind)).write_bytes(b"archive")
            def installer(command, **kwargs):
                (self.root / ".version").write_text(kwargs["env"]["GOVEE_VERSION"])
                return MagicMock(wait=MagicMock(return_value=0))
            with patch.object(update.subprocess, "Popen", side_effect=installer), patch.object(update.subprocess, "run", side_effect=installer):  # run = Windows
                self.assertTrue(update.install(self.config))
            u = self.call("GET", "/api/state")[1]["update"]
            self.assertEqual((u["available"], u["progress"], u["name"]), (None, None, "v1.4.0"))
            self.assertEqual(self.call("POST", "/api/update/install")[0], 400, "nothing left to install")
            update.write_json(".update-progress", {"stage": "installing", "sha": "b" * 40})
            self.assertIsNone(update.settings("b" * 40)["progress"], "the restarted server doesn't show its own install as running")
            self.assertEqual(update.settings("a" * 40)["progress"]["stage"], "installing", "the old server still does")
        (self.root / "release.json").unlink()
        code, answer = self.call("POST", "/api/update/check")
        self.assertEqual((code, answer["error"]), (400, "Couldn't check for updates. Check your internet connection and try again."))

    def test_failed_update_keeps_current_saved_files(self):
        self.write(".update-available", {"version": "v1.4.0", "sha": "b" * 40})
        for kind in (".tar.gz", ".zip"):
            (self.root / ("b" * 40 + kind)).write_bytes(b"archive")
        for state in ("state.json", "home.json", "data/home.json"):
            with self.subTest(state=state):
                path = self.root / state
                path.parent.mkdir(exist_ok=True)
                saved = [path, path.with_name(path.name + ".recovery"), path.with_name(path.stem + "-scenes.json")]
                code = self.root / "server.py"
                for file in (*saved, code):
                    file.write_text("old")
                def installer(command, **kwargs):
                    if "build.py" not in str(command):
                        for file in (*saved, code):
                            file.write_text("new")
                        raise OSError("installer failed")
                config = dict(self.config, env={"GOVEE_DRY": "1", "GOVEE_STATE": str(path)})
                with patch.object(update.subprocess, "Popen", side_effect=installer), patch.object(update.subprocess, "run", side_effect=installer):
                    self.assertFalse(update.install(config))
                self.assertEqual({file.name: file.read_text() for file in saved}, {file.name: "new" for file in saved})
                self.assertEqual(code.read_text(), "old", "the code still rolls back")

    def test_starts_on_an_old_install(self):
        # files an old version left: the Auto-update switch, its config key, no release name, no update files
        (self.root / ".auto-update-off").touch()
        (self.root / ".launcher.json").write_text(json.dumps({"update_url": "https://api.github.com/repos/x/commits/main"}))
        u = self.call("GET", "/api/state")[1]["update"]
        self.assertEqual((u["name"], u["available"], u["progress"]), ("", None, None))
        self.assertIn("release_url", self.config)
        self.assertNotIn("release_url", app.launcher_config(), "an old config falls back to GitHub's release URLs")


if __name__ == "__main__":
    unittest.main()
