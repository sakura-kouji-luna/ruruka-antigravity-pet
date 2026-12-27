"""森亚露露卡桌宠主界面（PyQt6 透明桌面精灵 + 常态化模型额度看板）。"""

from __future__ import annotations

import ctypes
import json
import math
import os
import random
import socket
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PyQt6.QtCore import (
    QObject,
    QPoint,
    QRect,
    QRectF,
    Qt,
    QTimer,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QAction,
    QColor,
    QCursor,
    QFont,
    QFontMetrics,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
    QRadialGradient,
    QTransform,
)
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QListView,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSlider,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from .autostart import (
    create_windows_shortcuts,
    ensure_app_icon,
    is_windows_autostart_enabled,
    set_windows_autostart,
)
from .character import (
    CHARACTER_NAME,
    STARTUP_GREETING_CN,
    STARTUP_GREETING_JA,
    MoodState,
    pick_quote,
)
from .config import (
    CONFIG_DIR,
    PET_OUTFITS,
    VALID_ANIMATION_FPS,
    PetConfig,
    normalize_animation_fps,
    normalize_pet_outfit,
    save_config,
)
from .quota_api import (
    ModelQuota,
    QuotaBucket,
    QuotaSnapshot,
    fetch_quota_snapshot,
    import_local_antigravity_token,
    load_quota_cache,
    load_saved_token,
    refresh_snapshot_countdowns,
    reset_http_session,
    run_google_oauth_login,
    snapshot_signature,
    summarize_network_error,
)
from .sprite_processor import ensure_sprites
from .roaming import (
    get_system_idle_seconds,
    is_fullscreen_or_game_active,
    should_allow_roaming,
)
from .voice import (
    RurukaVoicePlayer,
    ensure_voice_dirs,
    pick_custom_voice_clip,
)

LOG_FILE = CONFIG_DIR / "pet.log"


def _log(msg: str) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 后台线程 Worker（基于守护线程 + Qt 信号桥接，避免 QThread 销毁崩溃）
# ---------------------------------------------------------------------------


class QuotaWorker(QObject):
    finished = pyqtSignal(object)

    def __init__(self, cfg: PetConfig, force_refresh_meta: bool = False) -> None:
        super().__init__()
        self.cfg = cfg
        self.force_refresh_meta = force_refresh_meta

    def run(self) -> None:
        try:
            snapshot = fetch_quota_snapshot(self.cfg, force_refresh_meta=self.force_refresh_meta)
        except Exception as exc:
            _log(f"QuotaWorker error: {exc}")
            short_msg, detail = summarize_network_error(str(exc))
            cached = load_quota_cache()
            if cached is not None:
                cached.is_offline = True
                cached.is_cached = True
                cached.error_message = short_msg
                cached.error_detail = detail
                snapshot = cached
            else:
                from .quota_api import build_demo_snapshot

                snapshot = build_demo_snapshot(error_message=f"{short_msg} · 联网后自动同步")
                snapshot.is_offline = True
                snapshot.error_detail = detail
        self.finished.emit(snapshot)


class AuthWorker(QObject):
    success = pyqtSignal(str)
    failed = pyqtSignal(str)

    def __init__(self, mode: str, cfg: PetConfig) -> None:
        super().__init__()
        self.mode = mode
        self.cfg = cfg

    def run(self) -> None:
        try:
            if self.mode == "oauth":
                run_google_oauth_login(self.cfg)
                self.success.emit("Google 账号授权成功！")
            elif self.mode == "local":
                import_local_antigravity_token(self.cfg)
                self.success.emit("已成功导入本机 Antigravity 登录凭据！")
        except Exception as exc:
            _log(f"AuthWorker error: {exc}")
            self.failed.emit(str(exc))


class UdpEventServer(QObject):
    event_received = pyqtSignal(str, str)

    def __init__(self, port: int) -> None:
        super().__init__()
        self.port = port
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._sock:
            try:
                self._sock.close()
            except Exception:
                pass

    def _serve(self) -> None:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", self.port))
            sock.settimeout(1.0)
            self._sock = sock
        except OSError:
            return

        while not self._stop.is_set():
            try:
                data, _ = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                text = data.decode("utf-8", errors="ignore").strip()
                if text.startswith("{"):
                    obj = json.loads(text)
                    ev = str(obj.get("event", "")).lower()
                    msg = str(obj.get("message") or obj.get("msg") or "")
                else:
                    ev = text.lower()
                    msg = ""
                if ev:
                    self.event_received.emit(ev, msg)
            except Exception:
                continue


# ---------------------------------------------------------------------------
# 粒子与立绘画布
# ---------------------------------------------------------------------------


@dataclass
class MagicParticle:
    angle: float
    radius_x: float
    y_offset: float
    angular_speed: float
    vy: float
    life: float
    max_life: float
    size: float
    kind: str  # "star" | "butterfly"
    hue: QColor


