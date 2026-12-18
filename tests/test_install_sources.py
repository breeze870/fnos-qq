"""Installer validation with a synthetic Debian package, without touching live data."""
import asyncio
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
        self.submit = base + "/setup-nas-install"
        self.status = base + "/setup-status"
        app.router.add_get(self.lookup, self.bootstrap.nas_listing)
        app.router.add_get(self.status, self.bootstrap.status)
        app.router.add_post(self.submit, self.bootstrap.nas_install)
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
        await self.submit_nas(selected)
        await self.wait_for_install()
        self.assert_installed()

    def nas_request(self, selected):
        return dict(nonce=self.bootstrap.NONCE, root=selected["root"], path=selected["path"])

    async def submit_nas(self, selected):
        async with self.http.post(self.submit, json=self.nas_request(selected), headers=self.headers) as r:
            self.assertEqual(r.status, 202)
            self.assertEqual(await r.json(), {"accepted": True})

    async def wait_for_install(self, expect_ready=True):
        for _ in range(100):
            async with self.http.get(self.status, headers=self.headers) as r:
                state = await r.json()
            if not state["busy"]:
                self.assertEqual(state["ready"], expect_ready, state)
                self.assertEqual(state["error"], not expect_ready, state)
                return state
            await asyncio.sleep(0.05)
        self.fail("installation did not finish")

    async def test_nas_job_survives_client_close_and_rejects_duplicate(self):
        gate = asyncio.Event()
        begin = asyncio.Event()
        original = self.bootstrap.finish

        async def delayed(path):
            begin.set()
            await gate.wait()
            await original(path)

        selected = dict(root="0", path=self.archive.name)
        with patch.object(self.bootstrap, "finish", delayed):
            try:
                async with self.http.session.post(
                    self.http.make_url(self.submit), json=self.nas_request(selected),
                    headers={**self.headers, "Connection": "close"},
                ) as r:
                    self.assertEqual(r.status, 202)
                    self.assertEqual(await r.json(), {"accepted": True})
                await asyncio.wait_for(begin.wait(), 5)
                async with self.http.post(self.submit, json=self.nas_request(selected), headers=self.headers) as r:
                    self.assertEqual(r.status, 409)
            finally:
                gate.set()
                if self.bootstrap.installation_task:
                    await asyncio.wait_for(self.bootstrap.installation_task, 5)
        await self.wait_for_install()
        self.assert_installed()

    async def wire_upload(self, ws):
        await ws.send_json(dict(op="upload", nonce=self.bootstrap.NONCE, size=len(self.payload)))
        self.assertEqual(await ws.receive_json(), {"next": True})

    async def test_computer_upload_uses_same_validation(self):
        async with self.http.ws_connect(self.transfer, headers=self.headers) as ws:
            await self.wire_upload(ws)
            await ws.send_bytes(self.payload)
            self.assertEqual(await ws.receive_json(), {"accepted": True})
        await self.wait_for_install()
        self.assert_installed()

    async def test_computer_upload_can_retry_after_disconnect(self):
        async with self.http.ws_connect(self.transfer, headers=self.headers) as ws:
            await self.wire_upload(ws)
            await ws.send_bytes(self.payload[:10])
        state = await self.wait_for_install(expect_ready=False)
        self.assertIn("没有传完整", state["message"])
        self.assertFalse((self.data / "installer" / "upload.part").exists())
        await self.test_computer_upload_uses_same_validation()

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
        denied = self.nas_request(dict(root="0", path=symlink.name))
        async with self.http.post(self.submit, json=denied) as r:
            self.assertEqual(r.status, 403)
        async with self.http.post(self.submit, json={**denied, "nonce": "bad"}, headers=self.headers) as r:
            self.assertEqual(r.status, 403)
        await self.submit_nas(dict(root="0", path=symlink.name))
        await self.wait_for_install(expect_ready=False)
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
            await self.submit_nas(selected)
            await self.wait_for_install()
            self.assert_installed()
            alias.unlink()
            alias.symlink_to(self.data, target_is_directory=True)
            async with self.http.get(self.lookup, params={"file": requested}, headers=self.headers) as r:
                self.assertEqual(r.status, 400)

    def test_setup_labels_and_sidebar(self):
        setup = (NATIVE / "setup.html").read_text()
        self.assertIn("<h1>初始化 QQ</h1>", setup)
        self.assertNotIn('<header class="appbar">', setup)
        self.assertIn('<strong id="nativeTitle">选择安装包</strong>', setup)
        desktop = (NATIVE / "index.html").read_text()
        self.assertIn('<aside class="rail"><nav class="accounts" aria-label="账号"></nav></aside>', desktop)
        self.assertIn('<div class="actions"><button class="stop" id="add"', desktop)
