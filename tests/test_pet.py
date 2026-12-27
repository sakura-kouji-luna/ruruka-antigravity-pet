"""森亚露露卡 Antigravity 桌宠核心功能与 UI 冒烟测试。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PyQt6.QtCore import QPoint, QPointF, Qt
from PyQt6.QtGui import QColor, QImage, QMouseEvent
from PyQt6.QtWidgets import QApplication, QTabWidget

from ruruka_pet.autostart import (
    create_windows_shortcuts,
    ensure_app_icon,
    is_windows_autostart_enabled,
    set_windows_autostart,
)
from ruruka_pet.character import pick_quote
from ruruka_pet.config import PetConfig
from ruruka_pet.quota_api import (
    _find_protobuf_field,
    build_demo_snapshot,
    fetch_quota_snapshot,
    format_countdown,
    infer_pool,
    load_quota_cache,
    parse_quota_summary_groups,
    refresh_snapshot_countdowns,
    reset_http_session,
    save_quota_cache,
    summarize_network_error,
)
from ruruka_pet.roaming import should_allow_roaming
from ruruka_pet.sprite_processor import ensure_sprites
from ruruka_pet.ui_pet import MagicParticle, RurukaPetWindow, SettingsDialog
from ruruka_pet.voice import (
    VoiceClipSelection,
    find_custom_voice_file,
    lookup_voice_subtitle,
    pick_custom_voice_clip,
    resolve_voice_audio,
)


class PetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication(sys.argv)

    def test_sprites_transparent_rgba(self) -> None:
        for outfit in ("shadow", "arcana_white", "casual"):
            sprites = ensure_sprites(outfit)
            for key in ("idle", "icecream", "thinking", "alert"):
                self.assertIn(key, sprites)
                path = Path(sprites[key])
                self.assertTrue(path.exists())
                with Image.open(path) as img:
                    self.assertEqual(img.mode, "RGBA")
                    for pt in ((0, 0), (img.width - 1, 0), (0, img.height - 1), (img.width - 1, img.height - 1)):
                        self.assertEqual(img.getpixel(pt)[3], 0)
            if "card" in sprites:
                self.assertTrue(Path(sprites["card"]).exists())

    def test_quota_helpers(self) -> None:
        self.assertEqual(infer_pool("claude-sonnet-4-5", "Claude Sonnet"), "Claude")
        self.assertEqual(infer_pool("gemini-3.5-flash", "Gemini Flash"), "Gemini Flash")
        self.assertEqual(infer_pool("gemini-3.5-pro", "Gemini Pro"), "Gemini Pro")
        self.assertEqual(infer_pool("gpt-oss-120b", "GPT-OSS"), "GPT")
        self.assertEqual(format_countdown("invalid"), "未知")
        snap = build_demo_snapshot()
        self.assertTrue(snap.is_demo)
        self.assertEqual(len(snap.models), 3)
        self.assertEqual(snap.models[0].display_name, "Gemini 模型")
        self.assertEqual(snap.models[1].display_name, "Claude 和 GPT 模型")
        self.assertGreaterEqual(len(snap.models[0].buckets), 2)

        parsed = parse_quota_summary_groups(
            {
                "groups": [
                    {
                        "displayName": "Gemini Models",
                        "buckets": [
                            {"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 1.0},
                            {"bucketId": "gemini-weekly", "window": "weekly", "remainingFraction": 0.96},
                        ],
                    },
                    {
                        "displayName": "Claude and GPT models",
                        "buckets": [
                            {"bucketId": "3p-weekly", "window": "weekly", "remainingFraction": 0.58},
                            {"bucketId": "3p-5h", "window": "5h", "remainingFraction": 1.0},
                        ],
                    },
                ]
            }
        )
        self.assertEqual([g.display_name for g in parsed], ["Gemini 模型", "Claude 和 GPT 模型"])
        self.assertEqual([b.label for b in parsed[0].buckets], ["周限额", "5 小时限额"])
        self.assertEqual(parsed[1].remaining_pct, 58.0)

    def test_protobuf_field_parser(self) -> None:
        inner = bytes([(3 << 3) | 2, len(b"1//test-refresh")]) + b"1//test-refresh"
        outer = bytes([(6 << 3) | 2, len(inner)]) + inner
        f6 = _find_protobuf_field(outer, 6)
        self.assertEqual(f6, inner)
        f3 = _find_protobuf_field(f6, 3)
        self.assertEqual(f3, b"1//test-refresh")

    def test_character_quotes(self) -> None:
        self.assertEqual(pick_quote("icecream").mood, "icecream")
        self.assertEqual(pick_quote("click", remaining_pct=10).mood, "alert")
        self.assertEqual(pick_quote("click", remaining_pct=85).mood, "idle")
        for ev in ("click", "icecream", "thinking", "celebrate", "drag_start", "drag_end", "idle"):
            q = pick_quote(ev)
            self.assertTrue(q.text.strip())
            self.assertTrue(q.ja_text.strip())

    def test_offline_cache_and_graceful_degradation(self) -> None:
        short, _ = summarize_network_error(
            "HTTPSConnectionPool(host='daily-cloudcode-pa.googleapis.com', port=443): "
            "Max retries exceeded (Caused by ProxyError('Unable to connect to proxy'))"
        )
        self.assertEqual(short, "代理未连接")
        short2, _ = summarize_network_error("Failed to establish a new connection: [Errno 11001] getaddrinfo failed")
        self.assertEqual(short2, "未联网")
        short3, _ = summarize_network_error("未配置 OAuth 客户端凭据，请在 ~/.ruruka_pet/oauth_client.json 中填写")
        self.assertEqual(short3, "缺少 OAuth 配置")

        with tempfile.TemporaryDirectory() as td:
            cache_file = Path(td) / "quota_cache.json"
            future_iso = (datetime.now(timezone.utc) + timedelta(hours=3, minutes=20)).isoformat()
            real_snap = build_demo_snapshot()
            real_snap.is_demo = False
            real_snap.plan_tier = "G1-PRO-TIER"
            real_snap.models[0].remaining_pct = 77.0
            real_snap.models[0].buckets[0].remaining_pct = 77.0
            real_snap.models[0].buckets[0].reset_time_iso = future_iso
            save_quota_cache(real_snap, cache_file)

            loaded = load_quota_cache(cache_file)
            self.assertIsNotNone(loaded)
            self.assertFalse(loaded.is_demo)
            self.assertTrue(loaded.is_cached)
            self.assertTrue(loaded.is_offline)
            self.assertEqual(loaded.models[0].remaining_pct, 77.0)
            self.assertIn("小时", loaded.models[0].buckets[0].reset_countdown)

            cfg = PetConfig(quota_source="auto", enable_udp_listener=False, voice_enabled=False)
            fake_tok = {"access_token": "tok", "refresh_token": "ref", "expires_at": 9999999999.0}
            with (
                patch("ruruka_pet.quota_api.load_saved_token", return_value=fake_tok),
                patch("ruruka_pet.quota_api._http_post", side_effect=ConnectionError("ConnectionError: getaddrinfo failed")),
            ):
                offline_snap = fetch_quota_snapshot(cfg, cache_file=cache_file)
            self.assertFalse(offline_snap.is_demo)
            self.assertTrue(offline_snap.is_offline)
            self.assertTrue(offline_snap.is_cached)
            self.assertEqual(offline_snap.error_message, "未联网")
            self.assertEqual(offline_snap.models[0].remaining_pct, 77.0)

            # 无缓存断网时也不应把长英文堆栈暴露给 UI
            empty_cache = Path(td) / "missing_cache.json"
            with (
                patch("ruruka_pet.quota_api.load_saved_token", return_value=fake_tok),
                patch("ruruka_pet.quota_api._http_post", side_effect=ConnectionError("HTTPSConnectionPool raw stack trace")),
            ):
                no_cache_snap = fetch_quota_snapshot(cfg, cache_file=empty_cache)
            self.assertTrue(no_cache_snap.is_offline)
            self.assertNotIn("HTTPSConnectionPool", no_cache_snap.error_message)
            self.assertIn("联网后自动同步", no_cache_snap.error_message)

            # 验证 UI 底栏单行显示与指数退避
            with patch("ruruka_pet.ui_pet.save_config"):
                win = RurukaPetWindow(cfg)
                self.assertFalse(win.dock.status_lbl.wordWrap())
                win._on_quota_fetched(offline_snap)
                self.assertEqual(win.dock.tier_pill.text(), "离线")
                self.assertIn("上次同步", win.dock.status_lbl.text())
                self.assertNotIn("HTTPSConnectionPool", win.dock.status_lbl.text())
                self.assertGreater(win._poll_timer.interval(), cfg.refresh_interval_sec * 1000)

                real_snap.is_offline = False
                real_snap.is_cached = False
                win._on_quota_fetched(real_snap)
                self.assertEqual(win._consecutive_failures, 0)
                self.assertEqual(win._poll_timer.interval(), cfg.refresh_interval_sec * 1000)
                win.close()

    def test_window_and_model_selector(self) -> None:
        cfg = PetConfig(quota_source="demo", enable_udp_listener=False, voice_enabled=False)
        with patch("ruruka_pet.ui_pet.save_config"):
            win = RurukaPetWindow(cfg)
            snap = build_demo_snapshot()
            snap.is_demo = False
            snap.account_email = "private-user@example.com"
            win._on_quota_fetched(snap)

            self.assertNotIn("private-user@example.com", win.dock.status_lbl.text())
            self.assertFalse(hasattr(win.dock, "title_lbl"))

            win.say("着陆完成。这片区域视野还不错。", "idle", 3000)
            self.assertLessEqual(win.bubble.height(), 60)

            self.assertEqual(win.dock.model_combo.count(), len(snap.models))
            self.assertEqual(win.dock.all_layout.count(), 3)

            snap.models[1].remaining_pct = 15.0
            snap.models[1].buckets[0].remaining_pct = 15.0
            win._on_quota_fetched(snap)
            win.dock.select_model("group:claude-and-gpt-models")
            current = win.dock.current_model()
            self.assertIsNotNone(current)
            self.assertEqual(current.model_id, "group:claude-and-gpt-models")
            self.assertEqual(win.canvas.mood, "alert")

            win.dock._on_toggle_expand()
            self.assertEqual(win.dock.all_layout.count(), 1)
            win.dock._on_toggle_expand()
            self.assertEqual(win.dock.all_layout.count(), 3)

            # 一键收起/显示整个额度面板
            self.assertFalse(win.cfg.hide_quota_dock)
            win._toggle_quota_dock()
            self.assertTrue(win.cfg.hide_quota_dock)
            self.assertTrue(win.dock.isHidden())
            win._toggle_quota_dock()
            self.assertFalse(win.cfg.hide_quota_dock)
            self.assertFalse(win.dock.isHidden())

            # 支持 3 套 2D 露露卡形态实时切换（暗影天使 / 奥秘天使纯白 / 日常常服），并在刷新键旁提供快捷入口
            self.assertIn("2d", str(win.sprite_paths["idle"]))
            self.assertFalse(hasattr(win, "_toggle_render_style"))
            self.assertTrue(hasattr(win.dock, "btn_outfit"))
            outfit_menu = win.dock._build_outfit_menu()
            self.assertEqual(len(outfit_menu.actions()), 3)
            win.dock.outfit_changed.emit("arcana_white")
            self.assertEqual(win.cfg.pet_outfit, "arcana_white")
            self.assertIn("arcana_white", str(win.sprite_paths["idle"]))
            self.assertIn("奥秘天使", win.dock.btn_outfit.toolTip())
            win.dock.outfit_changed.emit("casual")
            self.assertEqual(win.cfg.pet_outfit, "casual")
            self.assertIn("casual", str(win.sprite_paths["idle"]))
            win._switch_outfit("shadow")
            self.assertEqual(win.cfg.pet_outfit, "shadow")
            self.assertIn("2d", str(win.sprite_paths["idle"]))

            # 非模态打开精简设置弹窗
            win.open_settings()
            self._app.processEvents()
            self.assertIsNotNone(win._settings_dlg)
            self.assertTrue(win._settings_dlg.isVisible())
            win._settings_dlg.close()
            win.close()

    def test_slim_settings_dialog(self) -> None:
        cfg = PetConfig(
            pet_scale=1.1,
            refresh_interval_sec=180,
            always_on_top=False,
            lock_position=True,
            voice_enabled=True,
            voice_volume=45,
        )
        with patch("ruruka_pet.ui_pet.is_windows_autostart_enabled", return_value=False):
            dlg = SettingsDialog(cfg)

        # 单页极简设计：移除多余的 3D 切换 / 刷新频率 / 试听 / 原声目录 / 高级选项等控件
        self.assertEqual(dlg.findChildren(QTabWidget), [])
        for removed_attr in (
            "style_combo",
            "interval_combo",
            "btn_test_voice",
            "btn_open_voices",
            "btn_advanced",
            "advanced_box",
            "voice_engine_combo",
            "voice_speaker_combo",
            "udp_spin",
            "source_combo",
        ):
            self.assertFalse(hasattr(dlg, removed_attr))

        self.assertEqual(dlg.scale_slider.value(), 110)
        self.assertEqual(
            [dlg.outfit_combo.itemData(i) for i in range(dlg.outfit_combo.count())],
            ["shadow", "arcana_white", "casual"],
        )
        self.assertEqual(dlg.outfit_combo.currentData(), "shadow")
        self.assertGreater(dlg.outfit_combo.view().palette().text().color().lightness(), 200)
        self.assertEqual([dlg.fps_combo.itemData(i) for i in range(dlg.fps_combo.count())], [30, 60, 90])
        self.assertEqual([dlg.fps_combo.itemText(i) for i in range(dlg.fps_combo.count())], ["30 FPS", "60 FPS", "90 FPS"])
        self.assertEqual(dlg.fps_combo.currentData(), 60)
        # 下拉列表文本颜色必须是亮色，避免深紫背景黑字看不清
        self.assertGreater(dlg.fps_combo.view().palette().text().color().lightness(), 200)
        self.assertTrue(dlg.chk_lock_pos.isChecked())
        self.assertTrue(dlg.chk_roam.isChecked())
        self.assertEqual(dlg.voice_volume_slider.value(), 45)

        with (
            patch("ruruka_pet.ui_pet.save_config"),
            patch("ruruka_pet.ui_pet.set_windows_autostart") as m_auto,
        ):
            dlg.outfit_combo.setCurrentIndex(dlg.outfit_combo.findData("arcana_white"))
            dlg.scale_slider.setValue(90)
            dlg.fps_combo.setCurrentIndex(dlg.fps_combo.findData(90))
            dlg.chk_effects.setChecked(False)
            dlg.chk_autostart.setChecked(True)
            dlg.chk_roam.setChecked(False)
            dlg.voice_volume_slider.setValue(30)
            dlg._apply_and_close()
            m_auto.assert_called_once_with(True)

        self.assertEqual(cfg.pet_outfit, "arcana_white")
        self.assertEqual(cfg.pet_scale, 0.9)
        self.assertEqual(cfg.animation_fps, 90)
        self.assertEqual(cfg.refresh_interval_sec, 60)
        self.assertFalse(cfg.roam_enabled)
        self.assertFalse(cfg.show_magic_circle)
        self.assertFalse(cfg.show_particles)
        self.assertEqual(cfg.voice_volume, 30)
        dlg.close()

    def test_lock_position_and_canvas_power_saving(self) -> None:
        cfg = PetConfig(
            quota_source="demo",
            enable_udp_listener=False,
            voice_enabled=False,
            lock_position=True,
        )
        with patch("ruruka_pet.ui_pet.save_config"):
            win = RurukaPetWindow(cfg)
            win.show()
            self._app.processEvents()
            self.assertTrue(win.canvas._anim_timer.isActive())
            self.assertEqual(win.canvas._anim_timer.timerType(), Qt.TimerType.PreciseTimer)
            self.assertEqual(win.cfg.animation_fps, 60)
            self.assertEqual(win.canvas._anim_timer.interval(), 16)

            for fps, expected_ms in ((30, 33), (60, 16), (90, 11)):
                win.cfg.animation_fps = fps
                win.canvas._update_timer_interval()
                self.assertEqual(win.canvas._anim_timer.interval(), expected_ms)

            # 2D 模式下绘制后应写入立绘/光晕/阴影/魔法阵缓存，降低高帧率 CPU 占用
            win.canvas.repaint()
            self.assertGreater(len(win.canvas._scaled_cache), 0)
            self.assertGreater(len(win.canvas._glow_cache), 0)
            self.assertGreater(len(win.canvas._shadow_cache), 0)
            self.assertGreater(len(win.canvas._magic_circle_cache), 0)

            # 防回归：存在极低透明度的背面粒子时，露露卡本体仍必须保持完全不透明（不透明闪烁）
            win.canvas._particles = [
                MagicParticle(
                    angle=-1.5,  # sin(angle) < 0 -> 背面粒子
                    radius_x=40.0,
                    y_offset=160.0,
                    angular_speed=0.03,
                    vy=-0.5,
                    life=1.0,
                    max_life=60.0,  # 极低 opacity
                    size=5.0,
                    kind="star",
                    hue=QColor(255, 250, 236, 235),
                )
            ]
            img = QImage(win.canvas.size(), QImage.Format.Format_ARGB32_Premultiplied)
            img.fill(0)
            win.canvas.render(img)
            self.assertEqual(img.pixelColor(win.canvas.width() // 2, win.canvas.height() // 2).alpha(), 255)

            # 锁定位置时拖拽不移动窗口
            drag_moves: list[QPoint] = []
            win.canvas.drag_moved.connect(drag_moves.append)
            press = QMouseEvent(
                QMouseEvent.Type.MouseButtonPress,
                QPointF(50, 50),
                QPointF(100, 100),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
            move = QMouseEvent(
                QMouseEvent.Type.MouseMove,
                QPointF(80, 80),
                QPointF(130, 130),
                Qt.MouseButton.NoButton,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
            win.canvas.mousePressEvent(press)
            win.canvas.mouseMoveEvent(move)
            self.assertEqual(drag_moves, [])

            # 隐藏窗口时应暂停动画定时器以省电
            win.hide()
            self._app.processEvents()
            self.assertFalse(win.canvas._anim_timer.isActive())
            win.close()

    def test_single_instance_lock(self) -> None:
        from ruruka_pet.__main__ import _acquire_single_instance_lock, _release_single_instance_lock, is_pet_running

        test_mutex = f"Local\\RurukaPetTestLock_{os.getpid()}_{id(self)}"
        self.assertFalse(is_pet_running(test_mutex))
        h1 = _acquire_single_instance_lock(test_mutex)
        self.assertIsNotNone(h1)
        try:
            if os.name == "nt":
                self.assertTrue(is_pet_running(test_mutex))
                self.assertIsNone(_acquire_single_instance_lock(test_mutex))
        finally:
            _release_single_instance_lock(h1)
        self.assertFalse(is_pet_running(test_mutex))

    def test_autostart_icon_and_shortcuts(self) -> None:
        icon = ensure_app_icon()
        self.assertIsNotNone(icon)
        self.assertTrue(icon.exists())

        if os.name == "nt":
            test_name = f"RurukaPetTestRun_{os.getpid()}"
            try:
                self.assertFalse(is_windows_autostart_enabled(test_name))
                self.assertTrue(set_windows_autostart(True, test_name))
                self.assertTrue(is_windows_autostart_enabled(test_name))
                self.assertFalse(set_windows_autostart(False, test_name))
            finally:
                set_windows_autostart(False, test_name)

            with tempfile.TemporaryDirectory() as td:
                d_dir = Path(td) / "Desktop"
                s_dir = Path(td) / "StartMenu"
                created = create_windows_shortcuts(
                    desktop=True,
                    start_menu=True,
                    desktop_dir=d_dir,
                    start_menu_dir=s_dir,
                )
                self.assertEqual(len(created), 2)
                for lnk in created:
                    self.assertTrue(lnk.exists())

    def test_voice_subtitle_exact_sync(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vdir = Path(td)
            (vdir / "click").mkdir()
            clip_file = vdir / "click" / "02_watashi_no_kotae.mp3"
            clip_file.write_bytes(b"ID3test")
            custom_file = vdir / "click" / "99_custom_line.mp3"
            custom_file.write_bytes(b"ID3custom")
            (vdir / "manifest.json").write_text(
                json.dumps({"custom_line": {"cn": "自定义测试台词", "ja": "テスト", "mood": "icecream"}}),
                encoding="utf-8",
            )

            sub1 = lookup_voice_subtitle(clip_file, vdir)
            self.assertIsNotNone(sub1)
            self.assertEqual(sub1["cn"], "我的答案，现在展示给你看！")

            sub2 = lookup_voice_subtitle(custom_file, vdir)
            self.assertIsNotNone(sub2)
            self.assertEqual(sub2["cn"], "自定义测试台词")

            found = find_custom_voice_file("click", vdir)
            self.assertIsNotNone(found)
            self.assertIsNone(find_custom_voice_file("icecream", vdir))

            fake_win = Path(td) / "win_fallback.wav"
            fake_win.write_bytes(b"RIFF\x00\x00\x00\x00WAVEfmt ")
            cfg = PetConfig(voice_enabled=True, voice_engine="auto", voice_speaker="ja-JP-NanamiNeural")
            with (
                patch("ruruka_pet.voice.find_custom_voice_file", return_value=None),
                patch("ruruka_pet.voice.synthesize_edge_tts", return_value=None),
                patch("ruruka_pet.voice.synthesize_windows_tts", return_value=fake_win) as m_win,
            ):
                resolved = resolve_voice_audio(cfg, "なるほどね。", "click")
                self.assertEqual(resolved, fake_win)
                m_win.assert_called_once()

            # 验证点击桌宠时字幕与播放的文件严格一致
            cfg_click = PetConfig(quota_source="demo", enable_udp_listener=False, voice_enabled=True, voice_engine="custom")
            sel = VoiceClipSelection(
                path=clip_file,
                cn_text="我的答案，现在展示给你看！",
                ja_text="私の答え、示します！",
                mood="thinking",
            )
            with (
                patch("ruruka_pet.ui_pet.save_config"),
                patch("ruruka_pet.ui_pet.pick_custom_voice_clip", return_value=sel),
            ):
                win = RurukaPetWindow(cfg_click)
                with patch.object(win.voice, "play_file") as m_play:
                    win._on_pet_clicked()
                    m_play.assert_called_once_with(clip_file)
                    self.assertEqual(win.bubble.text(), "我的答案，现在展示给你看！")
                    self.assertEqual(win.canvas.mood, "thinking")
                win.close()

    def test_click_only_voice_no_auto_idle(self) -> None:
        cfg = PetConfig(quota_source="demo", enable_udp_listener=False, voice_enabled=True, voice_engine="custom")
        with patch("ruruka_pet.ui_pet.save_config"):
            win = RurukaPetWindow(cfg)
            self.assertFalse(hasattr(win, "_idle_quote_timer"))
            with (
                patch.object(win.voice, "speak") as m_speak,
                patch.object(win.voice, "play_file") as m_play,
            ):
                win._on_drag_started()
                win._on_drag_ended()
                win._on_udp_event("thinking", "")
                win._on_udp_event("celebrate", "")
                snap = build_demo_snapshot()
                snap.models[0].remaining_pct = 5.0
                win._on_quota_fetched(snap)
                m_speak.assert_not_called()
                m_play.assert_not_called()

                win._on_pet_clicked()
                self.assertEqual(m_speak.call_count + m_play.call_count, 1)
                win._on_feed_icecream()
                self.assertEqual(m_speak.call_count + m_play.call_count, 2)
            win.close()

    def test_fast_sync_meta_cache_and_single_request(self) -> None:
        reset_http_session()
        with tempfile.TemporaryDirectory() as td:
            cache_file = Path(td) / "quota_cache.json"
            token_store: dict[str, object] = {
                "access_token": "tok-1",
                "refresh_token": "ref-1",
                "expires_at": time.time() + 3600,
            }
            called_urls: list[str] = []

            def fake_post(url: str, cfg: PetConfig, **kwargs: object) -> MagicMock:
                called_urls.append(url)
                resp = MagicMock()
                resp.status_code = 200
                if "loadCodeAssist" in url:
                    resp.json.return_value = {
                        "cloudaicompanionProject": "proj-123",
                        "paidTier": {"id": "g1-pro-tier"},
                    }
                elif "retrieveUserQuotaSummary" in url:
                    resp.json.return_value = {
                        "groups": [
                            {
                                "displayName": "Gemini Models",
                                "buckets": [
                                    {"bucketId": "gemini-weekly", "window": "weekly", "remainingFraction": 0.91},
                                ],
                            }
                        ]
                    }
                else:
                    resp.status_code = 404
                return resp

            def fake_save_token(updated: dict[str, object]) -> None:
                token_store.clear()
                token_store.update(updated)

            cfg = PetConfig(quota_source="auto", enable_udp_listener=False, voice_enabled=False)
            with (
                patch("ruruka_pet.quota_api.load_saved_token", side_effect=lambda: dict(token_store)),
                patch("ruruka_pet.quota_api.save_token", side_effect=fake_save_token),
                patch("ruruka_pet.quota_api._http_post", side_effect=fake_post),
            ):
                # 第 1 次：无元信息缓存 -> loadCodeAssist + retrieveUserQuotaSummary（共 2 次，无 userinfo）
                snap1 = fetch_quota_snapshot(cfg, cache_file=cache_file)
                self.assertFalse(snap1.is_offline)
                self.assertEqual(snap1.plan_tier, "G1-PRO-TIER")
                self.assertEqual(len(called_urls), 2)
                self.assertTrue(any("loadCodeAssist" in u for u in called_urls))
                self.assertTrue(any("retrieveUserQuotaSummary" in u for u in called_urls))
                self.assertEqual(token_store.get("project_id"), "proj-123")

                # 第 2 次：命中元信息缓存 -> 仅 1 次 retrieveUserQuotaSummary
                called_urls.clear()
                snap2 = fetch_quota_snapshot(cfg, cache_file=cache_file)
                self.assertEqual(snap2.plan_tier, "G1-PRO-TIER")
                self.assertEqual(len(called_urls), 1)
                self.assertIn("retrieveUserQuotaSummary", called_urls[0])

    def test_incremental_diff_and_adaptive_polling(self) -> None:
        cfg = PetConfig(
            quota_source="demo",
            refresh_interval_sec=60,
            enable_udp_listener=False,
            voice_enabled=False,
        )
        with patch("ruruka_pet.ui_pet.save_config"):
            win = RurukaPetWindow(cfg)
            snap1 = build_demo_snapshot()
            snap1.is_demo = False
            snap1.plan_tier = "G1-PRO-TIER"
            win._on_quota_fetched(snap1)
            first_card = win.dock.all_layout.itemAt(0).widget()
            self.assertIsNotNone(first_card)
            self.assertEqual(win._poll_timer.interval(), 60_000)

            # 连续收到数据完全相同的快照：不重建卡片、不重建托盘菜单，并逐步闲时降频
            with patch.object(win, "_rebuild_tray_menu") as m_tray:
                for i in range(6):
                    same = build_demo_snapshot()
                    same.is_demo = False
                    same.plan_tier = "G1-PRO-TIER"
                    same.fetched_at = snap1.fetched_at + (i + 1) * 60
                    win._on_quota_fetched(same)
                m_tray.assert_not_called()
            self.assertIs(win.dock.all_layout.itemAt(0).widget(), first_card)
            self.assertEqual(win._unchanged_polls, 6)
            self.assertEqual(win._poll_timer.interval(), 180_000)

            # 收到 Antigravity 完成事件：立刻恢复基础频率并启动 2 秒防抖刷新
            win._last_sync_monotonic = time.monotonic() - 20.0
            win._on_udp_event("celebrate", "")
            self.assertEqual(win._unchanged_polls, 0)
            self.assertEqual(win._poll_timer.interval(), 60_000)
            self.assertTrue(win._event_refresh_timer.isActive())

            # 收起额度面板时自动停止轮询，展开时恢复
            win._toggle_quota_dock()
            self.assertFalse(win._poll_timer.isActive())
            self.assertFalse(win._event_refresh_timer.isActive())
            win._toggle_quota_dock()
            self.assertTrue(win._poll_timer.isActive())

            # 额度实际发生变化时应触发卡片与菜单重建
            changed = build_demo_snapshot()
            changed.is_demo = False
            changed.plan_tier = "G1-PRO-TIER"
            changed.models[0].remaining_pct = 80.0
            changed.models[0].buckets[0].remaining_pct = 80.0
            with patch.object(win, "_rebuild_tray_menu") as m_tray2:
                win._on_quota_fetched(changed)
                m_tray2.assert_called_once()
            self.assertIsNot(win.dock.all_layout.itemAt(0).widget(), first_card)
            win.close()

    def test_countdown_expiry_triggers_reset_flag(self) -> None:
        snap = build_demo_snapshot()
        snap.models[0].buckets[0].reset_countdown = "1 分钟"
        snap.models[0].buckets[0].reset_time_iso = (
            datetime.now(timezone.utc) - timedelta(seconds=5)
        ).isoformat()
        changed, just_reset = refresh_snapshot_countdowns(snap)
        self.assertTrue(changed)
        self.assertTrue(just_reset)
        self.assertEqual(snap.models[0].buckets[0].reset_countdown, "即将重置")

    def test_reimport_preserves_existing_oauth_client(self) -> None:
        from ruruka_pet.quota_api import import_local_antigravity_token

        existing_tok = {
            "access_token": "old-at",
            "refresh_token": "old-rt",
            "client_id": "keep-cid",
            "client_secret": "keep-csec",
            "expires_at": time.time() + 3600,
        }
        future_iso = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        raw_win_cred = json.dumps(
            {"access_token": "fresh-at", "refresh_token": "fresh-rt", "expiry": future_iso}
        )
        saved: list[dict[str, object]] = []
        cfg = PetConfig(quota_source="auto", enable_udp_listener=False, voice_enabled=False)
        with (
            patch("ruruka_pet.quota_api.load_saved_token", return_value=existing_tok),
            patch("ruruka_pet.quota_api._read_windows_credential", return_value=raw_win_cred),
            patch("ruruka_pet.quota_api._resolve_oauth_client", return_value=("", "")),
            patch("ruruka_pet.quota_api.save_token", side_effect=saved.append),
        ):
            res = import_local_antigravity_token(cfg)
        self.assertEqual(res["client_id"], "keep-cid")
        self.assertEqual(res["client_secret"], "keep-csec")
        self.assertEqual(res["access_token"], "fresh-at")
        self.assertEqual(len(saved), 1)

    def test_idle_roaming_and_fullscreen_guard(self) -> None:
        # 1. 纯规则判定：3 分钟未满、全屏视频/游戏、锁位置、隐藏、拖拽、打开设置均禁止漫步
        base_kw = dict(
            roam_enabled=True,
            lock_position=False,
            is_visible=True,
            is_dragging=False,
            settings_open=False,
            idle_seconds=185.0,
            idle_threshold_sec=180.0,
            fullscreen_active=False,
        )
        self.assertTrue(should_allow_roaming(**base_kw))
        self.assertFalse(should_allow_roaming(**{**base_kw, "idle_seconds": 179.9}))
        self.assertFalse(should_allow_roaming(**{**base_kw, "fullscreen_active": True}))
        self.assertFalse(should_allow_roaming(**{**base_kw, "lock_position": True}))
        self.assertFalse(should_allow_roaming(**{**base_kw, "roam_enabled": False}))
        self.assertFalse(should_allow_roaming(**{**base_kw, "is_visible": False}))
        self.assertFalse(should_allow_roaming(**{**base_kw, "settings_open": True}))

        # 2. 窗口漫步启动、移动一步与全屏/动鼠标瞬间刹车
        cfg = PetConfig(quota_source="demo", enable_udp_listener=False, voice_enabled=False, roam_enabled=True)
        with patch("ruruka_pet.ui_pet.save_config"):
            win = RurukaPetWindow(cfg)
            win.show()
            self._app.processEvents()

            # 全屏看视频或打游戏时，即使闲置 5 分钟也绝对不跑
            with (
                patch("ruruka_pet.ui_pet.get_system_idle_seconds", return_value=300.0),
                patch("ruruka_pet.ui_pet.is_fullscreen_or_game_active", return_value=True),
            ):
                win._roam_check_tick()
                self.assertFalse(win._roam_active)
                self.assertFalse(win._roam_move_timer.isActive())

            # 非全屏且闲置满 3 分钟 -> 启动桌面漫步并开始小跑移动
            with (
                patch("ruruka_pet.ui_pet.get_system_idle_seconds", return_value=200.0),
                patch("ruruka_pet.ui_pet.is_fullscreen_or_game_active", return_value=False),
            ):
                win._roam_check_tick()
                self.assertTrue(win._roam_active)
                self.assertTrue(win._roam_move_timer.isActive())
                self.assertTrue(win.canvas._roaming_running)
                start_pos = win.pos()
                win._roam_last_step -= 0.06
                win._roam_move_step()
                self.assertNotEqual(win.pos(), start_pos)

                # 用户突然动了鼠标 -> 立即刹车停稳
                with patch("ruruka_pet.ui_pet.get_system_idle_seconds", return_value=0.2):
                    win._roam_move_step()
                    self.assertFalse(win._roam_active)
                    self.assertFalse(win._roam_move_timer.isActive())
                    self.assertFalse(win.canvas._roaming_running)

            win.close()


if __name__ == "__main__":
    unittest.main()
