import os
import re
import subprocess
import platform
import logging
import uuid
from pathlib import Path
from urllib.parse import urlparse
from datetime import datetime, timedelta

from PIL import Image

from .cdp import CDPError, capture_png

logger = logging.getLogger("kina_archive.screenshot")


class ScreenshotError(Exception):
    """截图失败"""


# 浏览器检测配置
BROWSER_CONFIGS = {
    "chrome": {
        "name": "Google Chrome",
        "win_paths": [
            r"C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
            r"C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe",
            r"C:\\Program Files\\Chromium\\Application\\chrome.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\\Google\\Chrome\\Application\\chrome.exe"),
        ],
        "mac_path": "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "linux_cmds": ["chromium-browser", "chromium", "google-chrome", "chrome"],
        "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    },
    "edge": {
        "name": "Microsoft Edge",
        "win_paths": [
            r"C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe",
            r"C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\\Microsoft\\Edge\\Application\\msedge.exe"),
        ],
        "mac_path": "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        "linux_cmds": ["microsoft-edge", "edge"],
        "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36 Edg/126.0.0.0",
    },
    "firefox": {
        "name": "Mozilla Firefox",
        "win_paths": [
            r"C:\\Program Files\\Mozilla Firefox\\firefox.exe",
            r"C:\\Program Files (x86)\\Mozilla Firefox\\firefox.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\\Mozilla Firefox\\firefox.exe"),
        ],
        "mac_path": "/Applications/Firefox.app/Contents/MacOS/firefox",
        "linux_cmds": ["firefox"],
        "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:127.0) Gecko/20100101 Firefox/127.0",
    },
}


def _chrome_args(cmd, width, height, user_agent):
    """Chrome/Edge 启动参数"""
    return [
        cmd,
        "--headless",
        "--disable-gpu",
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--disable-extensions",
        "--disable-software-rasterizer",
        "--hide-scrollbars",
        "--disable-blink-features=AutomationControlled",
        f"--user-agent={user_agent}",
        f"--window-size={width},{height}",
    ]


def _firefox_screenshot_args(cmd, url, filepath, width, height, full_page):
    """Firefox 截图参数"""
    # Firefox 只在 --window-size 省略高度时才截取整页
    window_size = str(width) if full_page else f"{width},{height}"
    return [
        cmd,
        "--headless",
        f"--window-size={window_size}",
        f"--screenshot={filepath}",
        url,
    ]


class Screenshotter:
    def __init__(self, output_dir: str = "snapshots", browser: str = None, timeout: int = 60):
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.system = platform.system()
        self.browser_info = self._detect_browser(browser)
        self.timeout = timeout
        logger.info(f"Screenshotter initialized, browser={self.browser_info['key']}, timeout={timeout}s")

    def _detect_browser(self, preferred: str = None) -> dict:
        """检测可用浏览器，支持指定优先级"""
        system = self.system

        if preferred and preferred in BROWSER_CONFIGS:
            result = self._try_browser(preferred, BROWSER_CONFIGS[preferred])
            if result:
                return result
            logger.warning(f"指定的浏览器 {preferred} 未找到，尝试其他浏览器...")

        for key, config in BROWSER_CONFIGS.items():
            if preferred and key == preferred:
                continue
            result = self._try_browser(key, config)
            if result:
                return result

        raise ScreenshotError(
            "未检测到任何支持的浏览器，请安装 Google Chrome / Chromium、Microsoft Edge 或 Mozilla Firefox"
        )

    def _try_browser(self, key: str, config: dict) -> dict:
        """尝试检测单个浏览器"""
        system = self.system

        if system == "Windows":
            for p in config["win_paths"]:
                if os.path.exists(p):
                    logger.info(f"检测到 {config['name']}: {p}")
                    return {"key": key, "cmd": p, "config": config}
            for cmd in [key] + config.get("win_cmds", []):
                try:
                    result = subprocess.run(
                        [cmd, "--version"], capture_output=True, text=True,
                        timeout=5, shell=True, encoding="utf-8", errors="ignore"
                    )
                    if result.returncode == 0:
                        logger.info(f"检测到 {config['name']}: {result.stdout.strip()}")
                        return {"key": key, "cmd": cmd, "config": config}
                except:
                    pass

        elif system == "Darwin":
            if os.path.exists(config["mac_path"]):
                logger.info(f"检测到 {config['name']}: {config['mac_path']}")
                return {"key": key, "cmd": config["mac_path"], "config": config}

        for cmd in config["linux_cmds"]:
            try:
                result = subprocess.run(
                    [cmd, "--version"], capture_output=True, text=True,
                    timeout=5, encoding="utf-8", errors="ignore"
                )
                if result.returncode == 0:
                    logger.info(f"检测到 {config['name']}: {result.stdout.strip()}")
                    return {"key": key, "cmd": cmd, "config": config}
            except (FileNotFoundError, subprocess.TimeoutExpired):
                continue

        return None

    def capture(self, url: str, width: int = 1920, height: int = 1080,
                full_page: bool = False) -> tuple:
        """截图并返回 (路径, 宽, 高)，失败时抛出 ScreenshotError"""
        target = url if "://" in url else "http://" + url
        domain = re.sub(r"[^A-Za-z0-9-]", "_", urlparse(target).netloc.rpartition("@")[2])
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filepath = self.output_dir / f"{domain}_{timestamp}_{uuid.uuid4().hex[:8]}.png"

        logger.info(f"执行截图: {self.browser_info['cmd']}")
        try:
            if self.browser_info["key"] == "firefox":
                self._firefox_screenshot(target, filepath, width, height, full_page)
            else:
                self._chrome_screenshot(target, filepath, width, height, full_page)
            with Image.open(filepath) as img:
                img_width, img_height = img.size
        except (CDPError, OSError, subprocess.SubprocessError) as e:
            if filepath.exists():
                filepath.unlink()
            if isinstance(e, subprocess.TimeoutExpired):
                e = f"超时 ({self.timeout}s)"
            raise ScreenshotError(f"截图失败: {url}: {e}") from None
        return str(filepath), img_width, img_height

    def _chrome_screenshot(self, url: str, filepath: Path,
                           width: int, height: int, full_page: bool):
        args = _chrome_args(self.browser_info["cmd"], width, height,
                            self.browser_info["config"]["user_agent"])
        filepath.write_bytes(capture_png(args, url, width, height, full_page, self.timeout))

    def _firefox_screenshot(self, url: str, filepath: Path,
                            width: int, height: int, full_page: bool):
        subprocess.run(
            _firefox_screenshot_args(self.browser_info["cmd"], url, str(filepath.resolve()),
                                     width, height, full_page),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=self.timeout
        )

    def cleanup_old(self, days: int = 30):
        """清理旧截图"""
        cutoff = datetime.now() - timedelta(days=days)
        count = 0
        for f in self.output_dir.glob("*.png"):
            if f.stat().st_mtime < cutoff.timestamp():
                f.unlink()
                count += 1
        logger.info(f"清理了 {count} 个旧截图")
        return count
