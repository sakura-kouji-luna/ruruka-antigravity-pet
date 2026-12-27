"""森亚露露卡日语语音引擎：自定义原声包优先 + Edge 神经日语 + Windows 离线兜底。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import json
import os
import random
import re
import subprocess
import threading
import urllib.request
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QObject, QUrl, pyqtSignal

from .config import CONFIG_DIR, PetConfig

VOICES_DIR = CONFIG_DIR / "voices"
VOICE_CACHE_DIR = CONFIG_DIR / "voice_cache"
VOICE_MANIFEST_FILE = VOICES_DIR / "manifest.json"
AUDIO_EXTS = {".wav", ".mp3", ".ogg", ".m4a", ".flac"}
VOICE_EVENTS = (
    "startup",
    "click",
    "icecream",
    "thinking",
    "celebrate",
    "alert",
    "drag_start",
    "drag_end",
    "idle",
)

EDGE_VOICES = ("ja-JP-NanamiNeural", "ja-JP-KeitaNeural")
_LAST_CUSTOM_PICK: dict[str, str] = {}

# 东山奈央（森亚露露卡 / Cure Arcana Shadow）动画原声切片与准确中/日台词、表情映射
# 键名自动忽略文件名开头的数字编号（如 01_ / 02_），同名切片放入不同事件目录均可精准匹配
BUILTIN_VOICE_SUBTITLES: dict[str, dict[str, str]] = {
    "kyou_wa_tokubetsu": {
        "ja": "いいわ。今日は特別。答えを教えてあげる。",
        "cn": "好吧，今天破例，把答案告诉你。",
        "mood": "idle",
    },
    "watashi_no_kotae": {
        "ja": "私の答え、示します！",
        "cn": "我的答案，现在展示给你看！",
        "mood": "thinking",
    },
    "ki_ni_naranai": {
        "ja": "気にならない。",
        "cn": "……我才不在意呢。",
        "mood": "idle",
    },
    "kawaii": {
        "ja": "かわいい……",
        "cn": "……好可爱。",
        "mood": "icecream",
    },
    "tomerarenai": {
        "ja": "それでは私を止められない。プリキュアになりなさい。",
        "cn": "那样可阻止不了我。成为光之美少女吧。",
        "mood": "alert",
    },
    "hitsuyou_nai": {
        "ja": "必要ない。",
        "cn": "没有必要。",
        "mood": "alert",
    },
    "arcana_shadow_intro": {
        "ja": "神秘と秘密で包み込む。キュアアルカナ・シャドウ！さあ、迷宮へ誘いましょう。",
        "cn": "以神秘与秘密笼罩一切——奥秘暗影天使！来吧，步入迷宫之中。",
        "mood": "idle",
    },
    "saa_hajimemashouka": {
        "ja": "さあ、始めましょうか。",
        "cn": "那么，开始吧。",
        "mood": "thinking",
    },
    "nazo_no_answer": {
        "ja": "謎は難しいほど解きがいがある。これが私のアンサー！",
        "cn": "谜题越棘手就越有解开的价值。这就是我的答案！",
        "mood": "thinking",
    },
    "arcana_white": {
        "ja": "真実を照らす白き光！名探偵、キュアアルカナ！",
        "cn": "照亮真相的纯白之光！名侦探，奥秘天使！",
        "mood": "icecream",
    },
    "suki_ni_shite": {
        "ja": "好きにして。",
        "cn": "随你的便。",
        "mood": "idle",
    },
    "kaerimashou": {
        "ja": "帰りましょう。",
        "cn": "我们回去吧。",
        "mood": "idle",
    },
    "diff_era_precure": {
        "ja": "違う時代から来たプリキュア……？",
        "cn": "从不同时代而来的光之美少女……？",
        "mood": "thinking",
    },
}


@dataclass
class VoiceClipSelection:
    path: Path
    cn_text: str = ""
    ja_text: str = ""
    mood: str = ""

_POWERSHELL_TTS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$text = $env:RURUKA_TTS_TEXT
$speaker = $env:RURUKA_TTS_SPEAKER
$rate = [int]$env:RURUKA_TTS_RATE
$out = $env:RURUKA_TTS_OUT

$done = $false
if ($speaker -notmatch 'Desktop') {
    try {
        Add-Type -AssemblyName System.Runtime.WindowsRuntime
        $null = [Windows.Media.SpeechSynthesis.SpeechSynthesizer, Windows.Media.SpeechSynthesis, ContentType=WindowsRuntime]
        $synth = New-Object Windows.Media.SpeechSynthesis.SpeechSynthesizer
        $all = [Windows.Media.SpeechSynthesis.SpeechSynthesizer]::AllVoices | Where-Object { $_.Language -like 'ja*' }
        $target = $null
        if ($speaker) {
            $target = $all | Where-Object { $_.DisplayName -eq $speaker -or $_.DisplayName -like "*$speaker*" } | Select-Object -First 1
        }
        if (-not $target) {
            $target = $all | Where-Object { $_.DisplayName -like '*Ayumi*' } | Select-Object -First 1
        }
        if (-not $target) {
            $target = $all | Where-Object { $_.Gender -eq 'Female' } | Select-Object -First 1
        }
        if ($target) {
            $synth.Voice = $target
            $synth.Options.SpeakingRate = [Math]::Max(0.7, [Math]::Min(1.5, 1.0 + ($rate / 100.0)))
            $asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
                $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.IsGenericMethod
            })[0]
            $op = $synth.SynthesizeTextToStreamAsync($text)
            $task = $asTask.MakeGenericMethod([Windows.Media.SpeechSynthesis.SpeechSynthesisStream]).Invoke($null, @($op))
            $stream = $task.GetAwaiter().GetResult()
            $netStream = [System.IO.WindowsRuntimeStreamExtensions]::AsStreamForRead($stream)
            $tmp = "$out.tmp"
            $fs = [System.IO.File]::Create($tmp)
            $netStream.CopyTo($fs)
            $fs.Dispose(); $netStream.Dispose(); $stream.Dispose(); $synth.Dispose()
            Move-Item -Path $tmp -Destination $out -Force
            $done = $true
        }
    } catch {
        $done = $false
    }
}

if (-not $done) {
    Add-Type -AssemblyName System.Speech
    $s = New-Object System.Speech.Synthesis.SpeechSynthesizer
    try {
        $s.SelectVoice('Microsoft Haruka Desktop')
    } catch {
        $jaVoice = $s.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Culture.Name -like 'ja*' } | Select-Object -First 1
        if ($jaVoice) { $s.SelectVoice($jaVoice.VoiceInfo.Name) }
    }
    $s.Rate = [Math]::Max(-5, [Math]::Min(5, [int][Math]::Round($rate / 10.0)))
    $tmp = "$out.tmp"
    $s.SetOutputToWaveFile($tmp)
    $s.Speak($text)
    $s.Dispose()
    Move-Item -Path $tmp -Destination $out -Force
}
"""


