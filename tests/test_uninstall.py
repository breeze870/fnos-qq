"""Exercise uninstall choices only against isolated throwaway directories."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

PKG = Path(__file__).resolve().parents[1] / "package"


class Uninstall(unittest.TestCase):
    def test_default_is_keep_and_delete_is_scoped(self):
        item = json.loads((PKG / "wizard/uninstall").read_text())[0]["items"][0]
        self.assertEqual((item["field"], item["initValue"]), ("wizard_data_action", "keep"))
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            appdata = base / "@appdata" / "fnos-qq"
            for name in ("profiles", "client", "installer"):
                target = appdata / name
                target.mkdir(parents=True)
                (target / "preserved-until-confirmed").touch()
            original = base / "NAS-source.deb"
            original.write_text("keep")
            (appdata / "installer" / "link").symlink_to(original)
            other = appdata / "unrelated"
            other.touch()
            for choice in (None, "keep", "unexpected", "delete"):
                env = dict(os.environ, TRIM_APPNAME="fnos-qq", TRIM_PKGVAR=str(appdata))
                env.pop("wizard_data_action", None)
                if choice is not None:
                    env["wizard_data_action"] = choice
                subprocess.run(["bash", str(PKG / "cmd/uninstall_callback")], env=env, check=True)
                for name in ("profiles", "client", "installer"):
                    self.assertEqual((appdata / name).exists(), choice != "delete")
                self.assertEqual(original.read_text(), "keep")
                self.assertTrue(other.exists())
            wrong = base / "@appdata" / "other-app"
            (wrong / "profiles").mkdir(parents=True)
            env["TRIM_PKGVAR"] = str(wrong)
            self.assertNotEqual(subprocess.run(["bash", str(PKG / "cmd/uninstall_callback")], env=env, capture_output=True).returncode, 0)
            self.assertTrue((wrong / "profiles").exists())
