"""Installer validation with a synthetic Debian package, without touching live data."""
from importlib import import_module
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

NATIVE = Path(__file__).resolve().parents[1] / "package" / "app" / "native"
sys.path.insert(0, str(NATIVE))
files = import_module("nas_files")


class Installer(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.data, self.share = root / "data", root / "share"
        self.data.mkdir()
        self.share.mkdir()
        self.archive = self.share / "QQ synthetic.deb"
        package = root / "fixture"
        (package / "DEBIAN").mkdir(parents=True)
        (package / "opt" / "QQ").mkdir(parents=True)
        (package / "DEBIAN" / "control").write_text(
            "Package: linuxqq\nVersion: 1.0\nSection: misc\nPriority: optional\n"
            "Architecture: amd64\nMaintainer: Fixture <test@example.invalid>\nDescription: installer fixture\n"
        )
        qq = package / "opt" / "QQ" / "qq"
        qq.write_text("#!/bin/sh\nexit 0\n")
        qq.chmod(0o755)
        subprocess.run(["dpkg-deb", "--build", package, self.archive], check=True, capture_output=True)
        self.payload = self.archive.read_bytes()
        substitute = patch.object(files, "ROOTS", [self.share])
        substitute.start()
        self.addCleanup(substitute.stop)
        sys.modules.pop("bootstrap", None)
        with patch.dict(os.environ, TRIM_PKGVAR=str(self.data), TRIM_APPDEST=str(root)):
            self.bootstrap = import_module("bootstrap")
        self.bootstrap.CACHE.mkdir()
        app = web.Application(middlewares=[self.bootstrap.guard])
        base = self.bootstrap.BASE
        self.lookup = base + "/nas-files"
        self.transfer = base + "/setup-transfer"
        app.router.add_get(self.lookup, self.bootstrap.nas_listing)
        app.router.add_get(self.transfer, self.bootstrap.transfer)
        app.router.add_get(base + "/picker-result", self.bootstrap.picker_result)
        self.http = TestClient(TestServer(app))
        await self.http.start_server()
        self.addAsyncCleanup(self.http.close)
        self.headers = {"X-Trim-Userid": "1000"}

    def assert_installed(self):
        self.assertEqual(self.archive.read_bytes(), self.payload)
        self.assertEqual((self.data / "installer" / "linuxqq.deb").read_bytes(), self.payload)
        self.assertTrue((self.data / "client" / "qq").is_file())

    async def test_nas_source_copies_verified_file(self):
        await self.assert_nas_source_can_install()

    @unittest.skipUnless(hasattr(os, "O_PATH") and os.geteuid() != 0,
                         "requires Linux and non-root directory permissions")
    async def test_nas_source_under_search_only_ancestor(self):
        ancestor = self.share.parent
        self.addCleanup(ancestor.chmod, 0o700)
        ancestor.chmod(0o600)
        async with self.http.get(self.lookup, params={"file": str(self.archive)}, headers=self.headers) as r:
            self.assertEqual(r.status, 400)
            self.assertIn("无法经过上级目录", (await r.json())["error"])
        ancestor.chmod(0o300)
        with self.assertRaises(PermissionError):
            os.listdir(ancestor)
        await self.assert_nas_source_can_install()

    async def assert_nas_source_can_install(self):
        async with self.http.get(self.lookup, params={"file": str(self.archive)}, headers=self.headers) as r:
            self.assertEqual(r.status, 200)
            selected = await r.json()
        self.assertEqual(selected["name"], self.archive.name)
        async with self.http.ws_connect(self.transfer, headers=self.headers) as ws:
            await ws.send_json(dict(op="nas", nonce=self.bootstrap.NONCE,
                                    root=selected["root"], path=selected["path"]))
            self.assertEqual(await ws.receive_json(), {"done": True})
        self.assert_installed()

    async def test_computer_upload_uses_same_validation(self):
        async with self.http.ws_connect(self.transfer, headers=self.headers) as ws:
            await ws.send_json(dict(op="upload", nonce=self.bootstrap.NONCE, size=len(self.payload)))
            self.assertEqual(await ws.receive_json(), {"next": True})
            await ws.send_bytes(self.payload)
            self.assertEqual(await ws.receive_json(), {"done": True})
        self.assert_installed()

    async def test_outside_paths_and_symlinks_are_rejected(self):
        outside = self.data / "outside.deb"
        outside.write_bytes(self.payload)
        symlink = self.share / "link.deb"
        symlink.symlink_to(outside)
        async with self.http.get(self.lookup, params={"file": str(self.archive)}) as r:
            self.assertEqual(r.status, 403)
        for path in (outside, symlink):
            async with self.http.get(self.lookup, params={"file": str(path)}, headers=self.headers) as r:
                self.assertEqual(r.status, 400)
        async with self.http.ws_connect(self.transfer, headers=self.headers) as ws:
            await ws.send_json(dict(op="nas", nonce=self.bootstrap.NONCE, root="0", path=symlink.name))
            self.assertIn("error", await ws.receive_json())
        self.assertFalse((self.data / "client").exists())

    async def test_authorized_alias_can_install_and_revoked_alias_cannot(self):
        alias = self.share.parent / "mount-alias"
        alias.symlink_to(self.share, target_is_directory=True)
        requested = str(alias / self.archive.name)
        async with self.http.get(self.lookup, params={"file": requested}, headers=self.headers) as r:
            self.assertEqual(r.status, 400)
        aliases = {}
        with patch.dict(os.environ, {"TRIM_DATA_SHARE_PATHS": "", "TRIM_DATA_ACCESSIBLE_PATHS": str(alias)}):
            self.assertEqual(files.granted_roots(aliases), [self.share])
        with patch.object(files, "ROOT_ALIASES", aliases):
            async with self.http.get(self.lookup, params={"file": requested}, headers=self.headers) as r:
                self.assertEqual(r.status, 200)
                selected = await r.json()
            async with self.http.ws_connect(self.transfer, headers=self.headers) as ws:
                await ws.send_json(dict(op="nas", nonce=self.bootstrap.NONCE,
                                        root=selected["root"], path=selected["path"]))
                self.assertEqual(await ws.receive_json(), {"done": True})
            self.assert_installed()
            alias.unlink()
            alias.symlink_to(self.data, target_is_directory=True)
            async with self.http.get(self.lookup, params={"file": requested}, headers=self.headers) as r:
                self.assertEqual(r.status, 400)
