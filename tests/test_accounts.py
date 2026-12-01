"""Exercise the real account API against disposable processes and homes."""
import asyncio
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer


class AccountDeletion(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        native = Path(__file__).resolve().parents[1] / "package/app/native/server.py"
        spec = importlib.util.spec_from_file_location("desktop", native)
        self.server = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, TRIM_PKGVAR=self.tmp.name, TRIM_APPDEST=self.tmp.name):
            spec.loader.exec_module(self.server)
        spawn = asyncio.create_subprocess_exec

        async def desktop(*args, **kwargs):
            return await spawn(sys.executable, "-c", "import time; time.sleep(120)", **kwargs)

        mock_spawn = patch.object(asyncio, "create_subprocess_exec", desktop)
        mock_spawn.start()
        self.addCleanup(mock_spawn.stop)
        self.client = TestClient(TestServer(self.server.app), headers={"X-Trim-Userid": "1000"})
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def action(self, action, key=None):
        async with self.client.ws_connect(self.server.BASE + "/control") as ws:
            await ws.send_json(dict(csrf=self.server.CSRF, action=action, id=key))
            return await ws.receive_json()

    async def test_delete_running_last_and_stale(self):
        server = self.server
        first = server.children["0"]
        second = (await self.action("add"))["id"]
        marker = server.STATE / ("slot" + second) / "history"
        marker.write_text("keep")
        (server.STATE / "slot0" / "history").write_text("remove")
        self.assertEqual(await self.action("delete", "0"), {"id": "0"})
        self.assertIsNotNone(first.returncode)
        self.assertFalse((server.STATE / "slot0").exists())
        self.assertEqual(marker.read_text(), "keep")
        self.assertIsNone(server.children[second].returncode)
        await self.action("stop", second)
        self.assertEqual(await self.action("delete", second), {"id": second})
        self.assertFalse(marker.exists())
        await server.boot(None)
        self.assertEqual(server.accounts, {})
        fresh = (await self.action("add"))["id"]
        self.assertNotIn(fresh, ["0", second])
        self.assertIn("error", await self.action("delete", second))
        self.assertIn(fresh, server.accounts)

    async def test_interrupted_deletion(self):
        with patch.object(self.server.shutil, "rmtree", side_effect=PermissionError):
            self.assertIn("error", await self.action("delete", "0"))
        self.assertIn("error", await self.action("start", "0"))
        self.server.accounts.clear()
        await self.server.boot(None)
        self.assertFalse((self.server.STATE / "slot0").exists())
        self.assertFalse(self.server.accounts)


if __name__ == "__main__":
    unittest.main()
