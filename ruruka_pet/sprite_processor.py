"""角色立绘与绿幕精灵图处理工具。"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

from .config import normalize_pet_outfit

RAW_DIR = Path(__file__).resolve().parent.parent / "assets" / "raw"
GENERATED_DIR = Path(__file__).resolve().parent.parent / "assets" / "generated"
SPRITES_DIR = Path(__file__).resolve().parent.parent / "assets" / "sprites"

OUTFIT_DIRS: dict[str, tuple[Path, Path]] = {
    "shadow": (RAW_DIR, SPRITES_DIR / "2d"),
    "arcana_white": (GENERATED_DIR / "arcana_white", SPRITES_DIR / "arcana_white"),
    "casual": (GENERATED_DIR / "casual", SPRITES_DIR / "casual"),
}


def _is_chroma_green(r: int, g: int, b: int) -> bool:
    """判断像素是否属于绿幕背景（包含封闭发丝间隙中的绿幕）。"""
    return g > 95 and g > r * 1.18 and g > b * 1.18 and (g - max(r, b)) > 24


def remove_green_screen(src_path: Path, dst_path: Path, target_height: int = 440) -> Path:
    """全局抠除绿幕背景（含封闭发丝间隙），并做边缘去溢色与抗锯齿裁切。"""
    img = Image.open(src_path).convert("RGBA")
    w, h = img.size
    px = img.load()

    bg_mask = bytearray(w * h)
    for y in range(h):
        for x in range(w):
            r, g, b, a = px[x, y]
            if a < 20 or _is_chroma_green(r, g, b):
                bg_mask[y * w + x] = 1

    # 清除背景像素，并对全图残留绿色环境溢色（如半透明紫纱边缘）做无绿化去溢色
    for y in range(h):
        for x in range(w):
            idx = y * w + x
            if bg_mask[idx]:
                px[x, y] = (0, 0, 0, 0)
                continue
            r, g, b, a = px[x, y]
            near_bg = False
            for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
                if 0 <= nx < w and 0 <= ny < h and bg_mask[ny * w + nx]:
                    near_bg = True
                    break
            max_rb = max(r, b)
            if g > max_rb + 3:
                excess = g - max_rb
                # 半透明紫纱处偏冷色，抑制绿通道回紫灰；轮廓邻接像素额外柔化 Alpha
                new_g = min(g, int(r * 0.45 + b * 0.55)) if b >= r else max_rb
                new_a = a
                if near_bg:
                    new_a = max(0, min(255, int(a * max(0.2, 1.0 - excess / 100.0))))
                px[x, y] = (r, new_g, b, new_a)

    # 裁剪透明边界并留一点呼吸边距
    bbox = img.getbbox()
    if bbox:
        pad = 8
        crop_box = (
            max(0, bbox[0] - pad),
            max(0, bbox[1] - pad),
            min(w, bbox[2] + pad),
            min(h, bbox[3] + pad),
        )
        img = img.crop(crop_box)

    if img.height > target_height:
        new_w = max(1, int(img.width * (target_height / img.height)))
        img = img.resize((new_w, target_height), Image.Resampling.LANCZOS)

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(dst_path, "PNG")
    return dst_path


def build_tarot_card_sprite(src_path: Path, dst_path: Path, target_height: int = 380) -> Path:
    """将参考插画制作成带紫金边框的圆角塔罗立绘卡片。"""
    img = Image.open(src_path).convert("RGBA")
    new_w = max(1, int(img.width * (target_height / img.height)))
    img = img.resize((new_w, target_height), Image.Resampling.LANCZOS)

    mask = Image.new("L", img.size, 0)
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle((0, 0, img.width - 1, img.height - 1), radius=22, fill=255)
    img.putalpha(mask)

    # 叠一层细紫金外框
    frame = Image.new("RGBA", (img.width + 8, img.height + 8), (0, 0, 0, 0))
    fdraw = ImageDraw.Draw(frame)
    fdraw.rounded_rectangle(
        (0, 0, frame.width - 1, frame.height - 1),
        radius=25,
        fill=(24, 16, 42, 230),
        outline=(235, 195, 110, 235),
        width=3,
    )
    frame.paste(img, (4, 4), img)

    # 加轻微阴影轮廓
    shadow = Image.new("RGBA", (frame.width + 12, frame.height + 12), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(shadow)
    sdraw.rounded_rectangle(
        (6, 6, frame.width + 5, frame.height + 5),
        radius=26,
        fill=(120, 65, 220, 90),
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(4))
    shadow.paste(frame, (6, 6), frame)

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    shadow.save(dst_path, "PNG")
    return dst_path


def _find_raw_sprite(raw_dir: Path, mood: str) -> Path | None:
    direct = raw_dir / f"ruruka_{mood}.png"
    if direct.exists():
        return direct
    versioned = sorted(raw_dir.glob(f"ruruka_{mood}-v*.png"))
    if versioned:
        return versioned[-1]
    return None


def ensure_sprites(outfit: str = "shadow") -> dict[str, Path]:
    """确保指定形态的 2D 透明精灵图已处理就绪并返回路径映射。"""
    normalized = normalize_pet_outfit(outfit)
    raw_dir, style_out_dir = OUTFIT_DIRS.get(normalized, OUTFIT_DIRS["shadow"])
    style_out_dir.mkdir(parents=True, exist_ok=True)
    result: dict[str, Path] = {}

    for mood in ("idle", "icecream", "thinking", "alert"):
        raw_file = _find_raw_sprite(raw_dir, mood)
        dst_file = style_out_dir / f"ruruka_{mood}.png"
        if raw_file is not None and (
            not dst_file.exists() or raw_file.stat().st_mtime > dst_file.stat().st_mtime
        ):
            remove_green_screen(raw_file, dst_file)
        if dst_file.exists():
            result[mood] = dst_file

    # 若新形态素材缺失，兜底回退到默认暗影形态
    if not result and normalized != "shadow":
        return ensure_sprites("shadow")

    card_dst = SPRITES_DIR / "ruruka_card.png"
    local_ref = RAW_DIR / "reference_art.jpg"
    if local_ref.exists() and not card_dst.exists():
        build_tarot_card_sprite(local_ref, card_dst)
    if card_dst.exists():
        result["card"] = card_dst

    return result
