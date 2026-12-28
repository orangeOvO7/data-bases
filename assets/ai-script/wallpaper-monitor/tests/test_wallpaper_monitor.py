import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "wallpaper_monitor.py"
spec = importlib.util.spec_from_file_location("wallpaper_monitor", SCRIPT)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "Steam"
        self.data = Path(self.temp.name) / "monitor"
        self.root.mkdir()
        self.data.mkdir()
        (self.root / "steamapps/workshop/content/431960").mkdir(parents=True)
        self.vdf = self.root / "userdata/123/ugc/431960_subscriptions.vdf"
        self.vdf.parent.mkdir(parents=True)

    def tearDown(self):
        self.temp.cleanup()

    def subs(self, ids):
        rows = "".join(f'"{n}" {{ "publishedfileid" "{i}" "time_subscribed" "1700000000" }}\n'
                       for n, i in enumerate(ids))
        self.vdf.write_text('"subscribedfiles" { "appid" "431960"\n' + rows + "}", encoding="utf-8")
        return m.subscriptions(self.root, None)[1]

    def project(self, i):
        folder = self.root / "steamapps/workshop/content/431960" / i
        folder.mkdir()
        (folder / "project.json").write_text(json.dumps({"title": "测试", "preview": "preview.jpg"}), encoding="utf-8")
        (folder / "preview.jpg").write_bytes(bytes.fromhex("ffd8ff000102"))
        (folder / "wallpaper.mp4").write_bytes(b"actual content")
        return folder

    def build(self, subs, old=None, details=None, manual=None):
        return m.build(self.root, subs, old, details or {}, {}, {}, self.data / "backup",
                       lambda _: None, manual or set())

    def test_lifecycle(self):
        folder = self.project("100")
        subs = self.subs(["100", "200"])
        state, thumbs, changes = self.build(subs)
        self.assertEqual(len(state["active"]), 2)
        m.commit(self.data, state, thumbs, changes)
        self.assertFalse(list((self.data / "backup").rglob("*.mp4")))
        self.assertEqual(m.read_state(self.data)["active"]["100"]["title"], "测试")
        (folder / "project.json").unlink()
        (folder / "preview.jpg").unlink()
        (folder / "wallpaper.mp4").unlink()
        folder.rmdir()
        subs = self.subs(["200"])
        state, thumbs, changes = self.build(subs, m.read_state(self.data), {"100": {"result": 9}})
        self.assertIn("100", state["invalid"])
        self.assertIn("100", changes["local_removed"])
        m.commit(self.data, state, thumbs, changes)
        self.assertTrue((self.data / "backup/已失效/100.json").exists())
        self.assertTrue((self.data / "backup/已失效/缩略图/100.jpg").exists())
        state, thumbs, changes = self.build(subs, m.read_state(self.data))
        self.assertIn("100", state["invalid"])
        state, thumbs, changes = self.build(subs, m.read_state(self.data), {"100": {"result": 1}})
        self.assertIn("100", state["pending"])
        state, thumbs, changes = self.build(self.subs(["100", "200"]), m.read_state(self.data), {"100": {"result": 1}})
        self.assertIn("100", state["active"])
        self.assertIn("100", changes["restored"])
        state, thumbs, changes = self.build(subs, m.read_state(self.data), manual={"100"})
        self.assertNotIn("100", state["invalid"])
        self.assertNotIn("100", state["pending"])
        m.commit(self.data, state, thumbs, changes)
        self.assertFalse((self.data / "backup/已失效/100.json").exists())

    def test_unknown_is_not_invalid(self):
        initial, _, _ = self.build(self.subs(["123"]))
        state, _, _ = self.build(self.subs([]), initial, {})
        self.assertIn("123", state["pending"])
        self.assertFalse(state["invalid"])
        state, _, _ = self.build(self.subs(["123"]), initial, {})
        self.assertIn("123", state["active"])
        self.assertTrue(state["active"]["123"]["local_warning"])

    def test_bad_vdf_and_recovery(self):
        self.vdf.write_text('"subscribedfiles" { "appid" "431960"', encoding="utf-8")
        with self.assertRaises(ValueError):
            m.subscriptions(self.root, None)
        state, thumbs, changes = self.build(self.subs(["1"]))
        m.commit(self.data, state, thumbs, changes)
        (self.data / "backup").rename(self.data / "backup.previous")
        m.recover(self.data)
        self.assertTrue((self.data / "backup/state.json").is_file())

    def test_cli_first_and_decline(self):
        self.subs(["1"])
        command = [sys.executable, str(SCRIPT), "--steam-root", str(self.root),
                   "--data-dir", str(self.data), "--offline"]
        first = subprocess.run(command, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(first.returncode, 0, first.stderr)
        saved = (self.data / "backup/state.json").read_bytes()
        self.subs(["2"])
        second = subprocess.run(command, input="N\n", capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual((self.data / "backup/state.json").read_bytes(), saved)


if __name__ == "__main__":
    unittest.main()
