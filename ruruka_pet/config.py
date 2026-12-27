"""应用配置与持久化管理。"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path

CONFIG_DIR = Path.home() / ".ruruka_pet"
CONFIG_FILE = CONFIG_DIR / "config.json"
TOKEN_FILE = CONFIG_DIR / "oauth_token.json"
QUOTA_CACHE_FILE = CONFIG_DIR / "quota_cache.json"

VALID_ANIMATION_FPS = (30, 60, 90)
DEFAULT_ANIMATION_FPS = 60

PET_OUTFITS = (
    ("shadow", "暗影天使（黑紫）"),
    ("arcana_white", "奥秘天使（纯白）"),
    ("casual", "日常常服"),
)
VALID_PET_OUTFITS = tuple(k for k, _ in PET_OUTFITS)
DEFAULT_PET_OUTFIT = "shadow"


def normalize_animation_fps(value: object) -> int:
    """将动画帧率规范化为支持的档位（30 / 60 / 90 FPS），默认 60 FPS。"""
    try:
        fps = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_ANIMATION_FPS
    return fps if fps in VALID_ANIMATION_FPS else DEFAULT_ANIMATION_FPS


def normalize_pet_outfit(value: object) -> str:
    """将桌宠形态规范化为支持的 2D 形态键名。"""
    key = str(value or "").strip().lower()
    return key if key in VALID_PET_OUTFITS else DEFAULT_PET_OUTFIT


@dataclass
class PetConfig:
    """桌宠运行配置。"""

    selected_model_id: str = ""
    refresh_interval_sec: int = 60
    always_on_top: bool = True
    pet_scale: float = 1.0
    pet_outfit: str = DEFAULT_PET_OUTFIT  # shadow | arcana_white | casual
    animation_fps: int = DEFAULT_ANIMATION_FPS  # 30 | 60 | 90
    show_particles: bool = True
    show_magic_circle: bool = True
    show_all_models: bool = False
    compact_single_group: bool = False  # False=展示全部精简模型组(推荐), True=仅看当前选中组
    hide_quota_dock: bool = False  # True=收起下方额度看板，仅保留露露卡立绘
    lock_position: bool = False  # True=锁定桌宠位置，防止鼠标误拖
    roam_enabled: bool = True  # True=3分钟未操作鼠标时在桌面自由漫步（全屏视频/游戏自动暂停）
    roam_idle_sec: int = 180  # 触发桌面漫步的闲置秒数（默认 3 分钟）
    quota_source: str = "auto"  # auto | google_oauth | local_import | demo
    proxy_url: str = ""
    use_system_proxy: bool = True
    udp_port: int = 18999
    enable_udp_listener: bool = True
    window_x: int | None = None
    window_y: int | None = None
    card_mode: bool = False  # False=Q版动态立绘, True=精美立绘卡片
    voice_enabled: bool = True
    voice_engine: str = "custom"  # custom(仅动画原声语音包) | auto(原声优先->Edge->Win) | edge | windows
    voice_speaker: str = "ja-JP-NanamiNeural"  # ja-JP-NanamiNeural | ja-JP-KeitaNeural | Microsoft Ayumi | Microsoft Haruka Desktop
    voice_rate: int = 0  # -30 ~ +30 (%)
    voice_pitch: int = 6  # -20 ~ +20 (Hz, Edge-TTS 有效；微升+6Hz更贴近少女音色)
    voice_volume: int = 80  # 0 ~ 100
    voice_idle_enabled: bool = False  # 120秒定时自言自语是否自动发声


def load_config() -> PetConfig:
    """读取用户配置，文件不存在或损坏时返回默认配置。"""
    if not CONFIG_FILE.exists():
        return PetConfig()
    try:
        raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        defaults = asdict(PetConfig())
        merged = {k: raw.get(k, v) for k, v in defaults.items()}
        merged["animation_fps"] = normalize_animation_fps(merged.get("animation_fps"))
        merged["pet_outfit"] = normalize_pet_outfit(merged.get("pet_outfit"))
        return PetConfig(**merged)
    except Exception:
        return PetConfig()


def save_config(cfg: PetConfig) -> None:
    """持久化用户配置到 ~/.ruruka_pet/config.json。"""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(cfg), ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(CONFIG_FILE)
