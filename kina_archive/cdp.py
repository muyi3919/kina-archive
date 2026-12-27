"""通过 Chrome DevTools Protocol 截图（命令行 --screenshot 无法截取整页）"""
import base64
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time

import websocket

logger = logging.getLogger("kina_archive.cdp")

# 常见的 GPU 纹理边长上限，同时避免无限滚动页面占用过多内存
MAX_CAPTURE_HEIGHT = 16384


class CDPError(Exception):
    pass


class _Session:
    def __init__(self, ws_url: str, deadline: float):
        self.deadline = deadline
        self.session_id = None
        self._last_id = 0
        self._events = []
        # Chrome 会拒绝带 Origin 头的调试连接
        self._ws = websocket.create_connection(
            ws_url, timeout=self.remaining(), suppress_origin=True
        )

    def remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise CDPError("超时")
        return remaining

    def _send(self, method: str, params: dict) -> int:
        self._last_id += 1
        message = {"id": self._last_id, "method": method, "params": params}
        if self.session_id:
            message["sessionId"] = self.session_id
        self._ws.send(json.dumps(message))
        return self._last_id

    def _receive(self, max_wait: float = float("inf")) -> dict:
        self._ws.settimeout(min(self.remaining(), max_wait))
        message = json.loads(self._ws.recv())
        # 未处理的 alert/confirm 会一直阻塞页面加载
        if message.get("method") == "Page.javascriptDialogOpening":
            self._send("Page.handleJavaScriptDialog", {"accept": True})
        return message

    def call(self, method: str, **params) -> dict:
        call_id = self._send(method, params)
        while True:
            message = self._receive()
            if message.get("id") == call_id:
                if "error" in message:
                    raise CDPError(f"{method}: {message['error']['message']}")
                return message["result"]
            if "method" in message:
                self._events.append(message)

    def wait_event(self, predicate, max_wait: float = float("inf")) -> bool:
        """等待匹配的事件，超过 max_wait 秒返回 False"""
        give_up_at = time.monotonic() + max_wait
        while True:
            while self._events:
                if predicate(self._events.pop(0)):
                    return True
            remaining = give_up_at - time.monotonic()
            if remaining <= 0:
                return False
            try:
                message = self._receive(remaining)
            except websocket.WebSocketTimeoutException:
                continue
            if "method" in message:
                self._events.append(message)

    def close(self):
        self._ws.close()


def _read_ws_url(proc, deadline: float) -> str:
    urls = queue.Queue()

    def read_stderr():
        # 持续读取到结束，避免管道写满后阻塞浏览器
        with proc.stderr:
            for line in proc.stderr:
                match = re.search(r"DevTools listening on (ws://\S+)", line)
                if match:
                    urls.put(match.group(1))
        urls.put(None)

    threading.Thread(target=read_stderr, daemon=True).start()
    try:
        url = urls.get(timeout=max(0, deadline - time.monotonic()))
    except queue.Empty:
        raise CDPError("等待浏览器启动超时") from None
    if url is None:
        raise CDPError("浏览器启动失败")
    return url


def _capture(session: _Session, url: str, width: int, height: int, full_page: bool) -> bytes:
    target = session.call("Target.createTarget", url="about:blank")
    attached = session.call("Target.attachToTarget", targetId=target["targetId"], flatten=True)
    session.session_id = attached["sessionId"]

    session.call("Page.enable")
    session.call("Emulation.setDeviceMetricsOverride",
                 width=width, height=height, deviceScaleFactor=1, mobile=False)
    blank = session.call("Page.getFrameTree")["frameTree"]["frame"]
    session.call("Page.setLifecycleEventsEnabled", enabled=True)

    error = session.call("Page.navigate", url=url).get("errorText")
    if error:
        raise CDPError(error)

    def reached(name):
        def matches(event):
            if event["method"] != "Page.lifecycleEvent":
                return False
            params = event["params"]
            return (params["name"] == name and params["frameId"] == blank["id"]
                    and params["loaderId"] != blank["loaderId"])
        return matches

    session.wait_event(reached("DOMContentLoaded"))
    # 个别资源一直不响应时 load 不会触发，留一半时间用于截图
    if not session.wait_event(reached("load"), max_wait=session.remaining() / 2):
        logger.warning(f"部分资源未加载完，直接截图: {url}")

    if full_page:
        content_height = session.call("Page.getLayoutMetrics")["cssContentSize"]["height"]
        if content_height > MAX_CAPTURE_HEIGHT:
            logger.warning(f"页面高 {content_height}px，只截取前 {MAX_CAPTURE_HEIGHT}px")
        height = min(max(height, content_height), MAX_CAPTURE_HEIGHT)
    shot = session.call(
        "Page.captureScreenshot", format="png", captureBeyondViewport=full_page,
        clip={"x": 0, "y": 0, "width": width, "height": height, "scale": 1}
    )
    return base64.b64decode(shot["data"])


def _remove_profile(profile: str):
    # 主进程退出后，子进程可能还会短暂写入配置目录
    for _ in range(10):
        shutil.rmtree(profile, ignore_errors=True)
        if not os.path.exists(profile):
            return
        time.sleep(0.2)
    logger.warning(f"无法删除临时目录: {profile}")


def capture_png(browser_args: list, url: str, width: int, height: int,
                full_page: bool, timeout: float) -> bytes:
    """启动浏览器打开 url，返回 PNG 数据"""
    deadline = time.monotonic() + timeout
    profile = tempfile.mkdtemp(prefix="kina-archive-")
    proc = None
    try:
        proc = subprocess.Popen(
            browser_args + ["--remote-debugging-port=0", f"--user-data-dir={profile}", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            encoding="utf-8", errors="ignore"
        )
        session = _Session(_read_ws_url(proc, deadline), deadline)
        try:
            png = _capture(session, url, width, height, full_page)
            session.session_id = None
            session.call("Browser.close")
            return png
        finally:
            session.close()
    except websocket.WebSocketTimeoutException:
        raise CDPError(f"超时 ({timeout}s)") from None
    except websocket.WebSocketException as e:
        raise CDPError(f"与浏览器的连接中断: {e}") from None
    finally:
        if proc:
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        _remove_profile(profile)
