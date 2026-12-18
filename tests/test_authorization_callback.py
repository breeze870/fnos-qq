import os
from pathlib import Path
import subprocess
import tempfile
import unittest

CALLBACK = Path(__file__).resolve().parents[1] / "package/cmd/config_callback"


class AuthorizationCallback(unittest.TestCase):
    def test_refreshes_only_running_app_with_new_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / "config_callback"
            script.write_bytes(CALLBACK.read_bytes())
            main = root / "main"
            main.write_text('#!/bin/bash\nprintf "%s\\n" "$1" >> "$LOG"\n'
                            'case "$1" in status) exit "$STATUS";; stop) exit "$STOP";; '
                            'start) [[ "$TRIM_DATA_ACCESSIBLE_PATHS" == /vol1/selected ]];; esac\n')
            main.chmod(0o755)
            for status, stop, expected, result in [
                ("0", "0", ["status", "stop", "start"], 0),
                ("3", "0", ["status"], 0),
                ("0", "5", ["status", "stop"], 5),
            ]:
                log = root / "log"
                log.write_text("")
                env = dict(os.environ, STATUS=status, STOP=stop, LOG=str(log),
                           TRIM_DATA_ACCESSIBLE_PATHS="/vol1/selected")
                p = subprocess.run(["bash", str(script)], env=env)
                self.assertEqual(p.returncode, result)
                self.assertEqual(log.read_text().splitlines(), expected)
