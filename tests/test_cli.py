"""用真实浏览器和本地 HTTP 服务测试命令行"""
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from PIL import Image

from kina_archive import cli
from kina_archive.db import ArchiveDB
from kina_archive.screenshot import Screenshotter, ScreenshotError


@pytest.fixture(scope="session")
def browser(tmp_path_factory):
    try:
        return Screenshotter(str(tmp_path_factory.mktemp("browser"))).browser_info
    except ScreenshotError:
        pytest.skip("没有可用的浏览器")


@pytest.fixture
def site(browser):
    pages = {"/": "<body style='margin:0'><div style='height:3000px;background:#abc'>v1</div>"}

    stop = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/hang.png":
                stop.wait(60)
                return
            body = pages.get(self.path, "").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    server.pages = pages
    server.url = f"http://127.0.0.1:{server.server_port}/"
    yield server
    stop.set()
    server.shutdown()
    server.server_close()


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["kina-archive", *args])
        cli.main()

    return run


def snapshots(url):
    with ArchiveDB("archive.db") as db:
        return [dict(row) for row in reversed(db.get_snapshots(url))]


def changes(url):
    with ArchiveDB("archive.db") as db:
        return [dict(row) for row in db.get_changes(url)]


@pytest.mark.parametrize("options, height", [([], 1080), (["--viewport"], 1080), (["--full-page"], 3000)])
def test_snapshot_area(run, site, options, height):
    run("snapshot", site.url, *options)
    assert [(s["width"], s["height"]) for s in snapshots(site.url)] == [(1920, height)]


@pytest.mark.parametrize("options, height", [([], 1080), (["--full-page"], 3000)])
def test_watch_area(run, site, options, height):
    run("watch", site.url, "-i", "0", "-c", "1", *options)
    assert [s["height"] for s in snapshots(site.url)] == [height]


def test_viewport_conflicts_with_full_page(run):
    with pytest.raises(SystemExit) as e:
        run("snapshot", "http://127.0.0.1:9/", "--viewport", "--full-page")
    assert e.value.code == 2


@pytest.mark.parametrize("ignore", ["0,0,100%,20%", "0,0,100pct,20pct"])
def test_percentage_ignore(run, site, ignore):
    run("snapshot", site.url)
    site.pages["/"] = site.pages["/"].replace("v1", "v2")
    run("snapshot", site.url, "--ignore", ignore)
    assert [c["similarity"] for c in changes(site.url)] == [1.0]


def test_invalid_ignore_is_rejected_before_capture(run):
    with pytest.raises(SystemExit) as e:
        run("snapshot", "http://127.0.0.1:9/", "--ignore", "0,0,abc,1")
    assert e.value.code == 2
    assert not os.path.exists("archive.db")


def test_failed_capture_is_not_archived(run, site):
    dead = "http://127.0.0.1:9/"
    with pytest.raises(SystemExit) as e:
        run("snapshot", dead)
    assert e.value.code not in (0, None)
    assert snapshots(dead) == []
    assert os.listdir("snapshots") == []


def test_watch_survives_failures(run, site):
    dead = "http://127.0.0.1:9/"
    run("watch", dead, "-i", "0", "-c", "2")
    assert snapshots(dead) == []


def test_unchanged_page_keeps_archived_file(run, site):
    run("watch", site.url, "-i", "0", "-c", "3")
    [snap] = snapshots(site.url)
    assert os.path.exists(snap["image_path"])


@pytest.mark.parametrize("damage", ["delete", "corrupt", "truncate", "flip"])
def test_unusable_previous_image_starts_new_baseline(run, site, damage):
    run("snapshot", site.url)
    path = snapshots(site.url)[0]["image_path"]
    if damage == "delete":
        os.remove(path)
    else:
        with open(path, "rb") as f:
            data = f.read()
        middle = len(data) // 2
        damaged = {
            "corrupt": b"broken",
            "truncate": data[:middle],
            "flip": data[:middle] + bytes(64) + data[middle + 64:],
        }[damage]
        with open(path, "wb") as f:
            f.write(damaged)
    site.pages["/"] = site.pages["/"].replace("v1", "v2")
    run("snapshot", site.url)
    assert len(snapshots(site.url)) == 2
    assert changes(site.url) == []


def test_page_with_dialog_does_not_hang(run, site):
    site.pages["/"] += "<script>alert(1)</script>"
    run("snapshot", site.url, "--timeout", "30")
    assert len(snapshots(site.url)) == 1


def test_unresponsive_resource_does_not_fail_capture(run, site, tmp_path, monkeypatch):
    profiles = tmp_path / "tmp"
    profiles.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(profiles))
    site.pages["/"] += "<img src='/hang.png'>"
    run("snapshot", site.url, "--full-page", "--timeout", "10")
    assert snapshots(site.url)[0]["height"] >= 3000
    assert os.listdir(profiles) == []


def test_quiet_and_nested_output(run, site, capsys):
    run("-o", "a/b", "snapshot", site.url, "--quiet")
    assert capsys.readouterr().out == ""
    with Image.open(snapshots(site.url)[0]["image_path"]) as img:
        assert img.height == 1080


def test_report_without_database(run):
    with pytest.raises(SystemExit) as e:
        run("report")
    assert "archive.db" in e.value.code
    assert not os.path.exists("archive.db")
