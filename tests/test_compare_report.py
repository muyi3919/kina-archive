from datetime import datetime

import pytest
from PIL import Image, ImageDraw

from kina_archive.compare import ImageComparator
from kina_archive.db import ArchiveDB
from kina_archive.report import ReportGenerator

MODES = ["pixel", "content", "phash"]


@pytest.fixture
def compare(tmp_path):
    comparator = ImageComparator(str(tmp_path / "out"))

    def compare(img1, img2, **kwargs):
        paths = [str(tmp_path / "1.png"), str(tmp_path / "2.png")]
        img1.save(paths[0])
        img2.save(paths[1])
        return comparator.compare(*paths, **kwargs)

    return compare


def striped(height, width=320):
    img = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(img)
    for y in range(0, height, 40):
        draw.rectangle([0, y, (y * 7) % width, y + 19], fill="black")
    return img


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("region", [(0, 0, 320, 160), (-10, -10, 400, 170)])
def test_change_inside_ignored_region(compare, mode, region):
    changed = striped(640)
    ImageDraw.Draw(changed).rectangle([0, 0, 320, 150], fill="red")
    assert compare(striped(640), changed, mode=mode)[0] < 1
    assert compare(striped(640), changed, mode=mode, ignore_regions=[region])[0] == 1


@pytest.mark.parametrize("mode", MODES)
def test_appended_content_counts_only_new_area(compare, mode):
    similarity = compare(striped(1000), striped(1100), mode=mode)[0]
    assert 0.85 < similarity < 0.95


@pytest.mark.parametrize("mode", MODES)
def test_everything_ignored(compare, mode):
    black, white = Image.new("RGB", (64, 64), "black"), Image.new("RGB", (64, 64), "white")
    assert compare(black, white, mode=mode, ignore_regions="0,0,100%,100%")[0] == 1


def test_phash_distinguishes_solid_colours(compare):
    black, white = Image.new("RGB", (64, 64), "black"), Image.new("RGB", (64, 64), "white")
    assert compare(black, white, mode="phash")[0] == 0


def test_diff_keeps_original_brightness(compare):
    gray = Image.new("RGB", (200, 200), (200, 200, 200))
    with Image.open(compare(gray, gray)[1]) as diff:
        assert diff.getpixel((100, 150)) == (200, 200, 200)


def test_report_escapes_url_and_has_balanced_css(tmp_path):
    db_path = str(tmp_path / "archive.db")
    url = "https://example.com/?q=<script>alert(1)</script>"
    with ArchiveDB(db_path) as db:
        old = db.add_snapshot(url, "a.png", "a" * 32, 1, 1, 1)
        new = db.add_snapshot(url, "b.png", "b" * 32, 1, 1, 1)
        db.add_change(url, old, new, None, 0.5, 1)
        detected_at = datetime.fromisoformat(db.get_changes(url)[0]["detected_at"])
        assert abs((datetime.now() - detected_at).total_seconds()) < 60

    path = ReportGenerator(db_path).generate(str(tmp_path / "report.html"))
    with open(path, encoding="utf-8") as f:
        html = f.read()
    assert "<script>alert(1)" not in html
    css = html.split("<style>")[1].split("</style>")[0]
    assert css.count("{") == css.count("}")
