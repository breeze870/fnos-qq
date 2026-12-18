import asyncio
import contextlib
import errno
import logging
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile

from aiohttp import WSMsgType, web

from nas_files import LIMIT, inspect_absolute, copy_archive

BASE = "/app/fnos-qq"
HERE = Path(__file__).resolve().parent
DATA = Path(os.environ["TRIM_PKGVAR"]).resolve()
CACHE = DATA / "installer"
SOCKET = Path(os.environ["TRIM_APPDEST"]) / "app.sock"
NONCE = secrets.token_hex(24)
state = dict(message="请选择 Linux QQ 安装包。", busy=False, ready=False, error=False)
installation_task = None
ready = asyncio.Event()


def install(deb):
    def field(name):
        return subprocess.check_output(["dpkg-deb", "-f", deb, name], stderr=subprocess.DEVNULL,text=True).strip()
    if field("Package") != "linuxqq":
        raise ValueError("所选文件不是 linuxqq Debian 安装包")
    arch = field("Architecture")
    if arch != "amd64":
        raise ValueError(f"架构不匹配：安装包为 {arch}，此应用需要 amd64")
    with tempfile.TemporaryDirectory(dir=DATA) as tmp:
        root = Path(tmp)
        # Extract the vendor payload as an unprivileged user, without maintainer scripts.
        with deb.open("rb") as package:
            subprocess.run(["dpkg-deb","-x","-",tmp],stdin=package,stderr=subprocess.DEVNULL,check=True)
        vendor = root/"opt/QQ"
        if vendor.resolve()!=vendor or (vendor/"qq").resolve()!=vendor/"qq" or not os.access(vendor/"qq",os.X_OK):
            raise ValueError("安装包缺少 /opt/QQ/qq 可执行文件")
        # A single rename publishes a complete client on first installation.
        dest = DATA / "client"
        if not dest.exists():
            vendor.rename(dest)



async def finish(path):
    state["message"]="正在校验架构并解包…"
    await asyncio.to_thread(install,path)
    if path != CACHE / "linuxqq.deb":
        try:
            path.replace(CACHE / "linuxqq.deb")
        except OSError:
            logging.warning("QQ installed, but installer cache could not be saved")
    state.update(ready=True,message="安装完成，正在打开 QQ…")
    ready.set()


def failure(error):
    if isinstance(error, ValueError):
        return str(error)
    logging.warning("QQ installer failed: %s", type(error).__name__)
    if isinstance(error, OSError) and error.errno == errno.ENOSPC:
        return "NAS 空间不足，请释放空间后重试。"
    return "文件解析或上传失败，请检查安装包后重试。"


async def install_in_background(path, selected=None):
    try:
        if selected is not None:
            try:
                await asyncio.to_thread(copy_archive, selected.get("root"), selected.get("path"), path)
            except OSError as error:
                if error.errno == errno.ENOSPC:
                    raise
                raise ValueError("无法读取 NAS 文件，请检查文件和读取权限。") from error
        await finish(path)
    except Exception as error:
        state.update(message=failure(error), error=True)
    finally:
        if path != CACHE / "linuxqq.deb":
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
        state["busy"] = False


def start_background(path, selected=None):
    global installation_task
    installation_task = asyncio.create_task(install_in_background(path, selected))


async def initial():
    cached = CACHE / "linuxqq.deb"
    if cached.is_file() and not state["busy"] and not ready.is_set():
        state.update(busy=True, error=False, message="正在载入上次选择的安装包…")
        await install_in_background(cached)


@web.middleware
async def guard(req,handler):
    if req.headers.get("X-Trim-Userid")!="1000": raise web.HTTPForbidden()
    return await handler(req)


async def page(req):
    return web.Response(text=(HERE/"setup.html").read_text().replace("__NONCE__",NONCE),content_type="text/html",headers={"Cache-Control":"no-store"})


