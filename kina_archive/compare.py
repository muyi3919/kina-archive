import os
import re
import hashlib
from pathlib import Path
from datetime import datetime

import numpy as np
from PIL import Image, ImageDraw, ImageFont

# 阈值常量
PIXEL_DIFF_THRESHOLD = 30      # 像素级 RGB 差异阈值
CONTENT_GRAD_THRESHOLD = 20    # 内容结构梯度差异阈值
PHASH_SIZE = (32, 32)          # 感知哈希缩放尺寸
PHASH_FLAT_RANGE = 8           # 灰度极差不超过此值视为纯色图
SIMILARITY_LOW = 0.2           # 极低相似度警告线
SIMILARITY_CHANGE = 0.95      # 明显变化检测线


def _load_font(size=20, bold=False):
    import platform
    font_paths = []
    system = platform.system()
    if system == "Windows":
        font_paths = [
            "C:\\Windows\\Fonts\\msyh.ttc",
            "C:\\Windows\\Fonts\\msyhbd.ttc",
            "C:\\Windows\\Fonts\\simhei.ttf",
            "C:\\Windows\\Fonts\\segoeui.ttf",
            "C:\\Windows\\Fonts\\arial.ttf",
        ]
    elif system == "Darwin":
        font_paths = [
            "/System/Library/Fonts/PingFang.ttc",
            "/Library/Fonts/Arial.ttf",
        ]
    else:
        font_paths = [
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
            "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
            "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
    for fp in font_paths:
        if os.path.exists(fp):
            try:
                return ImageFont.truetype(fp, size)
            except:
                pass
    return ImageFont.load_default()


def _parse_regions(regions_str: str, img_width: int, img_height: int) -> list:
    """解析忽略区域 "x,y,w,h;..."，支持百分比坐标（% 或 pct 后缀）"""
    if not regions_str:
        return None
    regions = []
    for part in regions_str.split(";"):
        values = [c.strip() for c in part.split(",")]
        if len(values) != 4:
            raise ValueError(f"忽略区域需要 4 个值 x,y,w,h: {part!r}")
        coords = []
        for value, ref in zip(values, (img_width, img_height, img_width, img_height)):
            match = re.fullmatch(r"(.+?)(?:%|pct)", value)
            coords.append(int(float(match.group(1)) / 100 * ref) if match else int(value))
        regions.append(tuple(coords))
    return regions


def _load_pair(img1_path: str, img2_path: str, ignore_regions, color_mode: str) -> tuple:
    """
    读取两张图并左上角对齐，补边到相同尺寸

    Returns:
        (img1, img2, ignored, unmatched)，后两者为布尔掩码：
        忽略区域，以及只有其中一张图覆盖到的区域
    """
    images = []
    for path in (img1_path, img2_path):
        with Image.open(path) as img:
            images.append(img.convert(color_mode))
    width = max(img.width for img in images)
    height = max(img.height for img in images)

    unmatched = np.zeros((height, width), dtype=bool)
    padded = []
    for img in images:
        unmatched[img.height:, :] = True
        unmatched[:, img.width:] = True
        canvas = Image.new(color_mode, (width, height), "white")
        canvas.paste(img, (0, 0))
        padded.append(canvas)

    if isinstance(ignore_regions, str):
        ignore_regions = _parse_regions(ignore_regions, width, height)
    ignored = np.zeros((height, width), dtype=bool)
    for x, y, w, h in ignore_regions or []:
        ignored[max(y, 0):max(y + h, 0), max(x, 0):max(x + w, 0)] = True

    return padded[0], padded[1], ignored, unmatched & ~ignored


def _similarity(diff_count: int, valid_count: int) -> float:
    return 1 - diff_count / valid_count if valid_count else 1.0


class ImageComparator:
    """图片对比器，支持多种对比模式"""

    def __init__(self, output_dir: str = "snapshots"):
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)

    def compare(self, img1_path: str, img2_path: str, mode: str = "pixel",
                ignore_regions=None) -> tuple:
        """
        对比两张图片

        Args:
            img1_path: 旧图路径
            img2_path: 新图路径
            mode: 对比模式 - "pixel"(像素级) / "phash"(感知哈希) / "content"(内容结构)
            ignore_regions: 忽略区域，[(x, y, w, h), ...] 或 "x,y,w,h;..." 字符串（支持百分比）

        Returns:
            (similarity, diff_path, pixel_diff_count)
        """
        if mode == "phash":
            return self._compare_phash(img1_path, img2_path, ignore_regions)
        elif mode == "content":
            return self._compare_content(img1_path, img2_path, ignore_regions)
        else:
            return self._compare_pixel(img1_path, img2_path, ignore_regions)

    def _compare_pixel(self, img1_path: str, img2_path: str, ignore_regions=None) -> tuple:
        """像素级对比"""
        img1, img2, ignored, unmatched = _load_pair(img1_path, img2_path, ignore_regions, "RGB")
        a, b = np.asarray(img1), np.asarray(img2)

        changed = unmatched.copy()
        visual = np.empty_like(a)
        # 分段计算，避免整页长图占用过多内存
        for top in range(0, a.shape[0], 1024):
            rows = slice(top, top + 1024)
            old, new = a[rows].astype(np.int32), b[rows].astype(np.int32)
            changed[rows] |= ((old - new) ** 2).sum(axis=2) > PIXEL_DIFF_THRESHOLD ** 2
            visual[rows] = ((old + new).sum(axis=2) // 6)[..., None]
        changed &= ~ignored
        visual[changed] = (255, 50, 50)
        visual[ignored] = (50, 50, 80)

        diff_count = int(changed.sum())
        similarity = _similarity(diff_count, int((~ignored).sum()))

        diff = self._add_overlay(Image.fromarray(visual), similarity, diff_count, img1.size, mode="像素级")
        return similarity, self._save_diff(diff, img1_path, img2_path), diff_count

    def _compare_phash(self, img1_path: str, img2_path: str, ignore_regions=None) -> tuple:
        """感知哈希对比（忽略细微视觉差异）"""
        img1, img2, ignored, unmatched = _load_pair(img1_path, img2_path, ignore_regions, "RGB")

        def touched_cells(mask):
            scaled = Image.fromarray(mask.astype(np.uint8) * 255).resize(PHASH_SIZE, Image.BOX)
            return np.asarray(scaled) > 0

        def gray_cells(img):
            pixels = np.array(img.convert("L"))
            # 先抹平忽略区域，避免缩放时渗入相邻格子
            pixels[ignored] = 0
            return np.asarray(Image.fromarray(pixels).resize(PHASH_SIZE, Image.LANCZOS), dtype=np.int32)

        valid = ~touched_cells(ignored)
        unmatched_cells = valid & touched_cells(unmatched)
        common = valid & ~unmatched_cells

        hamming = int(unmatched_cells.sum())
        if common.any():
            cells1, cells2 = gray_cells(img1)[common], gray_cells(img2)[common]
            if max(np.ptp(cells1), np.ptp(cells2)) <= PHASH_FLAT_RANGE:
                # 纯色图的哈希不含信息，改为比较亮度
                hamming += round(abs(cells1.mean() - cells2.mean()) / 255 * cells1.size)
            else:
                hamming += int(((cells1 > cells1.mean()) != (cells2 > cells2.mean())).sum())
        similarity = _similarity(hamming, int(valid.sum()))

        diff = Image.blend(img1, img2, alpha=0.5)
        diff = self._add_overlay(diff, similarity, hamming, img1.size, mode="感知哈希")
        return similarity, self._save_diff(diff, img1_path, img2_path), hamming

    def _compare_content(self, img1_path: str, img2_path: str, ignore_regions=None) -> tuple:
        """内容结构对比（忽略背景/颜色变化，关注布局结构）"""
        img1, img2, ignored, unmatched = _load_pair(img1_path, img2_path, ignore_regions, "RGB")

        # 使用边缘检测（简化版：相邻像素差异）
        def gradient(img):
            gray = np.asarray(img.convert("L"), dtype=np.int16)
            return (np.abs(gray[:-1, :-1] - gray[:-1, 1:])
                    + np.abs(gray[:-1, :-1] - gray[1:, :-1]))

        valid = ~ignored[:-1, :-1]
        changed = np.abs(gradient(img1) - gradient(img2)) > CONTENT_GRAD_THRESHOLD
        changed = (changed | unmatched[:-1, :-1]) & valid

        diff_count = int(changed.sum())
        similarity = _similarity(diff_count, int(valid.sum()))

        diff = Image.blend(img1, img2, alpha=0.5)
        diff = self._add_overlay(diff, similarity, diff_count, img1.size, mode="内容结构")
        return similarity, self._save_diff(diff, img1_path, img2_path), diff_count

    def _add_overlay(self, img: Image, similarity: float, diff_count: int, 
                     size: tuple, mode: str = "像素级") -> Image:
        """添加信息覆盖层"""
        overlay = ImageDraw.Draw(img)
        font = _load_font(24, bold=True)
        font_small = _load_font(16)

        # 背景条
        overlay.rectangle([0, 0, size[0], 60], fill=(0, 0, 0))

        # 相似度颜色
        if similarity > SIMILARITY_CHANGE:
            sim_color = (100, 255, 100)
        elif similarity > 0.9:
            sim_color = (255, 200, 100)
        elif similarity > 0.5:
            sim_color = (255, 100, 100)
        else:
            sim_color = (255, 50, 50)

        overlay.text((10, 8), f"相似度: {similarity:.2%}", fill=sim_color, font=font)
        overlay.text((250, 8), f"差异: {diff_count}", fill=(255, 255, 255), font=font)
        overlay.text((450, 8), f"模式: {mode}", fill=(200, 200, 200), font=font_small)
        overlay.text((650, 8), f"分辨率: {size[0]}x{size[1]}", fill=(200, 200, 200), font=font_small)

        # 极低相似度警告
        if similarity < SIMILARITY_LOW:
            overlay.rectangle([0, 60, size[0], 110], fill=(80, 0, 0))
            warning_font = _load_font(20, bold=True)
            overlay.text((10, 65), "⚠️  相似度极低，可能是验证码/故障页面", fill=(255, 100, 100), font=warning_font)

        return img

    def _save_diff(self, diff_img: Image, img1_path: str, img2_path: str) -> str:
        """保存差异图，使用精确时间戳避免覆盖"""
        # 使用精确时间戳 + 图片哈希，确保每次对比都有唯一文件名
        hash_input = f"{img1_path}|{img2_path}|{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}"
        name_hash = hashlib.md5(hash_input.encode()).hexdigest()[:12]
        diff_name = f"diff_{name_hash}.png"
        diff_path = str(self.output_dir / diff_name)
        diff_img.save(diff_path)
        return diff_path