def ensure_voice_dirs() -> Path:
    """确保自定义原声包目录与各事件子目录存在，并写入说明文件。"""
    VOICES_DIR.mkdir(parents=True, exist_ok=True)
    VOICE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    for ev in VOICE_EVENTS:
        (VOICES_DIR / ev).mkdir(parents=True, exist_ok=True)

    readme = VOICES_DIR / "README_语音包放置说明.txt"
    if not readme.exists():
        readme.write_text(
            "森亚露露卡自定义日语原声包说明\n"
            "================================\n"
            "将截取好的露露卡 / 东山奈央原声音频（.wav / .mp3 / .ogg / .m4a / .flac）\n"
            "放到对应事件的子目录中，桌宠触发对应动作时会优先随机播放原声：\n\n"
            "  startup/     启动桌宠问候\n"
            "  click/       左键单击桌宠\n"
            "  icecream/    双击投喂冰淇淋\n"
            "  thinking/    Agent 思考推理（Hook 联动）\n"
            "  celebrate/   任务完成庆祝（Hook 联动）\n"
            "  alert/       低额度 / 耗尽警告\n"
            "  drag_start/  开始拖拽\n"
            "  drag_end/    拖拽落地\n"
            "  idle/        空闲随机台词\n\n"
            "可在同目录 manifest.json 中为任意切片配置对应的中/日字幕与表情。\n",
            encoding="utf-8",
        )
    ensure_voice_manifest(VOICES_DIR)
    return VOICES_DIR