class RurukaCanvas(QWidget):
    """露露卡 2D 透明立绘绘制区：轻盈浮动呼吸、脚下旋转魔法阵与紫金星芒粒子。"""

    clicked = pyqtSignal()
    double_clicked = pyqtSignal()
    drag_started = pyqtSignal()
    drag_moved = pyqtSignal(QPoint)
    drag_ended = pyqtSignal()
    context_requested = pyqtSignal(QPoint)

    def __init__(self, sprite_paths: dict[str, Path], cfg: PetConfig, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.cfg = cfg
        self.sprite_paths = sprite_paths
        self.pixmaps: dict[str, QPixmap] = {}
        self._scaled_cache: dict[tuple[str, int, int, float, bool], QPixmap] = {}
        self._glow_cache: dict[tuple[str, str, int, int, float], QPixmap] = {}
        self._shadow_cache: dict[tuple[int, int, int, float], QPixmap] = {}
        self._magic_circle_cache: dict[tuple[str, str, int, int, float, int], QPixmap] = {}
        self._particle_cache: dict[tuple[str, int, int, float], QPixmap] = {}
        self._reload_pixmaps()

        self.mood: MoodState = "idle"
        self.hovered = False
        self._roaming_running = False
        self._facing_left = False
        self._phase = 0.0
        self._circle_angle = 0.0
        self._particles: list[MagicParticle] = []
        self._drag_origin_global: QPoint | None = None
        self._dragging = False
        self._last_tick = time.monotonic()

        self.setMouseTracking(True)
        self._apply_size()

        self._anim_timer = QTimer(self)
        self._anim_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._anim_timer.timeout.connect(self._tick)
        self._update_timer_interval()

    def _update_timer_interval(self) -> None:
        """按用户设定的动画帧率（30 / 60 / 90 FPS）更新定时器，隐藏时自动停帧省电。"""
        if not self.isVisible():
            if self._anim_timer.isActive():
                self._anim_timer.stop()
            return
        fps = normalize_animation_fps(self.cfg.animation_fps)
        interval = max(1, 1000 // fps)  # 30->33ms, 60->16ms, 90->11ms
        if self._anim_timer.interval() != interval or not self._anim_timer.isActive():
            self._anim_timer.start(interval)

    def showEvent(self, event: Any) -> None:  # noqa: N802
        super().showEvent(event)
        self._last_tick = time.monotonic()
        self._update_timer_interval()

    def hideEvent(self, event: Any) -> None:  # noqa: N802
        if self._anim_timer.isActive():
            self._anim_timer.stop()
        super().hideEvent(event)

    def _clear_render_caches(self) -> None:
        self._scaled_cache.clear()
        self._glow_cache.clear()
        self._shadow_cache.clear()
        self._magic_circle_cache.clear()
        self._particle_cache.clear()

    def _reload_pixmaps(self) -> None:
        self.pixmaps.clear()
        self._clear_render_caches()
        for key, path in self.sprite_paths.items():
            pm = QPixmap(str(path))
            if not pm.isNull():
                self.pixmaps[key] = pm

    def update_sprites(self, sprite_paths: dict[str, Path]) -> None:
        self.sprite_paths = sprite_paths
        self._reload_pixmaps()
        self._apply_size()
        self.update()

    def _apply_size(self) -> None:
        scale = max(0.65, min(1.5, self.cfg.pet_scale))
        w = int(250 * scale)
        h = int(275 * scale)
        self.setFixedSize(w, h)

    def set_scale(self, scale: float) -> None:
        self.cfg.pet_scale = scale
        self._clear_render_caches()
        self._apply_size()
        self.update()

    def set_mood(self, mood: MoodState) -> None:
        self.mood = mood
        self.update()

    def set_roaming_motion(self, running: bool, facing_left: bool = False) -> None:
        new_run = bool(running)
        new_left = bool(facing_left) if new_run else False
        if new_run != self._roaming_running or new_left != self._facing_left:
            self._roaming_running = new_run
            self._facing_left = new_left
            self.update()

    def _active_key_and_pixmap(self) -> tuple[str, QPixmap | None]:
        if self.cfg.card_mode and "card" in self.pixmaps:
            return "card", self.pixmaps["card"]
        if self.mood in self.pixmaps:
            return self.mood, self.pixmaps[self.mood]
        if "idle" in self.pixmaps:
            return "idle", self.pixmaps["idle"]
        if "card" in self.pixmaps:
            return "card", self.pixmaps["card"]
        return "", None

    def _tick(self) -> None:
        now = time.monotonic()
        dt = max(0.004, min(0.12, now - self._last_tick))
        self._last_tick = now
        step = dt / 0.033

        self._phase += 0.07 * step
        self._circle_angle = (self._circle_angle + 0.6 * step) % 360.0

        if self.cfg.show_particles:
            if len(self._particles) < 16 and random.random() < min(0.6, 0.25 * step):
                w, h = self.width(), self.height()
                if self.cfg.pet_outfit == "arcana_white":
                    colors = [
                        QColor(255, 250, 236, 235),
                        QColor(252, 214, 128, 230),
                        QColor(251, 198, 224, 225),
                    ]
                else:
                    colors = [
                        QColor(216, 165, 255, 225),
                        QColor(246, 206, 118, 225),
                        QColor(186, 110, 255, 215),
                    ]
                self._particles.append(
                    MagicParticle(
                        angle=random.uniform(0.0, math.tau),
                        radius_x=random.uniform(w * 0.22, w * 0.39),
                        y_offset=random.uniform(h * 0.48, h * 0.84),
                        angular_speed=random.choice((-1.0, 1.0)) * random.uniform(0.025, 0.052),
                        vy=random.uniform(-0.95, -0.35),
                        life=0.0,
                        max_life=random.uniform(45.0, 80.0),
                        size=random.uniform(3.5, 7.0),
                        kind="butterfly" if random.random() < 0.38 else "star",
                        hue=random.choice(colors),
                    )
                )
            alive: list[MagicParticle] = []
            for p in self._particles:
                p.angle += p.angular_speed * step
                p.y_offset += p.vy * step
                p.life += step
                if p.life < p.max_life:
                    alive.append(p)
            self._particles = alive
        else:
            self._particles.clear()

        self.update()

    def _get_shadow_pixmap(self, w: int, h: int, dpr: float, bucket: int) -> QPixmap:
        key = (w, h, bucket, dpr)
        cached = self._shadow_cache.get(key)
        if cached is not None:
            return cached
        shadow_scale = 1.0 - ((bucket - 2) * 0.03)
        rx = max(8.0, w * 0.22 * shadow_scale)
        ry = max(4.0, h * 0.04 * shadow_scale)
        pw = max(2, int(math.ceil(rx * 2 + 4)))
        ph = max(2, int(math.ceil(ry * 2 + 4)))
        pm = QPixmap(max(1, int(round(pw * dpr))), max(1, int(round(ph * dpr))))
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        cx, cy = pw / 2.0, ph / 2.0
        grad = QRadialGradient(cx, cy, rx)
        grad.setColorAt(0.0, QColor(12, 6, 28, 125))
        grad.setColorAt(0.65, QColor(32, 16, 68, 55))
        grad.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(grad)
        p.drawEllipse(QRectF(cx - rx, cy - ry, rx * 2, ry * 2))
        p.end()
        self._shadow_cache[key] = pm
        return pm

    def _get_glow_pixmap(self, outfit: str, mood: str, w: int, h: int, dpr: float) -> QPixmap:
        mood_bucket = "alert" if mood == "alert" else "normal"
        key = (outfit, mood_bucket, w, h, dpr)
        cached = self._glow_cache.get(key)
        if cached is not None:
            return cached
        gw = max(2, int(math.ceil(w * 0.74)))
        gh = max(2, int(math.ceil(h * 0.72)))
        pm = QPixmap(max(1, int(round(gw * dpr))), max(1, int(round(gh * dpr))))
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if mood_bucket == "alert":
            glow_color = QColor(245, 92, 138, 60)
        elif outfit == "arcana_white":
            glow_color = QColor(255, 228, 175, 72)
        else:
            glow_color = QColor(168, 92, 255, 62)
        grad = QRadialGradient(gw / 2.0, gh / 2.0, w * 0.37)
        grad.setColorAt(0.0, glow_color)
        grad.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(grad)
        p.drawEllipse(QRectF(0.0, 0.0, gw, gh))
        p.end()
        self._glow_cache[key] = pm
        return pm

    def _get_magic_circle_pixmap(
        self, outfit: str, mood: str, rx: float, ry: float, dpr: float, angle_deg: int
    ) -> QPixmap:
        """按 60° 六芒星对称周期懒缓存预渲染好的椭圆魔法阵贴图（消除每帧虚线/路径光栅化）。"""
        mood_bucket = "alert" if mood == "alert" else "normal"
        rx_i = max(8, int(round(rx)))
        ry_i = max(4, int(round(ry)))
        step_deg = int(angle_deg) % 60
        key = (outfit, mood_bucket, rx_i, ry_i, dpr, step_deg)
        cached = self._magic_circle_cache.get(key)
        if cached is not None:
            return cached

        pad = 4
        pw = rx_i * 2 + pad * 2
        ph = ry_i * 2 + pad * 2
        pm = QPixmap(max(1, int(round(pw * dpr))), max(1, int(round(ph * dpr))))
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.GlobalColor.transparent)

        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.translate(pw / 2.0, ph / 2.0)
        p.scale(1.0, ry_i / max(1.0, float(rx_i)))
        p.rotate(float(step_deg))

        if mood_bucket == "alert":
            ring_color = QColor(240, 96, 146, 175)
            fill_color = QColor(145, 42, 85, 30)
            gold_color = QColor(235, 195, 108, 170)
        elif outfit == "arcana_white":
            ring_color = QColor(252, 214, 232, 185)
            fill_color = QColor(255, 240, 215, 34)
            gold_color = QColor(246, 212, 126, 185)
        else:
            ring_color = QColor(182, 114, 255, 165)
            fill_color = QColor(115, 55, 200, 32)
            gold_color = QColor(235, 195, 108, 170)

        p.setBrush(fill_color)
        p.setPen(QPen(ring_color, 2.0))
        p.drawEllipse(QRectF(-rx_i, -rx_i, rx_i * 2, rx_i * 2))

        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(gold_color, 1.4, Qt.PenStyle.DashLine))
        r_inner = rx_i * 0.80
        p.drawEllipse(QRectF(-r_inner, -r_inner, r_inner * 2, r_inner * 2))

        p.setPen(QPen(gold_color, 1.3))
        for offset_deg in (0, 60):
            path = QPainterPath()
            for i in range(4):
                ang = math.radians(offset_deg + i * 120)
                pt_x = math.cos(ang) * r_inner * 0.92
                pt_y = math.sin(ang) * r_inner * 0.92
                if i == 0:
                    path.moveTo(pt_x, pt_y)
                else:
                    path.lineTo(pt_x, pt_y)
            p.drawPath(path)

        p.end()
        self._magic_circle_cache[key] = pm
        return pm

    def _get_particle_pixmap(self, kind: str, hue: QColor, size_bucket: int, dpr: float) -> QPixmap:
        key = (kind, hue.rgba(), size_bucket, dpr)
        cached = self._particle_cache.get(key)
        if cached is not None:
            return cached
        r = float(size_bucket)
        side = max(6, int(math.ceil(r * 2.4)) + 4)
        pm = QPixmap(max(1, int(round(side * dpr))), max(1, int(round(side * dpr))))
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(Qt.PenStyle.NoPen)
        col = QColor(hue)
        col.setAlpha(255)
        p.setBrush(col)
        cx = side / 2.0
        if kind == "star":
            self._draw_four_point_star(p, cx, cx, r)
        else:
            self._draw_tiny_butterfly(p, cx, cx, r)
        p.end()
        self._particle_cache[key] = pm
        return pm

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        painter = QPainter(self)
        # 所有元素均已按真实屏幕 DPR 离线抗锯齿预渲染为 QPixmap，主绘制路径零渐变/零路径光栅化
        w, h = self.width(), self.height()
        dpr = round(float(self.devicePixelRatioF() or 1.0), 2)
        outfit = self.cfg.pet_outfit
        cx, cy_circle = w / 2.0, h * 0.84

        # 1. 角色浮动与高度差（漫步跑动时为轻快小碎步弹跳）
        if self._roaming_running:
            bob = -abs(math.sin(self._phase * 2.2)) * 8.5
        else:
            bob = math.sin(self._phase) * 4.5
        if self.hovered:
            bob -= 4.5
        bob_i = int(round(bob))

        # 2. 脚下预渲染魔法阵 + 立体投影贴图
        if self.cfg.show_magic_circle:
            mc_pm = self._get_magic_circle_pixmap(
                outfit, self.mood, w * 0.35, w * 0.105, dpr, int(round(self._circle_angle))
            )
            mc_w = mc_pm.width() / dpr
            mc_h = mc_pm.height() / dpr
            painter.drawPixmap(QPoint(int(round(cx - mc_w / 2.0)), int(round(cy_circle - mc_h / 2.0))), mc_pm)

        shadow_bucket = max(0, min(4, int(round((bob + 9.0) / 3.5))))
        sh_pm = self._get_shadow_pixmap(w, h, dpr, shadow_bucket)
        sh_w = sh_pm.width() / dpr
        sh_h = sh_pm.height() / dpr
        painter.drawPixmap(QPoint(int(round(cx - sh_w / 2.0)), int(round(cy_circle - sh_h / 2.0))), sh_pm)

        # 3. 背面环绕粒子 (z < 0)
        for p in self._particles:
            if math.sin(p.angle) < 0:
                self._paint_particle(painter, cx, p, dpr)
        painter.setOpacity(1.0)

        # 4. 背后体积光晕贴图 + 露露卡 2D 高清透明立绘（均为 1:1 DPR 预缓存高速贴图）
        key, pm = self._active_key_and_pixmap()
        if pm is not None:
            glow_pm = self._get_glow_pixmap(outfit, self.mood, w, h, dpr)
            painter.drawPixmap(QPoint(int(round(w * 0.13)), int(round(h * 0.12)) + bob_i), glow_pm)

            max_h = int(h * 0.88)
            max_w = int(w * 0.90)
            target_size = pm.size().scaled(max_w, max_h, Qt.AspectRatioMode.KeepAspectRatio)
            tw, th = target_size.width(), target_size.height()

            px = int(round((w - tw) / 2.0))
            py = int(round((h - th) * 0.50)) + bob_i

            flip_h = self._facing_left and self._roaming_running
            cache_key = (key, tw, th, dpr, flip_h)
            scaled = self._scaled_cache.get(cache_key)
            if scaled is None:
                scaled = pm.scaled(
                    max(1, int(round(tw * dpr))),
                    max(1, int(round(th * dpr))),
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
                if flip_h:
                    scaled = scaled.transformed(QTransform().scale(-1.0, 1.0))
                scaled.setDevicePixelRatio(dpr)
                self._scaled_cache[cache_key] = scaled
            painter.drawPixmap(QPoint(px, py), scaled)
        else:
            painter.setBrush(QColor(34, 22, 60, 220))
            painter.setPen(QPen(QColor(225, 185, 95), 2))
            painter.drawEllipse(QRectF(w * 0.25, h * 0.2 + bob, w * 0.5, w * 0.5))
            painter.setPen(QColor(245, 232, 255))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "森亚露露卡\n(等待加载立绘)")

        # 5. 前面环绕粒子 (z >= 0)
        for p in self._particles:
            if math.sin(p.angle) >= 0:
                self._paint_particle(painter, cx, p, dpr)
        painter.setOpacity(1.0)

    def _paint_particle(self, painter: QPainter, cx: float, p: MagicParticle, dpr: float) -> None:
        depth = math.sin(p.angle)  # -1(后) ~ +1(前)
        px = cx + math.cos(p.angle) * p.radius_x
        py = p.y_offset + depth * 9.0
        scale = 0.72 + 0.38 * ((depth + 1.0) / 2.0)
        opacity = (
            math.sin(math.pi * (p.life / p.max_life))
            * (0.65 + 0.35 * ((depth + 1.0) / 2.0))
            * (p.hue.alpha() / 255.0)
        )
        if opacity <= 0.02:
            return
        size_bucket = max(3, min(10, int(round(p.size * scale / 2.0)) * 2))
        spr = self._get_particle_pixmap(p.kind, p.hue, size_bucket, dpr)
        half_w = (spr.width() / dpr) / 2.0
        half_h = (spr.height() / dpr) / 2.0
        painter.setOpacity(max(0.0, min(1.0, opacity)))
        painter.drawPixmap(QPoint(int(round(px - half_w)), int(round(py - half_h))), spr)
        painter.setOpacity(1.0)

    @staticmethod
    def _draw_four_point_star(painter: QPainter, x: float, y: float, r: float) -> None:
        path = QPainterPath()
        path.moveTo(x, y - r)
        path.lineTo(x + r * 0.28, y - r * 0.28)
        path.lineTo(x + r, y)
        path.lineTo(x + r * 0.28, y + r * 0.28)
        path.lineTo(x, y + r)
        path.lineTo(x - r * 0.28, y + r * 0.28)
        path.lineTo(x - r, y)
        path.lineTo(x - r * 0.28, y - r * 0.28)
        path.closeSubpath()
        painter.drawPath(path)

    @staticmethod
    def _draw_tiny_butterfly(painter: QPainter, x: float, y: float, r: float) -> None:
        painter.drawEllipse(QRectF(x - r, y - r * 0.55, r * 0.95, r * 0.75))
        painter.drawEllipse(QRectF(x + r * 0.05, y - r * 0.55, r * 0.95, r * 0.75))
        painter.drawEllipse(QRectF(x - r * 0.75, y + r * 0.05, r * 0.72, r * 0.55))
        painter.drawEllipse(QRectF(x + r * 0.03, y + r * 0.05, r * 0.72, r * 0.55))

    def enterEvent(self, event: Any) -> None:  # noqa: N802
        self.hovered = True
        self.setCursor(
            Qt.CursorShape.PointingHandCursor
            if self.cfg.lock_position
            else Qt.CursorShape.OpenHandCursor
        )
        self._update_timer_interval()
        super().enterEvent(event)

    def leaveEvent(self, event: Any) -> None:  # noqa: N802
        self.hovered = False
        self.unsetCursor()
        self._update_timer_interval()
        super().leaveEvent(event)

    def mousePressEvent(self, event: Any) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_origin_global = event.globalPosition().toPoint()
            self._dragging = False
            self.setCursor(
                Qt.CursorShape.PointingHandCursor
                if self.cfg.lock_position
                else Qt.CursorShape.ClosedHandCursor
            )
        elif event.button() == Qt.MouseButton.RightButton:
            self.context_requested.emit(event.globalPosition().toPoint())

    def mouseMoveEvent(self, event: Any) -> None:  # noqa: N802
        if (
            not self.cfg.lock_position
            and self._drag_origin_global is not None
            and (event.buttons() & Qt.MouseButton.LeftButton)
        ):
            cur = event.globalPosition().toPoint()
            delta = cur - self._drag_origin_global
            if not self._dragging and delta.manhattanLength() > 5:
                self._dragging = True
                self.drag_started.emit()
            if self._dragging:
                self.drag_moved.emit(delta)
                self._drag_origin_global = cur

    def mouseReleaseEvent(self, event: Any) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.setCursor(
                Qt.CursorShape.PointingHandCursor
                if self.cfg.lock_position
                else Qt.CursorShape.OpenHandCursor
            )
            was_dragging = self._dragging
            self._drag_origin_global = None
            self._dragging = False
            self._update_timer_interval()
            if was_dragging:
                self.drag_ended.emit()
            else:
                self.clicked.emit()

    def mouseDoubleClickEvent(self, event: Any) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.double_clicked.emit()