async def picker_result(req):
    return web.Response(text=(HERE / "picker-result.html").read_text(), content_type="text/html",
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


async def status(req):
    return web.json_response(state,headers={"Cache-Control":"no-store"})


async def nas_listing(req):
    try:
        result = await asyncio.to_thread(inspect_absolute, req.query.get("file"))
        return web.json_response(result, headers={"Cache-Control": "no-store"})
    except (ValueError, OSError) as error:
        if isinstance(error, ValueError):
            message = str(error)
        elif isinstance(error, PermissionError):
            message = "QQ 无法读取所选文件或无法经过上级目录，请检查飞牛中的访问权限。"
        elif isinstance(error, FileNotFoundError):
            message = "所选文件或上级目录已不存在，请重新选择。"
        elif isinstance(error, NotADirectoryError):
            message = "所选路径包含不可用目录或链接，请选择安装包所在的实际目录。"
        else:
            message = "NAS 无法访问所选文件，请重新选择。"
        return web.json_response({"error": message}, status=400, headers={"Cache-Control": "no-store"})


def authorized(data):
    return (isinstance(data, dict) and isinstance(data.get("nonce"), str)
            and data["nonce"].isascii() and secrets.compare_digest(data["nonce"], NONCE))


async def nas_install(req):
    try:
        data = await req.json()
    except (ValueError, UnicodeError):
        raise web.HTTPBadRequest() from None
    if not authorized(data):
        raise web.HTTPForbidden()
    if state["busy"] or ready.is_set():
        return web.json_response({"error": "已有安装任务，请稍候。"}, status=409)
    # No archive bytes pass through the browser. Reserve the only slot before
    # returning 202, and keep processing when the browser closes or reconnects.
    state.update(busy=True, error=False, message="正在读取 NAS 安装包…")
    start_background(CACHE / "upload.part", data)
    return web.json_response({"accepted": True}, status=202)


async def transfer(req):
    ws = web.WebSocketResponse(max_msg_size=600*1024, heartbeat=20)
    await ws.prepare(req)
    reserved = False
    background = False
    path = CACHE / "upload.part"
    try:
        data = await asyncio.wait_for(ws.receive_json(), 10)
        if not authorized(data):
            await ws.close(code=1008)
            return ws
        if state["busy"] or ready.is_set():
            await ws.send_json({"error": "已有安装任务，请稍候。"})
            return ws
        if data.get("op") != "upload":
            await ws.send_json({"error": "请选择电脑端安装包。"})
            return ws
        size = data.get("size")
        if type(size) != int or not 0 < size <= LIMIT:
            await ws.send_json({"error": "请选择 512 MiB 以内的 .deb 文件"})
            return ws
        state.update(busy=True, error=False, message="正在接收本地文件…")
        reserved = True
        with path.open("wb") as out:
            while size:
                await ws.send_json({"next": True})
                msg = await asyncio.wait_for(ws.receive(), 60)
                if msg.type != WSMsgType.BINARY or not 0 < len(msg.data) <= size:
                    raise ValueError("电脑安装包没有传完整，请重新上传。")
                out.write(msg.data)
                size -= len(msg.data)
        state["message"] = "上传完成，正在校验安装包…"
        start_background(path)
        background = True
        await ws.send_json({"accepted": True})
    except Exception as error:
        if isinstance(error, (ConnectionError, asyncio.TimeoutError)):
            error = ValueError("电脑安装包没有传完整，请重新上传。")
        if not background:
            reason = failure(error)
            if reserved:
                state.update(message=reason, error=True)
            with contextlib.suppress(ConnectionError):
                await ws.send_json({"error": reason})
    finally:
        if reserved and not background:
            if not state["error"]:
                state.update(message="电脑安装包没有传完整，请重新上传。", error=True)
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
            state["busy"] = False
        await ws.close()
    return ws


async def main():
    if (DATA / "client" / "qq").is_file():
        return
    CACHE.mkdir(mode=0o700, exist_ok=True)
    app=web.Application(middlewares=[guard])
    app.add_routes([web.get(BASE+"/",page),web.get(BASE+"/setup-status",status),web.get(BASE+"/picker-result",picker_result),web.get(BASE+"/nas-files",nas_listing),web.post(BASE+"/setup-nas-install",nas_install),web.get(BASE+"/setup-transfer",transfer)])
    runner=web.AppRunner(app)
    await runner.setup()
    SOCKET.unlink(missing_ok=True)
    await web.UnixSite(runner,str(SOCKET)).start()
    job=asyncio.create_task(initial())
    await ready.wait()
    await asyncio.sleep(1)
    await job
    if installation_task is not None:
        await installation_task
    await runner.cleanup()


if __name__=="__main__":
    asyncio.run(main())
    os.execv("/usr/bin/python3",["python3",str(HERE/"server.py")])