def _normalize_clip_key(stem: str) -> str:
    """去掉文件名前导数字序号（如 01_ / 02-），用于跨目录复用字幕映射。"""
    return re.sub(r"^\d+[_\-\s]+", "", stem.strip().lower())


def ensure_voice_manifest(voices_dir: Path = VOICES_DIR) -> Path:
    """确保原声字幕映射文件 manifest.json 存在（不覆盖用户已有自定义内容）。"""
    manifest_path = voices_dir / "manifest.json"
    if not manifest_path.exists():
        try:
            voices_dir.mkdir(parents=True, exist_ok=True)
            manifest_path.write_text(
                json.dumps(BUILTIN_VOICE_SUBTITLES, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass
    return manifest_path


def load_voice_manifest(voices_dir: Path = VOICES_DIR) -> dict[str, dict[str, str]]:
    """加载内置 + 用户自定义的原声字幕映射（用户 manifest.json 优先）。"""
    merged: dict[str, dict[str, str]] = {
        k.lower(): dict(v) for k, v in BUILTIN_VOICE_SUBTITLES.items()
    }
    manifest_path = voices_dir / "manifest.json"
    if manifest_path.exists():
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if isinstance(v, dict):
                        merged[str(k).strip().lower().replace("\\", "/")] = {
                            "cn": str(v.get("cn", "")).strip(),
                            "ja": str(v.get("ja", "")).strip(),
                            "mood": str(v.get("mood", "")).strip(),
                        }
        except Exception:
            pass
    return merged


def lookup_voice_subtitle(
    audio_path: Path,
    voices_dir: Path = VOICES_DIR,
) -> dict[str, str] | None:
    """按相对路径 -> 文件名 -> stem -> 去编号 stem 的顺序查找原声对应字幕。"""
    manifest = load_voice_manifest(voices_dir)
    keys: list[str] = []
    try:
        rel = audio_path.resolve().relative_to(voices_dir.resolve()).as_posix().lower()
        keys.append(rel)
    except Exception:
        pass
    keys.append(audio_path.name.lower())
    keys.append(audio_path.stem.lower())
    norm = _normalize_clip_key(audio_path.stem)
    if norm and norm not in keys:
        keys.append(norm)

    for key in keys:
        entry = manifest.get(key)
        if entry and (entry.get("cn") or entry.get("ja")):
            return entry
    return None


def pick_custom_voice_clip(
    event: str,
    voices_dir: Path = VOICES_DIR,
    fallback_any: bool = False,
) -> VoiceClipSelection | None:
    """随机抽取事件对应的本地原声切片，并附带精准匹配的中/日台词与表情。"""
    audio_path = find_custom_voice_file(event, voices_dir=voices_dir, fallback_any=fallback_any)
    if audio_path is None:
        return None
    sub = lookup_voice_subtitle(audio_path, voices_dir=voices_dir) or {}
    return VoiceClipSelection(
        path=audio_path,
        cn_text=sub.get("cn", ""),
        ja_text=sub.get("ja", ""),
        mood=sub.get("mood", ""),
    )


def find_custom_voice_file(
    event: str,
    voices_dir: Path = VOICES_DIR,
    fallback_any: bool = False,
) -> Path | None:
    """按事件查找本地自定义语音包音频文件；若有多条则尽量不连续重复。"""
    if not voices_dir.exists():
        return None
    candidates: list[Path] = []
    ev_dir = voices_dir / event
    if ev_dir.is_dir():
        candidates.extend(
            sorted(p for p in ev_dir.iterdir() if p.is_file() and p.suffix.lower() in AUDIO_EXTS)
        )
    if not candidates:
        candidates.extend(
            sorted(
                p
                for p in voices_dir.iterdir()
                if p.is_file() and p.suffix.lower() in AUDIO_EXTS and p.stem.lower().startswith(event.lower())
            )
        )
    if not candidates and fallback_any:
        candidates.extend(
            sorted(
                p
                for p in voices_dir.rglob("*")
                if p.is_file() and p.suffix.lower() in AUDIO_EXTS
            )
        )
    if not candidates:
        return None
    if len(candidates) > 1:
        last = _LAST_CUSTOM_PICK.get(event)
        filtered = [p for p in candidates if str(p) != last]
        if filtered:
            candidates = filtered
    chosen = random.choice(candidates)
    _LAST_CUSTOM_PICK[event] = str(chosen)
    return chosen


def resolve_proxy(cfg: PetConfig) -> str | None:
    """解析 Edge-TTS 使用的代理地址。"""
    explicit = (cfg.proxy_url or "").strip()
    if explicit:
        return explicit
    if not cfg.use_system_proxy:
        return None
    proxies = urllib.request.getproxies()
    return proxies.get("https") or proxies.get("http") or None


def _cache_key(prefix: str, text: str, speaker: str, rate: int, pitch: int) -> str:
    raw = f"{prefix}|{speaker}|{rate}|{pitch}|{text}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def synthesize_edge_tts(
    text: str,
    speaker: str,
    rate: int,
    pitch: int,
    proxy: str | None,
    cache_dir: Path = VOICE_CACHE_DIR,
) -> Path | None:
    """使用 Edge-TTS 合成日语神经语音并缓存到本地 mp3。"""
    if not text.strip():
        return None
    try:
        import edge_tts
    except Exception:
        return None

    edge_voice = speaker if speaker in EDGE_VOICES else "ja-JP-NanamiNeural"
    rate_clamped = max(-30, min(30, int(rate)))
    pitch_clamped = max(-20, min(20, int(pitch)))
    cache_dir.mkdir(parents=True, exist_ok=True)
    key = _cache_key("edge", text, edge_voice, rate_clamped, pitch_clamped)
    out_path = cache_dir / f"{key}.mp3"
    if out_path.exists() and out_path.stat().st_size > 128:
        return out_path

    tmp_path = out_path.with_suffix(".mp3.tmp")

    async def _run() -> None:
        comm = edge_tts.Communicate(
            text=text,
            voice=edge_voice,
            rate=f"{rate_clamped:+d}%",
            pitch=f"{pitch_clamped:+d}Hz",
            proxy=proxy,
        )
        await comm.save(str(tmp_path))

    try:
        asyncio.run(_run())
        if tmp_path.exists() and tmp_path.stat().st_size > 128:
            tmp_path.replace(out_path)
            return out_path
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
    return None


def synthesize_windows_tts(
    text: str,
    speaker: str,
    rate: int,
    cache_dir: Path = VOICE_CACHE_DIR,
) -> Path | None:
    """使用 Windows 内置日语 TTS（Ayumi / Haruka）离线合成 wav 并缓存。"""
    if os.name != "nt" or not text.strip():
        return None

    win_speaker = speaker if speaker.startswith("Microsoft ") else "Microsoft Ayumi"
    rate_clamped = max(-30, min(30, int(rate)))
    cache_dir.mkdir(parents=True, exist_ok=True)
    key = _cache_key("win", text, win_speaker, rate_clamped, 0)
    out_path = cache_dir / f"{key}.wav"
    if out_path.exists() and out_path.stat().st_size > 256:
        return out_path

    env = os.environ.copy()
    env["RURUKA_TTS_TEXT"] = text
    env["RURUKA_TTS_SPEAKER"] = win_speaker
    env["RURUKA_TTS_RATE"] = str(rate_clamped)
    env["RURUKA_TTS_OUT"] = str(out_path)

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", _POWERSHELL_TTS_SCRIPT],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=creationflags,
        )
        if proc.returncode == 0 and out_path.exists() and out_path.stat().st_size > 256:
            return out_path
    except Exception:
        pass
    return None