# ---------------------------------------------------------------------------
# 常态化模型额度看板（带模型选择框）
# ---------------------------------------------------------------------------


def _style_dark_combo_popup(combo: QComboBox) -> None:
    """强制为 QComboBox 下拉列表设置高对比深紫底 + 亮白字，兼容 Windows 11 原生主题。"""
    view = QListView(combo)
    pal = view.palette()
    pal.setColor(QPalette.ColorRole.Base, QColor("#1a1230"))
    pal.setColor(QPalette.ColorRole.Window, QColor("#1a1230"))
    pal.setColor(QPalette.ColorRole.Text, QColor("#faf5ff"))
    pal.setColor(QPalette.ColorRole.WindowText, QColor("#faf5ff"))
    pal.setColor(QPalette.ColorRole.Highlight, QColor("#6d28d9"))
    pal.setColor(QPalette.ColorRole.HighlightedText, QColor("#fff7d6"))
    view.setPalette(pal)
    view.setStyleSheet(
        """
        QListView {
            background-color: #1a1230;
            color: #faf5ff;
            border: 1px solid #c99d4a;
            outline: 0;
            padding: 2px;
        }
        QListView::item {
            color: #faf5ff;
            background-color: #1a1230;
            padding: 5px 10px;
            border-radius: 4px;
        }
        QListView::item:hover {
            background-color: rgba(139, 92, 246, 0.38);
            color: #ffffff;
        }
        QListView::item:selected {
            background-color: #6d28d9;
            color: #fff7d6;
        }
        """
    )
    combo.setView(view)


def _pct_color(pct: float) -> str:
    if pct <= 0:
        return "#fb7185"
    if pct <= 20:
        return "#f43f5e"
    if pct <= 50:
        return "#fbbf24"
    return "#c084fc"


def _progressbar_qss(pct: float) -> str:
    if pct <= 20:
        chunk = "qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #e11d48, stop:1 #fb7185)"
    elif pct <= 50:
        chunk = "qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #d97706, stop:1 #fcd34d)"
    else:
        chunk = "qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #7c3aed, stop:0.6 #a855f7, stop:1 #f5d076)"
    return (
        "QProgressBar { background-color: rgba(255, 255, 255, 0.08); border-radius: 3px; border: none; }"
        f"QProgressBar::chunk {{ background: {chunk}; border-radius: 3px; }}"
    )


class QuotaGroupCard(QFrame):
    """单个模型配额组卡片（显示组标题 + 周限额/5小时限额与紫金能量条）。"""

    clicked = pyqtSignal(str)

    def __init__(self, model: ModelQuota, selected: bool, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.model_id = model.model_id
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setObjectName("ModelRowSelected" if selected else "ModelRow")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(9, 5, 9, 6)
        layout.setSpacing(3)

        title_lbl = QLabel(model.display_name)
        title_lbl.setStyleSheet("color: #faf5ff; font-size: 11px; font-weight: 700;")
        layout.addWidget(title_lbl)

        buckets = model.buckets or [
            QuotaBucket(
                bucket_id=model.model_id,
                window="other",
                label="当前限额",
                remaining_pct=model.remaining_pct,
                reset_time_iso=model.reset_time_iso,
                reset_countdown=model.reset_countdown,
                is_exhausted=model.is_exhausted,
            )
        ]

        for idx, b in enumerate(buckets):
            row = QHBoxLayout()
            row.setContentsMargins(0, 2 if idx > 0 else 0, 0, 0)
            row.setSpacing(6)

            lbl = QLabel(b.label)
            lbl.setStyleSheet("color: #d6cae9; font-size: 10px;")

            row.addWidget(lbl)
            row.addStretch(1)

            show_reset = (
                b.reset_countdown
                and b.reset_countdown != "未知"
                and (b.window == "weekly" or b.remaining_pct < 100.0)
            )
            if show_reset:
                reset_lbl = QLabel(f"⏳ {b.reset_countdown}")
                reset_lbl.setStyleSheet("color: #9e8ec2; font-size: 10px;")
                row.addWidget(reset_lbl)

            pct_txt = QLabel(f"{b.remaining_pct:.0f}%")
            pct_txt.setStyleSheet(
                f"color: {_pct_color(b.remaining_pct)}; font-size: 11px; font-weight: 800;"
            )
            row.addWidget(pct_txt)
            layout.addLayout(row)

            bar = QProgressBar()
            bar.setRange(0, 100)
            bar.setValue(int(round(b.remaining_pct)))
            bar.setTextVisible(False)
            bar.setFixedHeight(6)
            bar.setStyleSheet(_progressbar_qss(b.remaining_pct))
            layout.addWidget(bar)

    def mousePressEvent(self, event: Any) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.model_id)
        super().mousePressEvent(event)