def resolve_voice_audio(cfg: PetConfig, ja_text: str, event: str) -> Path | None:
    """按配置策略解析应播放的音频文件路径（自定义原声 -> Edge -> Windows 离线）。"""
    engine = (cfg.voice_engine or "auto").lower()
    ensure_voice_dirs()

    if engine in ("auto", "custom"):
        custom = find_custom_voice_file(event)
        if custom is not None:
            return custom
        if engine == "custom":
            return None

    if not ja_text.strip():
        return None

    if engine in ("auto", "edge"):
        mp3 = synthesize_edge_tts(
            text=ja_text,
            speaker=cfg.voice_speaker,
            rate=cfg.voice_rate,
            pitch=cfg.voice_pitch,
            proxy=resolve_proxy(cfg),
        )
        if mp3 is not None:
            return mp3

    if engine in ("auto", "edge", "windows"):
        return synthesize_windows_tts(
            text=ja_text,
            speaker=cfg.voice_speaker,
            rate=cfg.voice_rate,
        )
    return None


def open_voices_folder() -> Path:
    """创建并在资源管理器中打开自定义语音包文件夹。"""
    path = ensure_voice_dirs()
    if os.name == "nt":
        try:
            os.startfile(str(path))  # type: ignore[attr-defined]
        except Exception:
            pass
    return path


class RurukaVoicePlayer(QObject):
    """非阻塞日语语音播放器（后台合成/检索，Qt 主线程安全播放）。"""

    _audio_ready = pyqtSignal(int, str)

    def __init__(self, cfg: PetConfig, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.cfg = cfg
        self._lock = threading.Lock()
        self._seq = 0
        self._player: Any = None
        self._audio_output: Any = None
        self._init_qt_audio()
        self._audio_ready.connect(self._play_on_main_thread)
        ensure_voice_dirs()

    def _init_qt_audio(self) -> None:
        try:
            from PyQt6.QtMultimedia import QAudioOutput, QMediaPlayer

            self._audio_output = QAudioOutput(self)
            self._player = QMediaPlayer(self)
            self._player.setAudioOutput(self._audio_output)
            self.apply_config(self.cfg)
        except Exception:
            self._player = None
            self._audio_output = None

    def apply_config(self, cfg: PetConfig) -> None:
        self.cfg = cfg
        if self._audio_output is not None:
            vol = max(0.0, min(1.0, float(cfg.voice_volume) / 100.0))
            self._audio_output.setVolume(vol)

    def stop(self) -> None:
        with self._lock:
            self._seq += 1
        if self._player is not None:
            try:
                self._player.stop()
            except Exception:
                pass

    def play_file(self, file_path: Path | str, force: bool = False) -> None:
        """直接播放指定的本地音频文件（用于台词与原声切片一一对应）。"""
        if not force and not self.cfg.voice_enabled:
            return
        p = Path(file_path)
        if not p.exists():
            return
        with self._lock:
            self._seq += 1
            req_id = self._seq
        self._audio_ready.emit(req_id, str(p))

    def speak(self, ja_text: str, event: str = "idle", force: bool = False) -> None:
        """异步触发日语语音播报；高频触发时自动取消过时请求。"""
        if not force and not self.cfg.voice_enabled:
            return
        if not force and event == "idle" and not self.cfg.voice_idle_enabled:
            return
        if not ja_text.strip() and not force and find_custom_voice_file(event) is None:
            return

        with self._lock:
            self._seq += 1
            req_id = self._seq
            cfg_snapshot = PetConfig(**self.cfg.__dict__)

        def _worker() -> None:
            with self._lock:
                if req_id != self._seq:
                    return
            audio_path = resolve_voice_audio(cfg_snapshot, ja_text, event)
            if audio_path is None:
                return
            with self._lock:
                if req_id != self._seq:
                    return
            self._audio_ready.emit(req_id, str(audio_path))

        threading.Thread(target=_worker, daemon=True).start()

    def _play_on_main_thread(self, req_id: int, file_path: str) -> None:
        with self._lock:
            if req_id != self._seq:
                return
        if self._player is None:
            return
        try:
            if self._audio_output is not None:
                vol = max(0.0, min(1.0, float(self.cfg.voice_volume) / 100.0))
                self._audio_output.setVolume(vol)
            self._player.stop()
            self._player.setSource(QUrl.fromLocalFile(file_path))
            self._player.play()
        except Exception:
            pass