class QuotaDockWidget(QFrame):
    """常驻桌宠下方的模型额度选择器与极简分组看板。"""

    model_changed = pyqtSignal(str)
    outfit_changed = pyqtSignal(str)
    refresh_requested = pyqtSignal()
    settings_requested = pyqtSignal()
    toggle_expand_requested = pyqtSignal(bool)
    hide_dock_requested = pyqtSignal()

    def __init__(self, cfg: PetConfig, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.cfg = cfg
        self.snapshot: QuotaSnapshot | None = None
        self._suppress_combo_signal = False
        self._last_pill_sig: tuple[Any, ...] | None = None
        self._last_combo_sig: tuple[Any, ...] | None = None
        self._last_cards_sig: tuple[Any, ...] | None = None
        self.setObjectName("QuotaDock")
        self.setFixedWidth(276)

        self.setStyleSheet(
            """
            QFrame#QuotaDock {
                background-color: rgba(20, 14, 38, 232);
                border: 1.5px solid rgba(212, 170, 92, 0.78);
                border-radius: 14px;
            }
            QFrame#ModelRow {
                background-color: rgba(255, 255, 255, 0.04);
                border: 1px solid rgba(168, 85, 247, 0.22);
                border-radius: 9px;
            }
            QFrame#ModelRow:hover {
                background-color: rgba(168, 85, 247, 0.14);
            }
            QFrame#ModelRowSelected {
                background-color: rgba(147, 51, 234, 0.20);
                border: 1px solid rgba(235, 195, 110, 0.78);
                border-radius: 9px;
            }
            QComboBox {
                background-color: rgba(34, 24, 64, 240);
                color: #faf5ff;
                border: 1px solid rgba(196, 152, 74, 0.7);
                border-radius: 8px;
                padding: 4px 8px;
                font-size: 11px;
                font-weight: 600;
            }
            QComboBox:hover {
                border-color: #f3c96b;
            }
            QComboBox::drop-down {
                border: none;
                width: 24px;
                subcontrol-origin: padding;
                subcontrol-position: top right;
            }
            QComboBox::down-arrow {
                image: none;
                width: 0px;
                height: 0px;
            }
            QComboBox QAbstractItemView {
                background-color: #1a1230;
                color: #f5ebff;
                selection-background-color: #6d28d9;
                selection-color: #fff7d6;
                border: 1px solid #c99d4a;
                outline: 0;
            }
            QPushButton#DockBtn {
                background-color: rgba(255, 255, 255, 0.06);
                color: #f3e8ff;
                border: 1px solid rgba(192, 132, 252, 0.35);
                border-radius: 6px;
                font-size: 11px;
                padding: 0px;
            }
            QPushButton#DockBtn:hover {
                background-color: rgba(168, 85, 247, 0.28);
                border-color: #e9c46a;
            }
            """
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(6)

        # Header（无多余标题字样）
        header = QHBoxLayout()
        header.setSpacing(5)
        self.tier_pill = QLabel("DEMO")
        self.tier_pill.setStyleSheet(
            "background-color: rgba(168, 85, 247, 0.28); color: #e9d5ff;"
            "border: 1px solid rgba(216, 180, 254, 0.45); border-radius: 5px;"
            "padding: 1px 6px; font-size: 9px; font-weight: 700;"
        )

        self.btn_outfit = QPushButton("👗")
        self.btn_outfit.setObjectName("DockBtn")
        self.btn_outfit.setFixedSize(24, 22)
        self.btn_outfit.clicked.connect(self._show_outfit_menu)

        self.btn_refresh = QPushButton("↻")
        self.btn_refresh.setObjectName("DockBtn")
        self.btn_refresh.setToolTip("立即刷新模型额度")
        self.btn_refresh.setFixedSize(24, 22)
        self.btn_refresh.clicked.connect(self.refresh_requested.emit)

        self.btn_expand = QPushButton("▴")
        self.btn_expand.setObjectName("DockBtn")
        self.btn_expand.setToolTip("切换：全部模型组 / 仅看当前选中组")
        self.btn_expand.setFixedSize(24, 22)
        self.btn_expand.clicked.connect(self._on_toggle_expand)

        self.btn_hide = QPushButton("—")
        self.btn_hide.setObjectName("DockBtn")
        self.btn_hide.setToolTip("收起额度面板（右键露露卡可随时展开）")
        self.btn_hide.setFixedSize(24, 22)
        self.btn_hide.clicked.connect(self.hide_dock_requested.emit)

        self.btn_settings = QPushButton("⚙")
        self.btn_settings.setObjectName("DockBtn")
        self.btn_settings.setToolTip("桌宠设置")
        self.btn_settings.setFixedSize(24, 22)
        self.btn_settings.clicked.connect(self.settings_requested.emit)

        header.addWidget(self.tier_pill)
        header.addStretch(1)
        header.addWidget(self.btn_outfit)
        header.addWidget(self.btn_refresh)
        header.addWidget(self.btn_expand)
        header.addWidget(self.btn_hide)
        header.addWidget(self.btn_settings)
        root.addLayout(header)
        self.sync_outfit_tooltip()

        # 精简模型组选择框（仅保留大类组）
        self.model_combo = QComboBox()
        _style_dark_combo_popup(self.model_combo)
        self.model_combo.setToolTip("选择重点关注的模型配额组")
        self.model_combo.currentIndexChanged.connect(self._on_combo_changed)
        combo_arrow = QLabel("▾", self.model_combo)
        combo_arrow.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        combo_arrow.setStyleSheet("color: #f5d076; font-size: 12px; font-weight: 700; background: transparent;")
        combo_row_overlay = QHBoxLayout(self.model_combo)
        combo_row_overlay.setContentsMargins(0, 0, 8, 0)
        combo_row_overlay.addStretch(1)
        combo_row_overlay.addWidget(combo_arrow)
        root.addWidget(self.model_combo)

        # 模型组使用量卡片区（直接对齐截图样式，无多余进度条重复）
        self.groups_container = QWidget()
        self.groups_container.setStyleSheet("background: transparent;")
        self.all_layout = QVBoxLayout(self.groups_container)
        self.all_layout.setContentsMargins(0, 0, 0, 0)
        self.all_layout.setSpacing(5)
        root.addWidget(self.groups_container)

        # 底部精简单行同步提示（不显示邮箱，不撑爆高度）
        self.status_lbl = QLabel("正在连接...")
        self.status_lbl.setWordWrap(False)
        self.status_lbl.setStyleSheet("color: #a993cb; font-size: 10px;")
        self.status_lbl.setCursor(Qt.CursorShape.PointingHandCursor)
        root.addWidget(self.status_lbl)

        self._update_expand_icon()

    def _update_expand_icon(self) -> None:
        self.btn_expand.setText("▾" if self.cfg.compact_single_group else "▴")

    def sync_outfit_tooltip(self) -> None:
        cur = normalize_pet_outfit(self.cfg.pet_outfit)
        label = dict(PET_OUTFITS).get(cur, cur)
        self.btn_outfit.setToolTip(f"切换 2D 角色形态（当前：{label}）")

    def _build_outfit_menu(self) -> QMenu:
        menu = QMenu(self)
        menu.setStyleSheet(
            """
            QMenu {
                background-color: #191030;
                color: #f5ebff;
                border: 1px solid #c99d4a;
                padding: 4px;
            }
            QMenu::item { padding: 6px 16px; border-radius: 4px; }
            QMenu::item:selected { background-color: #6d28d9; color: #fffbeb; }
            """
        )
        cur = normalize_pet_outfit(self.cfg.pet_outfit)
        for outfit_key, outfit_label in PET_OUTFITS:
            mark = "✓ " if outfit_key == cur else "   "
            act = QAction(f"{mark}{outfit_label}", menu)
            act.triggered.connect(lambda _chk=False, ok=outfit_key: self.outfit_changed.emit(ok))
            menu.addAction(act)
        return menu

    def _show_outfit_menu(self) -> None:
        menu = self._build_outfit_menu()
        menu.exec(self.btn_outfit.mapToGlobal(QPoint(0, self.btn_outfit.height() + 2)))

    def _on_toggle_expand(self) -> None:
        self.cfg.compact_single_group = not self.cfg.compact_single_group
        save_config(self.cfg)
        self._update_expand_icon()
        self._rebuild_all_models_list()
        self.toggle_expand_requested.emit(not self.cfg.compact_single_group)

    def _on_combo_changed(self, index: int) -> None:
        if self._suppress_combo_signal or index < 0:
            return
        model_id = self.model_combo.itemData(index)
        if isinstance(model_id, str) and model_id:
            self.cfg.selected_model_id = model_id
            save_config(self.cfg)
            self._rebuild_all_models_list()
            self.model_changed.emit(model_id)

    def select_model(self, model_id: str) -> None:
        idx = self.model_combo.findData(model_id)
        if idx >= 0:
            self.model_combo.setCurrentIndex(idx)

    def set_loading(self) -> None:
        self.btn_refresh.setEnabled(False)
        self.status_lbl.setText("⏳ 正在同步使用量...")

    def _compute_cards_sig(self, snapshot: QuotaSnapshot) -> tuple[Any, ...]:
        if self.cfg.compact_single_group:
            cur = self.current_model()
            items = [cur] if cur is not None else (snapshot.models[:1] if snapshot.models else [])
        else:
            items = snapshot.models
        return (
            bool(self.cfg.compact_single_group),
            self.cfg.selected_model_id,
            tuple(
                (
                    m.model_id,
                    m.display_name,
                    round(m.remaining_pct, 1),
                    m.reset_countdown,
                    tuple(
                        (b.bucket_id, b.label, round(b.remaining_pct, 1), b.reset_countdown)
                        for b in m.buckets
                    ),
                )
                for m in items
            ),
        )

    def update_snapshot(self, snapshot: QuotaSnapshot) -> bool:
        """增量更新看板内容；当模型组与卡片无变化时仅刷新底部时间，返回是否有实质变更。"""
        self.btn_refresh.setEnabled(True)
        self.snapshot = snapshot

        pill_sig = (bool(snapshot.is_offline), bool(snapshot.is_demo), snapshot.plan_tier)
        pill_changed = pill_sig != self._last_pill_sig
        if pill_changed:
            self._last_pill_sig = pill_sig
            if snapshot.is_offline:
                self.tier_pill.setText("离线")
                self.tier_pill.setToolTip(
                    f"{snapshot.plan_tier} · 离线缓存" if snapshot.plan_tier and not snapshot.is_demo else "当前未联网"
                )
                self.tier_pill.setStyleSheet(
                    "background-color: rgba(148, 163, 184, 0.22); color: #cbd5e1;"
                    "border: 1px solid rgba(148, 163, 184, 0.45); border-radius: 5px;"
                    "padding: 1px 6px; font-size: 9px; font-weight: 700;"
                )
            elif snapshot.is_demo:
                self.tier_pill.setText(snapshot.plan_tier or "DEMO")
                self.tier_pill.setToolTip("演示数据")
                self.tier_pill.setStyleSheet(
                    "background-color: rgba(245, 158, 11, 0.22); color: #fde68a;"
                    "border: 1px solid rgba(251, 191, 36, 0.55); border-radius: 5px;"
                    "padding: 1px 5px; font-size: 9px; font-weight: 700;"
                )
            else:
                self.tier_pill.setText(snapshot.plan_tier or "ACTIVE")
                self.tier_pill.setToolTip("实时同步")
                self.tier_pill.setStyleSheet(
                    "background-color: rgba(16, 185, 129, 0.22); color: #a7f3d0;"
                    "border: 1px solid rgba(52, 211, 153, 0.55); border-radius: 5px;"
                    "padding: 1px 5px; font-size: 9px; font-weight: 700;"
                )

        combo_sig = tuple((m.model_id, m.display_name, round(m.remaining_pct, 1)) for m in snapshot.models)
        combo_changed = combo_sig != self._last_combo_sig
        if combo_changed:
            self._last_combo_sig = combo_sig
            self._suppress_combo_signal = True
            self.model_combo.clear()
            for m in snapshot.models:
                self.model_combo.addItem(f"{m.display_name}  ({m.remaining_pct:.0f}%)", m.model_id)

            target_idx = 0
            if self.cfg.selected_model_id:
                found = self.model_combo.findData(self.cfg.selected_model_id)
                if found >= 0:
                    target_idx = found
            if self.model_combo.count() > 0:
                self.model_combo.setCurrentIndex(target_idx)
                chosen = self.model_combo.itemData(target_idx)
                if isinstance(chosen, str):
                    self.cfg.selected_model_id = chosen
            self._suppress_combo_signal = False

        cards_sig = self._compute_cards_sig(snapshot)
        cards_changed = cards_sig != self._last_cards_sig
        if cards_changed:
            self._last_cards_sig = cards_sig
            self._rebuild_all_models_list()

        ts = time.strftime("%H:%M", time.localtime(snapshot.fetched_at))
        if snapshot.is_offline and snapshot.is_cached:
            reason = snapshot.error_message or "未联网"
            if reason == "登录已过期":
                self.status_lbl.setText("⚠ 登录已过期 · 点击重新登录")
            else:
                self.status_lbl.setText(f"☁ {reason} · 上次同步 {ts}")
            self.status_lbl.setToolTip(f"{reason}，联网后自动恢复同步（点击打开设置）")
        elif snapshot.is_offline:
            short = snapshot.error_message or "未联网 · 联网后自动同步"
            self.status_lbl.setText(f"☁ {short}")
            self.status_lbl.setToolTip("当前未联网，联网后将自动同步真实额度")
        elif snapshot.error_message:
            short = snapshot.error_message.splitlines()[0][:28]
            self.status_lbl.setText(short)
            self.status_lbl.setToolTip("点击打开设置")
        elif snapshot.is_demo:
            self.status_lbl.setText(f"演示数据 · {ts}")
            self.status_lbl.setToolTip("点击连接真实账号")
        else:
            self.status_lbl.setText(f"✓ 已同步 · {ts}")
            self.status_lbl.setToolTip("实时同步正常（点击打开设置）")

        return pill_changed or combo_changed or cards_changed

    def refresh_countdowns(self) -> bool:
        """在不联网的情况下原地更新已显示额度的重置倒计时；若刚跨过重置零点返回 True。"""
        if not self.snapshot or not self.snapshot.models:
            return False
        changed, just_reset = refresh_snapshot_countdowns(self.snapshot)
        if changed:
            self._last_cards_sig = self._compute_cards_sig(self.snapshot)
            self._rebuild_all_models_list()
        return just_reset

    def current_model(self) -> ModelQuota | None:
        if not self.snapshot or not self.snapshot.models:
            return None
        for m in self.snapshot.models:
            if m.model_id == self.cfg.selected_model_id:
                return m
        return self.snapshot.models[0]

    def _rebuild_all_models_list(self) -> None:
        while self.all_layout.count():
            item = self.all_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()

        if not self.snapshot or not self.snapshot.models:
            self._last_cards_sig = None
            return

        self._last_cards_sig = self._compute_cards_sig(self.snapshot)
        if self.cfg.compact_single_group:
            cur = self.current_model()
            items = [cur] if cur is not None else [self.snapshot.models[0]]
        else:
            items = self.snapshot.models

        for m in items:
            card = QuotaGroupCard(m, selected=(m.model_id == self.cfg.selected_model_id))
            card.clicked.connect(self.select_model)
            self.all_layout.addWidget(card)
        self.groups_container.adjustSize()
        self.adjustSize()

    def mousePressEvent(self, event: Any) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self.status_lbl.underMouse():
            self.settings_requested.emit()
        super().mousePressEvent(event)


# ---------------------------------------------------------------------------
# 登录与设置弹窗
# ---------------------------------------------------------------------------


class SettingsDialog(QDialog):
    """精简单页桌宠设置：只保留最常用的外观、帧率、语音与独立启动项。"""

    config_applied = pyqtSignal()
    auth_completed = pyqtSignal()

    def __init__(self, cfg: PetConfig, parent: QWidget | None = None) -> None:
        super().__init__(None)
        self.cfg = cfg
        self._auth_thread: threading.Thread | None = None
        self._auth_worker: AuthWorker | None = None
        self._initial_autostart = is_windows_autostart_enabled()

        self.setWindowTitle(f"{CHARACTER_NAME} · 桌宠设置")
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowTitleHint
            | Qt.WindowType.WindowCloseButtonHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setFixedWidth(400)
        self.setStyleSheet(
            """
            QDialog {
                background-color: #160f29;
                color: #f4ecff;
                font-size: 12px;
            }
            QLabel { color: #e9ddff; }
            QLabel#SectionTitle {
                color: #f5d076;
                font-size: 11px;
                font-weight: 700;
                padding-top: 2px;
            }
            QFrame#SectionCard {
                background-color: rgba(255, 255, 255, 0.04);
                border: 1px solid rgba(168, 85, 247, 0.28);
                border-radius: 9px;
            }
            QComboBox {
                background-color: #241942;
                color: #faf5ff;
                border: 1px solid #8a64d6;
                border-radius: 6px;
                padding: 4px 8px;
            }
            QComboBox:hover { border-color: #f3c96b; }
            QComboBox QAbstractItemView {
                background-color: #1a1230;
                color: #faf5ff;
                selection-background-color: #6d28d9;
                selection-color: #fff7d6;
                border: 1px solid #c99d4a;
                outline: 0;
            }
            QComboBox QAbstractItemView::item {
                color: #faf5ff;
                padding: 5px 10px;
            }
            QComboBox QAbstractItemView::item:selected {
                background-color: #6d28d9;
                color: #fff7d6;
            }
            QPushButton {
                background-color: #5b21b6;
                color: #fff7ed;
                border: 1px solid #d4a64a;
                border-radius: 7px;
                padding: 5px 10px;
                font-weight: 600;
            }
            QPushButton:hover { background-color: #7c3aed; }
            QPushButton:disabled { background-color: #362954; color: #9c8bb8; }
            QPushButton#SubtleBtn {
                background-color: rgba(255, 255, 255, 0.06);
                color: #e9ddff;
                border: 1px solid rgba(192, 132, 252, 0.35);
                font-weight: 500;
            }
            QPushButton#SubtleBtn:hover {
                background-color: rgba(168, 85, 247, 0.25);
                border-color: #e9c46a;
            }
            QCheckBox { color: #f3e8ff; spacing: 6px; }
            """
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(10)

        # ---- 1. 账号状态 ----
        auth_card = QFrame()
        auth_card.setObjectName("SectionCard")
        auth_lay = QVBoxLayout(auth_card)
        auth_lay.setContentsMargins(10, 8, 10, 8)
        auth_lay.setSpacing(6)

        self.auth_status_lbl = QLabel()
        auth_lay.addWidget(self.auth_status_lbl)

        auth_btns = QHBoxLayout()
        auth_btns.setSpacing(6)
        self.btn_local = QPushButton("📥 从本机导入")
        self.btn_local.setObjectName("SubtleBtn")
        self.btn_local.clicked.connect(lambda: self._start_auth("local"))
        self.btn_oauth = QPushButton("🔑 浏览器登录")
        self.btn_oauth.setObjectName("SubtleBtn")
        self.btn_oauth.clicked.connect(lambda: self._start_auth("oauth"))
        auth_btns.addWidget(self.btn_local)
        auth_btns.addWidget(self.btn_oauth)
        auth_lay.addLayout(auth_btns)
        layout.addWidget(auth_card)
        self._refresh_auth_label()

        # ---- 2. 外观与窗口 ----
        appear_card = QFrame()
        appear_card.setObjectName("SectionCard")
        appear_lay = QVBoxLayout(appear_card)
        appear_lay.setContentsMargins(10, 8, 10, 8)
        appear_lay.setSpacing(8)

        lbl_appear = QLabel("外观与窗口")
        lbl_appear.setObjectName("SectionTitle")
        appear_lay.addWidget(lbl_appear)

        form = QFormLayout()
        form.setSpacing(7)

        self.outfit_combo = QComboBox()
        _style_dark_combo_popup(self.outfit_combo)
        for outfit_key, outfit_label in PET_OUTFITS:
            self.outfit_combo.addItem(outfit_label, outfit_key)
        cur_outfit = normalize_pet_outfit(self.cfg.pet_outfit)
        outfit_idx = self.outfit_combo.findData(cur_outfit)
        if outfit_idx >= 0:
            self.outfit_combo.setCurrentIndex(outfit_idx)
        form.addRow("角色形态:", self.outfit_combo)

        scale_row = QHBoxLayout()
        self.scale_slider = QSlider(Qt.Orientation.Horizontal)
        self.scale_slider.setRange(70, 140)
        self.scale_slider.setSingleStep(5)
        init_scale = max(70, min(140, int(round(self.cfg.pet_scale * 100))))
        self.scale_slider.setValue(init_scale)
        self.scale_val_lbl = QLabel(f"{init_scale}%")
        self.scale_val_lbl.setFixedWidth(38)
        self.scale_slider.valueChanged.connect(lambda v: self.scale_val_lbl.setText(f"{v}%"))
        scale_row.addWidget(self.scale_slider)
        scale_row.addWidget(self.scale_val_lbl)
        form.addRow("桌宠大小:", scale_row)

        self.fps_combo = QComboBox()
        _style_dark_combo_popup(self.fps_combo)
        for fps_val in VALID_ANIMATION_FPS:
            self.fps_combo.addItem(f"{fps_val} FPS", fps_val)
        cur_fps = normalize_animation_fps(self.cfg.animation_fps)
        fps_idx = self.fps_combo.findData(cur_fps)
        if fps_idx >= 0:
            self.fps_combo.setCurrentIndex(fps_idx)
        form.addRow("动画帧率:", self.fps_combo)

        appear_lay.addLayout(form)

        chk_grid = QGridLayout()
        chk_grid.setHorizontalSpacing(10)
        chk_grid.setVerticalSpacing(6)
        self.chk_ontop = QCheckBox("窗口始终置顶")
        self.chk_ontop.setChecked(self.cfg.always_on_top)
        self.chk_autostart = QCheckBox("开机自动启动")
        self.chk_autostart.setChecked(self._initial_autostart)
        self.chk_effects = QCheckBox("魔法阵与星芒特效")
        self.chk_effects.setChecked(self.cfg.show_magic_circle or self.cfg.show_particles)
        self.chk_lock_pos = QCheckBox("锁定位置（防误拖）")
        self.chk_lock_pos.setChecked(self.cfg.lock_position)
        self.chk_roam = QCheckBox("闲置 3 分钟后桌面自由漫步")
        self.chk_roam.setChecked(self.cfg.roam_enabled)
        self.chk_roam.setToolTip("3 分钟未操作时露露卡会在桌面上到处跑；全屏看视频、打游戏或锁定位置时自动暂停")

        chk_grid.addWidget(self.chk_ontop, 0, 0)
        chk_grid.addWidget(self.chk_autostart, 0, 1)
        chk_grid.addWidget(self.chk_effects, 1, 0)
        chk_grid.addWidget(self.chk_lock_pos, 1, 1)
        chk_grid.addWidget(self.chk_roam, 2, 0, 1, 2)
        appear_lay.addLayout(chk_grid)
        layout.addWidget(appear_card)

        # ---- 3. 语音与快捷方式 ----
        voice_card = QFrame()
        voice_card.setObjectName("SectionCard")
        voice_lay = QVBoxLayout(voice_card)
        voice_lay.setContentsMargins(10, 8, 10, 8)
        voice_lay.setSpacing(7)

        lbl_voice = QLabel("语音与独立启动")
        lbl_voice.setObjectName("SectionTitle")
        voice_lay.addWidget(lbl_voice)

        self.chk_voice_enabled = QCheckBox("点击露露卡时播放动画原声")
        self.chk_voice_enabled.setChecked(self.cfg.voice_enabled)
        voice_lay.addWidget(self.chk_voice_enabled)

        vol_row = QHBoxLayout()
        vol_lbl = QLabel("音量:")
        self.voice_volume_slider = QSlider(Qt.Orientation.Horizontal)
        self.voice_volume_slider.setRange(0, 100)
        self.voice_volume_slider.setValue(self.cfg.voice_volume)
        self.voice_volume_val = QLabel(f"{self.cfg.voice_volume}%")
        self.voice_volume_val.setFixedWidth(36)
        self.voice_volume_slider.valueChanged.connect(
            lambda val: self.voice_volume_val.setText(f"{val}%")
        )
        vol_row.addWidget(vol_lbl)
        vol_row.addWidget(self.voice_volume_slider)
        vol_row.addWidget(self.voice_volume_val)
        voice_lay.addLayout(vol_row)

        self.btn_shortcut = QPushButton("📌 创建桌面与开始菜单快捷方式")
        self.btn_shortcut.setObjectName("SubtleBtn")
        self.btn_shortcut.setToolTip("在桌面与开始菜单创建带露露卡图标的独立启动方式")
        self.btn_shortcut.clicked.connect(self._create_shortcuts)
        voice_lay.addWidget(self.btn_shortcut)
        layout.addWidget(voice_card)

        ensure_voice_dirs()

        # ---- 底部确认按钮 ----
        bottom = QHBoxLayout()
        bottom.addStretch(1)
        btn_cancel = QPushButton("取消")
        btn_cancel.setObjectName("SubtleBtn")
        btn_cancel.clicked.connect(self.reject)
        btn_save = QPushButton("保存并应用")
        btn_save.clicked.connect(self._apply_and_close)
        bottom.addWidget(btn_cancel)
        bottom.addWidget(btn_save)
        layout.addLayout(bottom)

    def _refresh_auth_label(self) -> None:
        tok = load_saved_token()
        if tok:
            self.auth_status_lbl.setText("✅ 已连接 Antigravity 账号")
            self.btn_local.setText("↻ 重新导入本机凭据")
            self.btn_oauth.setText("🔑 切换 Google 账号")
        else:
            self.auth_status_lbl.setText("⚠ 尚未连接账号（导入本机或浏览器登录即可同步）")
            self.btn_local.setText("📥 从本机导入")
            self.btn_oauth.setText("🔑 浏览器登录")

    def _start_auth(self, mode: str) -> None:
        if self._auth_thread and self._auth_thread.is_alive():
            return
        self.btn_oauth.setEnabled(False)
        self.btn_local.setEnabled(False)
        self.auth_status_lbl.setText(
            "⏳ 请在弹出的浏览器中完成授权..." if mode == "oauth" else "⏳ 正在检测本机凭据..."
        )

        self._auth_worker = AuthWorker(mode, self.cfg)
        self._auth_worker.success.connect(self._on_auth_ok)
        self._auth_worker.failed.connect(self._on_auth_err)
        self._auth_thread = threading.Thread(target=self._auth_worker.run, daemon=True)
        self._auth_thread.start()

    def _on_auth_ok(self, msg: str) -> None:
        self.btn_oauth.setEnabled(True)
        self.btn_local.setEnabled(True)
        if self.cfg.quota_source == "demo":
            self.cfg.quota_source = "auto"
        self._refresh_auth_label()
        QMessageBox.information(self, "登录成功", msg)
        self.auth_completed.emit()

    def _on_auth_err(self, err: str) -> None:
        self.btn_oauth.setEnabled(True)
        self.btn_local.setEnabled(True)
        self._refresh_auth_label()
        QMessageBox.warning(self, "登录未完成", err)

    def _create_shortcuts(self) -> None:
        try:
            paths = create_windows_shortcuts(desktop=True, start_menu=True)
            if paths:
                QMessageBox.information(
                    self,
                    "快捷方式已创建",
                    "已在桌面和开始菜单创建「森亚露露卡桌宠」快捷方式，无需打开 Antigravity 即可双击启动。",
                )
            else:
                QMessageBox.information(self, "提示", "当前系统不支持创建 Windows 快捷方式。")
        except Exception as exc:
            QMessageBox.warning(self, "创建失败", str(exc))

    def _apply_and_close(self) -> None:
        self.cfg.pet_outfit = normalize_pet_outfit(self.outfit_combo.currentData())
        self.cfg.pet_scale = round(self.scale_slider.value() / 100.0, 2)
        self.cfg.animation_fps = normalize_animation_fps(self.fps_combo.currentData())
        self.cfg.refresh_interval_sec = 60
        self.cfg.always_on_top = self.chk_ontop.isChecked()
        effects_on = self.chk_effects.isChecked()
        self.cfg.show_magic_circle = effects_on
        self.cfg.show_particles = effects_on
        self.cfg.lock_position = self.chk_lock_pos.isChecked()
        self.cfg.roam_enabled = self.chk_roam.isChecked()
        self.cfg.voice_enabled = self.chk_voice_enabled.isChecked()
        self.cfg.voice_idle_enabled = False
        self.cfg.voice_volume = int(self.voice_volume_slider.value())

        want_autostart = self.chk_autostart.isChecked()
        if want_autostart != self._initial_autostart:
            try:
                set_windows_autostart(want_autostart)
                self._initial_autostart = want_autostart
            except Exception as exc:
                _log(f"set_windows_autostart failed: {exc!r}")

        save_config(self.cfg)
        self.config_applied.emit()
        self.accept()


# ---------------------------------------------------------------------------
# 主桌宠窗口
# ---------------------------------------------------------------------------


class RurukaPetWindow(QWidget):
    """森亚露露卡桌宠主窗口：气泡 + 立绘 + 常驻模型额度看板 + 托盘。"""

    def __init__(self, cfg: PetConfig) -> None:
        super().__init__()
        self.cfg = cfg
        self.sprite_paths = ensure_sprites(self.cfg.pet_outfit)
        self._quota_thread: threading.Thread | None = None
        self._quota_worker: QuotaWorker | None = None
        self._settings_dlg: SettingsDialog | None = None
        self._low_quota_warned_model: str = ""
        self._consecutive_failures: int = 0
        self._unchanged_polls: int = 0
        self._last_quota_sig: tuple[Any, ...] | None = None
        self._last_sync_monotonic: float = 0.0
        self._hidden_to_tray: bool = False
        self._roam_active: bool = False
        self._roam_target: QPoint | None = None
        self._roam_pos_x: float = 0.0
        self._roam_pos_y: float = 0.0
        self._roam_pause_until: float = 0.0
        self._roam_last_step: float = 0.0
        self._roam_speed_px: float = 132.0
        self.voice = RurukaVoicePlayer(self.cfg, self)

        self._apply_window_flags()
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 10)
        root.setSpacing(6)
        root.setSizeConstraint(QVBoxLayout.SizeConstraint.SetFixedSize)

        # 1. 头部台词气泡（紧凑贴合文字大小）
        self.bubble = QLabel()
        self.bubble.setWordWrap(True)
        self.bubble.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.bubble.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.bubble.setStyleSheet(
            """
            QLabel {
                background-color: rgba(24, 15, 44, 240);
                color: #f6efff;
                border: 1.5px solid #d4a64a;
                border-radius: 10px;
                padding: 5px 10px;
                font-size: 11px;
                font-weight: 500;
            }
            """
        )
        self.bubble.hide()
        root.addWidget(self.bubble, 0, Qt.AlignmentFlag.AlignHCenter)

        # 2. 露露卡立绘交互画布
        self.canvas = RurukaCanvas(self.sprite_paths, self.cfg, self)
        self.canvas.clicked.connect(self._on_pet_clicked)
        self.canvas.double_clicked.connect(self._on_feed_icecream)
        self.canvas.drag_started.connect(self._on_drag_started)
        self.canvas.drag_moved.connect(self._on_drag_moved)
        self.canvas.drag_ended.connect(self._on_drag_ended)
        self.canvas.context_requested.connect(self._show_context_menu)
        root.addWidget(self.canvas, 0, Qt.AlignmentFlag.AlignHCenter)

        # 3. 常态化模型额度看板（含模型选择框、快捷换装与极简收起）
        self.dock = QuotaDockWidget(self.cfg, self)
        self.dock.model_changed.connect(self._on_model_selected)
        self.dock.outfit_changed.connect(self._switch_outfit)
        self.dock.refresh_requested.connect(lambda: self.refresh_quota(manual=True))
        self.dock.settings_requested.connect(self.open_settings)
        self.dock.toggle_expand_requested.connect(lambda _: (self.adjustSize(), self._clamp_to_screen()))
        self.dock.hide_dock_requested.connect(self._toggle_quota_dock)
        self.dock.setVisible(not self.cfg.hide_quota_dock)
        root.addWidget(self.dock, 0, Qt.AlignmentFlag.AlignHCenter)

        # 启动时先用本地缓存预填真实额度，断网启动也能秒显不闪烁
        if self.cfg.quota_source != "demo":
            cached = load_quota_cache()
            if cached is not None:
                self.dock.update_snapshot(cached)

        # 气泡自动隐藏定时器
        self._bubble_timer = QTimer(self)
        self._bubble_timer.setSingleShot(True)
        self._bubble_timer.timeout.connect(self._hide_bubble)

        # 心情恢复定时器
        self._mood_timer = QTimer(self)
        self._mood_timer.setSingleShot(True)
        self._mood_timer.timeout.connect(self._sync_mood_with_quota)

        # 额度定时轮询（隐藏停刷 + 闲时自适应降频 + 离线指数退避）
        self._poll_timer = QTimer(self)
        self._poll_timer.timeout.connect(self.refresh_quota)
        self._sync_poll_timer_state()

        # 事件驱动防抖刷新（Antigravity 对话结束或重置倒计时归零后精准拉取）
        self._event_refresh_timer = QTimer(self)
        self._event_refresh_timer.setSingleShot(True)
        self._event_refresh_timer.timeout.connect(self.refresh_quota)

        # 每分钟在本地刷新重置倒计时（零网络开销）
        self._countdown_timer = QTimer(self)
        self._countdown_timer.timeout.connect(self._on_countdown_tick)
        self._countdown_timer.start(60_000)

        # 桌面闲置漫步状态巡检（1 Hz 极低开销，全屏视频/游戏自动暂停）与 30 FPS 平滑移动
        self._roam_check_timer = QTimer(self)
        self._roam_check_timer.timeout.connect(self._roam_check_tick)
        self._roam_check_timer.start(1000)

        self._roam_move_timer = QTimer(self)
        self._roam_move_timer.timeout.connect(self._roam_move_step)

        # 可选 Antigravity UDP 生命周期联动监听
        self._udp_server = UdpEventServer(self.cfg.udp_port)
        self._udp_server.event_received.connect(self._on_udp_event)
        if self.cfg.enable_udp_listener:
            self._udp_server.start()

        self._setup_tray()
        self._restore_position()

        # 启动后仅在额度看板展开时立即拉取一次额度，并展示问候气泡（不自动发声）
        if self._should_poll_now():
            QTimer.singleShot(300, self.refresh_quota)
        QTimer.singleShot(
            800,
            lambda: self.say(
                STARTUP_GREETING_CN,
                "idle",
                5500,
                ja_text=STARTUP_GREETING_JA,
                voice_event="startup",
                speak=False,
            ),
        )

    def _apply_window_flags(self) -> None:
        flags = Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool
        if self.cfg.always_on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)

    def _restore_position(self) -> None:
        screen = QApplication.primaryScreen()
        if not screen:
            return
        avail = screen.availableGeometry()
        self.adjustSize()
        if self.cfg.window_x is not None and self.cfg.window_y is not None:
            x = max(avail.left(), min(self.cfg.window_x, avail.right() - self.width()))
            y = max(avail.top(), min(self.cfg.window_y, avail.bottom() - self.height() - 8))
            self.move(x, y)
        else:
            x = avail.right() - self.width() - 28
            y = avail.bottom() - self.height() - 28
            self.move(x, y)

    def _clamp_to_screen(self) -> None:
        screen = self.screen() or QApplication.primaryScreen()
        if not screen:
            return
        avail = screen.availableGeometry()
        x = max(avail.left(), min(self.x(), avail.right() - self.width()))
        y = max(avail.top(), min(self.y(), avail.bottom() - self.height() - 8))
        if x != self.x() or y != self.y():
            self.move(x, y)

    def _setup_tray(self) -> None:
        icon_path = ensure_app_icon() or self.sprite_paths.get("idle") or self.sprite_paths.get("card")
        icon = QIcon(str(icon_path)) if icon_path else QIcon()
        self.tray = QSystemTrayIcon(icon, self)
        self.tray.setToolTip(f"{CHARACTER_NAME} · Antigravity 额度桌宠")
        self.tray.activated.connect(self._on_tray_activated)
        self._rebuild_tray_menu()
        self.tray.show()

    def _rebuild_tray_menu(self) -> None:
        old_menu = self.tray.contextMenu()
        menu = self._build_menu()
        self.tray.setContextMenu(menu)
        if old_menu is not None:
            old_menu.deleteLater()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            if self.isVisible():
                self.raise_()
                self.activateWindow()
            else:
                self._hidden_to_tray = False
                self.show()
                self.raise_()
                self._on_quota_visibility_restored()

    def _hide_bubble(self) -> None:
        if not self.bubble.isVisible():
            return
        old_h = self.height()
        self.bubble.hide()
        self.adjustSize()
        if self.isVisible():
            self.move(self.x(), self.y() + (old_h - self.height()))

    def say(
        self,
        text: str,
        mood: MoodState | None = None,
        duration_ms: int = 5000,
        ja_text: str = "",
        voice_event: str = "idle",
        speak: bool = False,
    ) -> None:
        if mood is not None:
            self.canvas.set_mood(mood)
            self._mood_timer.start(duration_ms + 800)
        old_h = self.height()
        self.bubble.setText(text)
        fm = QFontMetrics(self.bubble.font())
        max_text_w = 216
        rect = fm.boundingRect(
            QRect(0, 0, max_text_w, 160),
            Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignCenter,
            text,
        )
        w = min(244, max(96, rect.width() + 26))
        h = min(110, max(28, rect.height() + 14))
        self.bubble.setFixedSize(w, h)
        self.bubble.show()
        self.adjustSize()
        if self.isVisible():
            self.move(self.x(), self.y() + (old_h - self.height()))
        self._bubble_timer.start(duration_ms)
        if speak:
            self.voice.speak(ja_text, event=voice_event)

    def _current_pct(self) -> float | None:
        m = self.dock.current_model()
        return m.remaining_pct if m else None

    def _sync_mood_with_quota(self) -> None:
        pct = self._current_pct()
        if pct is not None and pct <= 20:
            self.canvas.set_mood("alert")
        else:
            self.canvas.set_mood("idle")

    # ---------------- 互动响应 ----------------

    def _interact_with_voice(self, event: str, duration_ms: int = 4800) -> None:
        """点击互动：若命中本地动画原声切片，则精准同步播放对应音频与匹配字幕。"""
        pct = self._current_pct()
        target_event = event
        if event == "click" and pct is not None and pct <= 20:
            target_event = "alert"

        valid_moods: set[str] = {"idle", "icecream", "thinking", "alert"}
        if self.cfg.voice_enabled and (self.cfg.voice_engine or "custom").lower() in ("custom", "auto"):
            clip = pick_custom_voice_clip(target_event)
            if clip is not None:
                fallback = pick_quote(event, pct)
                cn_text = clip.cn_text or fallback.text
                ja_text = clip.ja_text or fallback.ja_text
                if event == "icecream":
                    mood: MoodState = "icecream"
                elif target_event == "alert":
                    mood = "alert"
                elif clip.mood in valid_moods:
                    mood = clip.mood  # type: ignore[assignment]
                else:
                    mood = fallback.mood
                self.say(cn_text, mood, duration_ms, ja_text=ja_text, voice_event=target_event, speak=False)
                self.voice.play_file(clip.path)
                return

        q = pick_quote(event, pct)
        self.say(q.text, q.mood, duration_ms, ja_text=q.ja_text, voice_event=q.event, speak=True)

    def _on_pet_clicked(self) -> None:
        self._stop_roaming()
        self._interact_with_voice("click", duration_ms=4800)

    def _on_feed_icecream(self) -> None:
        self._stop_roaming()
        self._interact_with_voice("icecream", duration_ms=5500)

    def _on_drag_started(self) -> None:
        self._stop_roaming()
        q = pick_quote("drag_start", self._current_pct())
        self.say(q.text, q.mood, 2500, ja_text=q.ja_text, voice_event=q.event, speak=False)

    def _on_drag_moved(self, delta: QPoint) -> None:
        self.move(self.pos() + delta)

    def _on_drag_ended(self) -> None:
        self.cfg.window_x = self.x()
        self.cfg.window_y = self.y()
        save_config(self.cfg)
        q = pick_quote("drag_end", self._current_pct())
        self.say(q.text, q.mood, 3200, ja_text=q.ja_text, voice_event=q.event, speak=False)

    def _on_model_selected(self, model_id: str) -> None:
        m = self.dock.current_model()
        if not m:
            return
        if m.remaining_pct <= 0:
            self.say(
                f"「{m.display_name}」魔力已耗尽（0%），预计 {m.reset_countdown} 后重置。",
                "alert",
                5000,
                speak=False,
            )
        elif m.remaining_pct <= 20:
            self.say(
                f"注意，「{m.display_name}」仅剩 {m.remaining_pct:.0f}% 额度了。",
                "alert",
                4500,
                speak=False,
            )
        else:
            self.say(
                f"已切换盯防模型：{m.display_name}（剩余 {m.remaining_pct:.0f}%）",
                "idle",
                3500,
                speak=False,
            )

    def _on_udp_event(self, ev: str, msg: str) -> None:
        if ev in ("thinking", "planning"):
            self._unchanged_polls = 0
            self._sync_poll_timer_state()
            q = pick_quote("thinking")
            self.say(msg or q.text, "thinking", 5000, speak=False)
        elif ev in ("coding", "review"):
            self._unchanged_polls = 0
            self._sync_poll_timer_state()
            self.say(
                msg or "正在检索代码线索，别打扰我。",
                "thinking",
                4500,
                speak=False,
            )
        elif ev in ("celebrate", "done", "stop"):
            q = pick_quote("celebrate")
            self.say(msg or q.text, "icecream", 5500, speak=False)
            self._schedule_event_refresh(delay_ms=2000)
        elif ev == "idle":
            self._sync_mood_with_quota()

    # ---------------- 桌面闲置 3 分钟自动漫步（全屏视频/游戏自动防打扰） ----------------

    def _own_hwnd(self) -> int:
        if os.name != "nt":
            return 0
        try:
            return int(self.winId())
        except Exception:
            return 0

    def _stop_roaming(self) -> None:
        self._roam_active = False
        self._roam_target = None
        self._roam_pause_until = 0.0
        if self._roam_move_timer.isActive():
            self._roam_move_timer.stop()
        self.canvas.set_roaming_motion(False, False)

    def _pick_roam_target(self) -> QPoint | None:
        screen = self.screen() or QApplication.primaryScreen()
        if not screen:
            return None
        avail = screen.availableGeometry()
        margin = 16
        min_x = avail.left() + margin
        max_x = max(min_x, avail.right() - self.width() - margin)
        min_y = avail.top() + margin
        max_y = max(min_y, avail.bottom() - self.height() - margin)

        cur_x, cur_y = self.x(), self.y()
        best = QPoint(random.randint(min_x, max_x), random.randint(min_y, max_y))
        # 优先选择有一定移动距离的目标点，避免原地小幅度抖动
        for _ in range(6):
            cand = QPoint(random.randint(min_x, max_x), random.randint(min_y, max_y))
            if math.hypot(cand.x() - cur_x, cand.y() - cur_y) >= 140.0:
                best = cand
                break
        return best

    def _roam_check_tick(self) -> None:
        settings_open = bool(self._settings_dlg is not None and self._settings_dlg.isVisible())
        idle_sec = get_system_idle_seconds()
        fullscreen = is_fullscreen_or_game_active(self._own_hwnd())
        allowed = should_allow_roaming(
            roam_enabled=self.cfg.roam_enabled,
            lock_position=self.cfg.lock_position,
            is_visible=(not self._hidden_to_tray) and self.isVisible(),
            is_dragging=self.canvas._dragging,
            settings_open=settings_open,
            idle_seconds=idle_sec,
            idle_threshold_sec=max(10, int(self.cfg.roam_idle_sec)),
            fullscreen_active=fullscreen,
        )
        if not allowed:
            if self._roam_active or self._roam_move_timer.isActive():
                self._stop_roaming()
            return

        now = time.monotonic()
        if not self._roam_active:
            self._roam_active = True
            self._roam_pause_until = 0.0

        if self._roam_move_timer.isActive():
            return

        if now < self._roam_pause_until:
            return

        target = self._pick_roam_target()
        if target is None:
            return
        self._roam_target = target
        self._roam_pos_x = float(self.x())
        self._roam_pos_y = float(self.y())
        self._roam_last_step = now
        self._roam_speed_px = random.uniform(115.0, 155.0)
        self.canvas.set_roaming_motion(True, facing_left=(target.x() < self.x()))
        self._roam_move_timer.start(33)

    def _roam_move_step(self) -> None:
        if not self._roam_active or self._roam_target is None or self.cfg.lock_position or self.canvas._dragging:
            self._stop_roaming()
            return
        # 实时检测是否动了鼠标，用户一回归立即刹车停稳
        if get_system_idle_seconds() < 1.5:
            self._stop_roaming()
            return

        now = time.monotonic()
        dt = max(0.01, min(0.08, now - self._roam_last_step))
        self._roam_last_step = now

        dx = float(self._roam_target.x()) - self._roam_pos_x
        dy = float(self._roam_target.y()) - self._roam_pos_y
        dist = math.hypot(dx, dy)
        step_dist = self._roam_speed_px * dt

        if dist <= max(4.0, step_dist):
            self.move(self._roam_target.x(), self._roam_target.y())
            self._roam_target = None
            self._roam_move_timer.stop()
            self.canvas.set_roaming_motion(False, False)
            self._roam_pause_until = now + random.uniform(3.5, 6.5)
            return

        ratio = step_dist / dist
        self._roam_pos_x += dx * ratio
        self._roam_pos_y += dy * ratio
        self.canvas.set_roaming_motion(True, facing_left=(dx < -1.0))
        self.move(int(round(self._roam_pos_x)), int(round(self._roam_pos_y)))

    # ---------------- 额度轮询（事件驱动 + 闲时降频 + 隐藏停刷） ----------------

    def _should_poll_now(self) -> bool:
        return (not self._hidden_to_tray) and (not self.cfg.hide_quota_dock)

    def _compute_poll_interval_ms(self) -> int:
        base_sec = max(15, int(self.cfg.refresh_interval_sec))
        if self._consecutive_failures > 0:
            sec = min(300, base_sec * (2 ** min(self._consecutive_failures, 3)))
        elif self._unchanged_polls >= 6:
            sec = min(300, base_sec * 3)
        elif self._unchanged_polls >= 3:
            sec = min(300, base_sec * 2)
        else:
            sec = base_sec
        return sec * 1000

    def _sync_poll_timer_state(self) -> None:
        if not self._should_poll_now():
            if self._poll_timer.isActive():
                self._poll_timer.stop()
            return
        interval_ms = self._compute_poll_interval_ms()
        if not self._poll_timer.isActive() or self._poll_timer.interval() != interval_ms:
            self._poll_timer.start(interval_ms)

    def _schedule_event_refresh(self, delay_ms: int = 2000, min_gap_sec: float = 8.0) -> None:
        """Antigravity 对话结束或限额倒计时归零后，带防抖精准刷新一次最新额度。"""
        self._unchanged_polls = 0
        self._sync_poll_timer_state()
        if not self._should_poll_now():
            return
        if self._last_sync_monotonic > 0 and (time.monotonic() - self._last_sync_monotonic) < min_gap_sec:
            return
        self._event_refresh_timer.start(max(200, int(delay_ms)))

    def _on_quota_visibility_restored(self) -> None:
        self._unchanged_polls = 0
        self._sync_poll_timer_state()
        if self._should_poll_now() and (
            self._last_sync_monotonic <= 0 or (time.monotonic() - self._last_sync_monotonic) >= 30.0
        ):
            self.refresh_quota()

    def _on_countdown_tick(self) -> None:
        if self.isVisible() and self.dock.isVisible():
            just_reset = self.dock.refresh_countdowns()
            if just_reset:
                self._schedule_event_refresh(delay_ms=3000, min_gap_sec=5.0)

    def refresh_quota(self, manual: bool = False, force_refresh_meta: bool = False) -> None:
        if manual:
            self._consecutive_failures = 0
            self._unchanged_polls = 0
            self._sync_poll_timer_state()
        elif not self._should_poll_now():
            return
        if self._quota_thread and self._quota_thread.is_alive():
            return
        self.dock.set_loading()
        self._quota_worker = QuotaWorker(self.cfg, force_refresh_meta=force_refresh_meta)
        self._quota_worker.finished.connect(self._on_quota_fetched)
        self._quota_thread = threading.Thread(target=self._quota_worker.run, daemon=True)
        self._quota_thread.start()

    def _on_quota_fetched(self, snapshot: QuotaSnapshot) -> None:
        changed = self.dock.update_snapshot(snapshot)
        if changed:
            self.adjustSize()
            self._clamp_to_screen()
            self._rebuild_tray_menu()
        self._sync_mood_with_quota()

        if snapshot.is_offline:
            self._consecutive_failures += 1
            self._sync_poll_timer_state()
            return

        self._consecutive_failures = 0
        self._last_sync_monotonic = time.monotonic()

        sig = snapshot_signature(snapshot)
        if self._last_quota_sig is not None and sig == self._last_quota_sig:
            self._unchanged_polls += 1
        else:
            self._unchanged_polls = 0
            self._last_quota_sig = sig
        self._sync_poll_timer_state()

        m = self.dock.current_model()
        if m and m.remaining_pct <= 20 and self._low_quota_warned_model != m.model_id:
            self._low_quota_warned_model = m.model_id
            q = pick_quote("idle", m.remaining_pct)
            self.say(f"{m.display_name}: {q.text}", "alert", 6000, speak=False)

    # ---------------- 菜单与设置 ----------------

    def _build_menu(self) -> QMenu:
        menu = QMenu(self)
        menu.setStyleSheet(
            """
            QMenu {
                background-color: #191030;
                color: #f5ebff;
                border: 1px solid #c99d4a;
                padding: 4px;
            }
            QMenu::item { padding: 6px 18px; border-radius: 4px; }
            QMenu::item:selected { background-color: #6d28d9; color: #fffbeb; }
            """
        )

        act_refresh = QAction("↻ 立即刷新额度", menu)
        act_refresh.triggered.connect(lambda: self.refresh_quota(manual=True))
        menu.addAction(act_refresh)

        act_ice = QAction("🍦 投喂冰淇淋", menu)
        act_ice.triggered.connect(self._on_feed_icecream)
        menu.addAction(act_ice)

        if self.dock.snapshot and self.dock.snapshot.models:
            model_menu = menu.addMenu("🎯 快速切换模型")
            for m in self.dock.snapshot.models:
                mark = "✓ " if m.model_id == self.cfg.selected_model_id else "   "
                act = QAction(f"{mark}{m.display_name} ({m.remaining_pct:.0f}%)", model_menu)
                act.triggered.connect(lambda _chk=False, mid=m.model_id: self.dock.select_model(mid))
                model_menu.addAction(act)

        act_dock = QAction(
            "📊 显示额度面板" if self.cfg.hide_quota_dock else "📊 隐藏额度面板",
            menu,
        )
        act_dock.triggered.connect(self._toggle_quota_dock)
        menu.addAction(act_dock)

        outfit_menu = menu.addMenu("👗 切换角色形态")
        cur_outfit = normalize_pet_outfit(self.cfg.pet_outfit)
        for outfit_key, outfit_label in PET_OUTFITS:
            mark = "✓ " if outfit_key == cur_outfit else "   "
            act = QAction(f"{mark}{outfit_label}", outfit_menu)
            act.triggered.connect(lambda _chk=False, ok=outfit_key: self._switch_outfit(ok))
            outfit_menu.addAction(act)

        act_lock = QAction(
            "🔓 解锁桌宠位置" if self.cfg.lock_position else "🔒 锁定桌宠位置",
            menu,
        )
        act_lock.triggered.connect(self._toggle_lock_position)
        menu.addAction(act_lock)

        act_roam = QAction(
            "🏃 关闭闲置漫步" if self.cfg.roam_enabled else "🏃 开启闲置漫步",
            menu,
        )
        act_roam.triggered.connect(self._toggle_roam_enabled)
        menu.addAction(act_roam)

        act_ontop = QAction(
            "📌 取消始终置顶" if self.cfg.always_on_top else "📌 开启始终置顶",
            menu,
        )
        act_ontop.triggered.connect(self._toggle_always_on_top)
        menu.addAction(act_ontop)

        act_voice = QAction(
            "🔇 静音日语语音" if self.cfg.voice_enabled else "🔊 开启日语语音",
            menu,
        )
        act_voice.triggered.connect(self._toggle_voice)
        menu.addAction(act_voice)

        menu.addSeparator()

        act_settings = QAction("⚙ 桌宠设置...", menu)
        act_settings.triggered.connect(self.open_settings)
        menu.addAction(act_settings)

        act_toggle_vis = QAction("👁 隐藏到托盘" if self.isVisible() else "👁 显示桌宠", menu)
        act_toggle_vis.triggered.connect(self._toggle_visible)
        menu.addAction(act_toggle_vis)

        act_quit = QAction("❌ 退出桌宠", menu)
        act_quit.triggered.connect(self._quit_pet)
        menu.addAction(act_quit)
        return menu

    def _toggle_quota_dock(self) -> None:
        self.cfg.hide_quota_dock = not self.cfg.hide_quota_dock
        save_config(self.cfg)
        self.dock.setVisible(not self.cfg.hide_quota_dock)
        self.adjustSize()
        self._clamp_to_screen()
        self._rebuild_tray_menu()
        if self.cfg.hide_quota_dock:
            self._event_refresh_timer.stop()
            self._sync_poll_timer_state()
        else:
            self._on_quota_visibility_restored()

    def _toggle_lock_position(self) -> None:
        self.cfg.lock_position = not self.cfg.lock_position
        if self.cfg.lock_position:
            self._stop_roaming()
        save_config(self.cfg)
        self._rebuild_tray_menu()
        self.say(
            "位置已锁定，不会再被误拖啦。" if self.cfg.lock_position else "已解锁位置，可以自由拖动我了。",
            "idle",
            2800,
            speak=False,
        )

    def _toggle_roam_enabled(self) -> None:
        self.cfg.roam_enabled = not self.cfg.roam_enabled
        if not self.cfg.roam_enabled:
            self._stop_roaming()
        save_config(self.cfg)
        self._rebuild_tray_menu()
        self.say(
            "已开启闲置 3 分钟桌面自由漫步（全屏视频/游戏时自动回避）。"
            if self.cfg.roam_enabled
            else "已关闭闲置自由漫步，我会乖乖待在原地。",
            "idle",
            3200,
            speak=False,
        )

    def _quit_pet(self) -> None:
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            (CONFIG_DIR / ".user_closed").write_text(str(time.time()), encoding="utf-8")
        except Exception:
            pass
        QApplication.quit()

    def _show_context_menu(self, global_pos: QPoint) -> None:
        menu = self._build_menu()
        menu.exec(global_pos)

    def _switch_outfit(self, outfit: str) -> None:
        target = normalize_pet_outfit(outfit)
        if target == normalize_pet_outfit(self.cfg.pet_outfit) and self.sprite_paths:
            return
        self.cfg.pet_outfit = target
        self.cfg.card_mode = False
        save_config(self.cfg)
        self.sprite_paths = ensure_sprites(target)
        self.canvas._particles.clear()
        self.canvas.update_sprites(self.sprite_paths)
        self.dock.sync_outfit_tooltip()
        self.adjustSize()
        self._clamp_to_screen()
        self._rebuild_tray_menu()
        outfit_lines = {
            "arcana_white": "照亮真相的白光——奥秘天使形态已就位。",
            "casual": "换回日常常服轻松多了……顺便一起吃个冰淇淋吧。",
            "shadow": "暗影与奥秘的魔力已重新汇聚。",
        }
        self.say(outfit_lines.get(target, "换装完成。"), "idle", 3400, speak=False)

    def _toggle_card_mode(self) -> None:
        self.cfg.card_mode = not self.cfg.card_mode
        save_config(self.cfg)
        self.canvas.update()
        self._rebuild_tray_menu()

    def _toggle_always_on_top(self) -> None:
        self.cfg.always_on_top = not self.cfg.always_on_top
        save_config(self.cfg)
        self._apply_window_flags()
        self.show()

    def _toggle_voice(self) -> None:
        self.cfg.voice_enabled = not self.cfg.voice_enabled
        save_config(self.cfg)
        self.voice.apply_config(self.cfg)
        if not self.cfg.voice_enabled:
            self.voice.stop()
        self._rebuild_tray_menu()
        if self.cfg.voice_enabled:
            self._interact_with_voice("click", duration_ms=3200)
        else:
            self.say("日语语音已静音。", "idle", 2500, speak=False)

    def _toggle_visible(self) -> None:
        if self.isVisible():
            self._hidden_to_tray = True
            self._stop_roaming()
            self._event_refresh_timer.stop()
            self._sync_poll_timer_state()
            self.hide()
        else:
            self._hidden_to_tray = False
            self.show()
            self.raise_()
            self._on_quota_visibility_restored()
        self._rebuild_tray_menu()

    def open_settings(self) -> None:
        QTimer.singleShot(0, self._open_settings_impl)

    def _open_settings_impl(self) -> None:
        try:
            self._stop_roaming()
            _log("open_settings triggered")
            if self._settings_dlg is None:
                dlg = SettingsDialog(self.cfg)
                dlg.config_applied.connect(self._on_config_applied)
                dlg.auth_completed.connect(lambda: self.refresh_quota(manual=True, force_refresh_meta=True))
                dlg.finished.connect(self._on_settings_closed)
                self._settings_dlg = dlg
            else:
                self._settings_dlg._refresh_auth_label()

            dlg = self._settings_dlg
            screen = self.screen() or QApplication.primaryScreen()
            if screen:
                avail = screen.availableGeometry()
                dlg.adjustSize()
                x = avail.center().x() - dlg.width() // 2
                y = avail.center().y() - dlg.height() // 2
                x = max(avail.left(), min(x, avail.right() - dlg.width()))
                y = max(avail.top(), min(y, avail.bottom() - dlg.height()))
                dlg.move(x, y)

            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
            winvis = None
            if os.name == "nt":
                try:
                    hwnd = int(dlg.winId())
                    user32 = ctypes.windll.user32
                    # SW_RESTORE(9) / SW_SHOW(5) 可绕过 WshShell.Run(..., 0) 遗留的 STARTUPINFO SW_HIDE 状态
                    user32.ShowWindow(hwnd, 9 if user32.IsIconic(hwnd) else 5)
                    # HWND_TOPMOST(-1), SWP_NOMOVE(0x2) | SWP_NOSIZE(0x1) | SWP_SHOWWINDOW(0x40)
                    user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040)
                    user32.SetForegroundWindow(hwnd)
                    winvis = user32.IsWindowVisible(hwnd)
                except Exception as win_exc:
                    _log(f"win32 show failed: {win_exc!r}")
            _log(f"settings dialog shown: qt_vis={dlg.isVisible()} win_vis={winvis} pos=({dlg.x()},{dlg.y()})")
        except Exception as exc:
            _log(f"open_settings failed: {exc!r}")

    def _on_settings_closed(self) -> None:
        if self._settings_dlg is not None:
            if not (self._settings_dlg._auth_thread and self._settings_dlg._auth_thread.is_alive()):
                self._settings_dlg.deleteLater()
                self._settings_dlg = None

    def _on_config_applied(self) -> None:
        reset_http_session()
        self._apply_window_flags()
        self.show()
        self._hidden_to_tray = False
        self.sprite_paths = ensure_sprites(self.cfg.pet_outfit)
        self.canvas.update_sprites(self.sprite_paths)
        self.dock.sync_outfit_tooltip()
        self.canvas.set_scale(self.cfg.pet_scale)
        self.canvas._update_timer_interval()
        self.voice.apply_config(self.cfg)
        self._consecutive_failures = 0
        self._unchanged_polls = 0
        self._sync_poll_timer_state()
        if not self.cfg.roam_enabled or self.cfg.lock_position:
            self._stop_roaming()
        self.adjustSize()
        self._rebuild_tray_menu()
        self.refresh_quota(manual=True)

    def closeEvent(self, event: Any) -> None:  # noqa: N802
        if self._settings_dlg is not None:
            self._settings_dlg.close()
        self._stop_roaming()
        self._roam_check_timer.stop()
        self._event_refresh_timer.stop()
        self._poll_timer.stop()
        self._countdown_timer.stop()
        self.voice.stop()
        self._udp_server.stop()
        reset_http_session()
        self.tray.hide()
        super().closeEvent(event)
