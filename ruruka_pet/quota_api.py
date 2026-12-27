"""Antigravity 模型额度获取引擎（参考 AntigravityQuotaWatcher 与 CodePet 开源实现）。

支持：
1. Google OAuth 2.0 PKCE 登录（官方 Cloud Code API，无需依赖本机 IDE 进程）
2. 一键导入本机 Antigravity CLI / IDE 已登录凭据（用户主动触发或自动模式）
3. 演示模式回退（未登录时提供完整可交互界面预览）
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import http.server
import json
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
import urllib.parse
import webbrowser
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from requests.adapters import HTTPAdapter

from .config import CONFIG_DIR, QUOTA_CACHE_FILE, TOKEN_FILE, PetConfig

OAUTH_CLIENT_FILE = CONFIG_DIR / "oauth_client.json"
GOOGLE_AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
ACCOUNT_META_TTL_SEC = 24 * 3600
CACHE_WRITE_MIN_INTERVAL_SEC = 300
GOOGLE_SCOPES = " ".join(
    [
        "https://www.googleapis.com/auth/cloud-platform",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/userinfo.profile",
        "https://www.googleapis.com/auth/cclog",
        "https://www.googleapis.com/auth/experimentsandconfigs",
    ]
)

CLOUD_CODE_BASES = [
    "https://daily-cloudcode-pa.googleapis.com",
    "https://cloudcode-pa.googleapis.com",
]

_HTTP_SESSION_LOCK = threading.Lock()
_HTTP_SESSION: requests.Session | None = None
_HTTP_SESSION_PROXY_KEY: tuple[str, bool] | None = None
_LAST_CACHE_SIG: tuple[Any, ...] | None = None
_LAST_CACHE_WRITE_AT: float = 0.0
_LAST_CACHE_PATH: Path | None = None


def reset_http_session() -> None:
    """关闭并重置全局 HTTP Keep-Alive 连接池（切换代理或登出时调用）。"""
    global _HTTP_SESSION, _HTTP_SESSION_PROXY_KEY
    with _HTTP_SESSION_LOCK:
        if _HTTP_SESSION is not None:
            try:
                _HTTP_SESSION.close()
            except Exception:
                pass
            _HTTP_SESSION = None
        _HTTP_SESSION_PROXY_KEY = None


def get_http_session(cfg: PetConfig | None = None) -> requests.Session:
    """获取复用的全局 requests.Session（启用 HTTP Keep-Alive 连接复用）。"""
    global _HTTP_SESSION, _HTTP_SESSION_PROXY_KEY
    proxy_key = (
        (cfg.proxy_url.strip(), bool(cfg.use_system_proxy))
        if cfg is not None
        else ("", True)
    )
    with _HTTP_SESSION_LOCK:
        if _HTTP_SESSION is None or _HTTP_SESSION_PROXY_KEY != proxy_key:
            if _HTTP_SESSION is not None:
                try:
                    _HTTP_SESSION.close()
                except Exception:
                    pass
            sess = requests.Session()
            adapter = HTTPAdapter(pool_connections=4, pool_maxsize=4)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            sess.headers.update({"Connection": "keep-alive"})
            _HTTP_SESSION = sess
            _HTTP_SESSION_PROXY_KEY = proxy_key
        return _HTTP_SESSION


def _http_post(url: str, cfg: PetConfig, **kwargs: Any) -> requests.Response:
    """统一 POST 入口：默认复用全局 Keep-Alive Session，兼顾代理配置。"""
    kwargs.setdefault("proxies", _build_proxies(cfg))
    return get_http_session(cfg).post(url, **kwargs)


def _resolve_oauth_client(token_data: dict[str, Any] | None = None) -> tuple[str, str]:
    """按 token -> 环境变量 -> ~/.ruruka_pet/oauth_client.json 顺序解析 OAuth 客户端凭据。"""
    cid = str((token_data or {}).get("client_id") or "").strip()
    csec = str((token_data or {}).get("client_secret") or "").strip()

    if not cid:
        cid = os.environ.get("ANTIGRAVITY_OAUTH_CLIENT_ID", "").strip()
    if not csec:
        csec = os.environ.get("ANTIGRAVITY_OAUTH_CLIENT_SECRET", "").strip()

    if (not cid or not csec) and OAUTH_CLIENT_FILE.exists():
        try:
            raw = json.loads(OAUTH_CLIENT_FILE.read_text(encoding="utf-8"))
            if not cid:
                cid = str(raw.get("client_id") or "").strip()
            if not csec:
                csec = str(raw.get("client_secret") or "").strip()
        except Exception:
            pass

    return cid, csec


@dataclass
class QuotaBucket:
    bucket_id: str
    window: str  # "weekly" | "5h" | "other"
    label: str
    remaining_pct: float  # 0.0 ~ 100.0
    reset_time_iso: str
    reset_countdown: str
    is_exhausted: bool


@dataclass
class ModelQuota:
    model_id: str
    display_name: str
    pool: str
    remaining_pct: float  # 0.0 ~ 100.0（取组内最低剩余百分比）
    reset_time_iso: str
    reset_countdown: str
    is_exhausted: bool
    buckets: list[QuotaBucket] = field(default_factory=list)
    description: str = ""


@dataclass
class QuotaSnapshot:
    source_name: str
    account_email: str = ""
    plan_tier: str = ""
    models: list[ModelQuota] = field(default_factory=list)
    fetched_at: float = field(default_factory=time.time)
    is_demo: bool = False
    is_cached: bool = False
    is_offline: bool = False
    error_message: str = ""
    error_detail: str = ""


def snapshot_signature(snapshot: QuotaSnapshot) -> tuple[Any, ...]:
    """计算额度快照的数据指纹（用于判断是否发生实质变动，忽略时间戳）。"""
    return (
        bool(snapshot.is_demo),
        bool(snapshot.is_offline),
        snapshot.plan_tier,
        tuple(
            (
                m.model_id,
                m.display_name,
                round(m.remaining_pct, 1),
                m.reset_time_iso,
                tuple(
                    (b.bucket_id, b.label, round(b.remaining_pct, 1), b.reset_time_iso)
                    for b in m.buckets
                ),
            )
            for m in snapshot.models
        ),
    )


def refresh_snapshot_countdowns(snapshot: QuotaSnapshot) -> tuple[bool, bool]:
    """根据已保存的 reset_time_iso 在本地实时重算倒计时，无需联网。

    返回 (changed, just_reset)：
    - changed: 是否有任意倒计时文案发生变化
    - just_reset: 是否有桶刚从倒计时状态跨过零点变为“即将重置”
    """
    changed = False
    just_reset = False
    for m in snapshot.models:
        if m.buckets:
            for b in m.buckets:
                if b.reset_time_iso:
                    old = b.reset_countdown
                    new = format_countdown(b.reset_time_iso)
                    if new != old:
                        b.reset_countdown = new
                        changed = True
                        if new == "即将重置" and old not in ("", "未知", "即将重置"):
                            just_reset = True
            primary = min(m.buckets, key=lambda x: x.remaining_pct)
            if primary.reset_time_iso and m.reset_countdown != primary.reset_countdown:
                m.reset_countdown = primary.reset_countdown
                changed = True
        elif m.reset_time_iso:
            old = m.reset_countdown
            new = format_countdown(m.reset_time_iso)
            if new != old:
                m.reset_countdown = new
                changed = True
                if new == "即将重置" and old not in ("", "未知", "即将重置"):
                    just_reset = True
    return changed, just_reset


def save_quota_cache(
    snapshot: QuotaSnapshot,
    cache_file: Path = QUOTA_CACHE_FILE,
    force: bool = False,
) -> bool:
    """将最近一次真实同步的额度快照持久化到本地，供断网时优雅展示。

    若额度内容与上次落盘完全相同且距上次写入不足 5 分钟，则跳过重复写盘以减少磁盘开销。
    """
    global _LAST_CACHE_SIG, _LAST_CACHE_WRITE_AT, _LAST_CACHE_PATH
    if snapshot.is_demo or not snapshot.models:
        return False
    sig = snapshot_signature(snapshot)
    now = time.monotonic()
    if (
        not force
        and cache_file == _LAST_CACHE_PATH
        and cache_file.exists()
        and sig == _LAST_CACHE_SIG
        and (now - _LAST_CACHE_WRITE_AT) < CACHE_WRITE_MIN_INTERVAL_SEC
    ):
        return False
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "source_name": snapshot.source_name,
            "account_email": snapshot.account_email,
            "plan_tier": snapshot.plan_tier,
            "fetched_at": snapshot.fetched_at,
            "models": [
                {
                    "model_id": m.model_id,
                    "display_name": m.display_name,
                    "pool": m.pool,
                    "remaining_pct": m.remaining_pct,
                    "reset_time_iso": m.reset_time_iso,
                    "reset_countdown": m.reset_countdown,
                    "is_exhausted": m.is_exhausted,
                    "description": m.description,
                    "buckets": [
                        {
                            "bucket_id": b.bucket_id,
                            "window": b.window,
                            "label": b.label,
                            "remaining_pct": b.remaining_pct,
                            "reset_time_iso": b.reset_time_iso,
                            "reset_countdown": b.reset_countdown,
                            "is_exhausted": b.is_exhausted,
                        }
                        for b in m.buckets
                    ],
                }
                for m in snapshot.models
            ],
        }
        tmp = cache_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(cache_file)
        _LAST_CACHE_SIG = sig
        _LAST_CACHE_WRITE_AT = now
        _LAST_CACHE_PATH = cache_file
        return True
    except Exception:
        return False


def load_quota_cache(cache_file: Path = QUOTA_CACHE_FILE) -> QuotaSnapshot | None:
    """读取上次真实同步的额度缓存，并自动更新本地重置倒计时。"""
    if not cache_file.exists():
        return None
    try:
        raw = json.loads(cache_file.read_text(encoding="utf-8"))
        models: list[ModelQuota] = []
        for m in raw.get("models") or []:
            buckets = [
                QuotaBucket(
                    bucket_id=str(b.get("bucket_id", "")),
                    window=str(b.get("window", "other")),
                    label=str(b.get("label", "当前限额")),
                    remaining_pct=float(b.get("remaining_pct", 0.0)),
                    reset_time_iso=str(b.get("reset_time_iso", "")),
                    reset_countdown=str(b.get("reset_countdown", "未知")),
                    is_exhausted=bool(b.get("is_exhausted", False)),
                )
                for b in (m.get("buckets") or [])
            ]
            models.append(
                ModelQuota(
                    model_id=str(m.get("model_id", "")),
                    display_name=str(m.get("display_name", "")),
                    pool=str(m.get("pool", "")),
                    remaining_pct=float(m.get("remaining_pct", 0.0)),
                    reset_time_iso=str(m.get("reset_time_iso", "")),
                    reset_countdown=str(m.get("reset_countdown", "未知")),
                    is_exhausted=bool(m.get("is_exhausted", False)),
                    buckets=buckets,
                    description=str(m.get("description", "")),
                )
            )
        if not models:
            return None
        snap = QuotaSnapshot(
            source_name=str(raw.get("source_name", "本地缓存")),
            account_email=str(raw.get("account_email", "")),
            plan_tier=str(raw.get("plan_tier", "")),
            models=models,
            fetched_at=float(raw.get("fetched_at", time.time())),
            is_demo=False,
            is_cached=True,
            is_offline=True,
        )
        refresh_snapshot_countdowns(snap)
        return snap
    except Exception:
        return None


def summarize_network_error(raw_err: str) -> tuple[str, str]:
    """将冗长的 requests/HTTP 底层异常归类为简短中文状态，避免撑爆桌宠底栏。"""
    detail = str(raw_err or "").strip()
    low = detail.lower()
    if "未配置 oauth" in low or "oauth_client.json" in low:
        return "缺少 OAuth 配置", detail
    if "proxyerror" in low or "unable to connect to proxy" in low or "cannot connect to proxy" in low:
        return "代理未连接", detail
    if any(k in low for k in ("timed out", "timeout", "readtimeout", "connecttimeout")):
        return "网络超时", detail
    if any(
        k in low
        for k in (
            "connectionerror",
            "newconnectionerror",
            "nameresolutionerror",
            "getaddrinfo",
            "failed to resolve",
            "max retries exceeded",
            "network is unreachable",
            "connection aborted",
            "connection reset",
            "winerror 10051",
            "winerror 10060",
            "winerror 10061",
            "winerror 11001",
            "sslerror",
            "eof occurred in violation of protocol",
        )
    ):
        return "未联网", detail
    if "http 401" in low or "http 403" in low or "invalid_grant" in low or "refresh_token" in low:
        return "登录已过期", detail
    if "http 429" in low:
        return "请求过频", detail
    if re.search(r"http 5\d\d", low):
        return "服务暂不可用", detail
    return "暂无法连接", detail


def _build_proxies(cfg: PetConfig) -> dict[str, str] | None:
    if cfg.proxy_url.strip():
        p = cfg.proxy_url.strip()
        return {"http": p, "https": p}
    if not cfg.use_system_proxy:
        return {"http": "", "https": ""}
    return None  # requests 默认读取环境代理和 Windows 系统代理


def format_countdown(reset_iso: str) -> str:
    if not reset_iso:
        return "未知"
    try:
        iso_clean = reset_iso.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso_clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta_sec = int((dt - datetime.now(timezone.utc)).total_seconds())
        if delta_sec <= 0:
            return "即将重置"
        days, rem = divmod(delta_sec, 86400)
        hours, rem = divmod(rem, 3600)
        minutes, _ = divmod(rem, 60)
        if days > 0:
            return f"{days} 天 {hours} 小时"
        if hours > 0:
            return f"{hours} 小时 {minutes} 分"
        return f"{max(1, minutes)} 分钟"
    except Exception:
        return "未知"


def infer_pool(model_id: str, display_name: str) -> str:
    text = f"{model_id} {display_name}".lower()
    if "claude" in text or "sonnet" in text or "opus" in text or "haiku" in text:
        return "Claude"
    if "gpt" in text or "o1" in text or "o3" in text or "codex" in text:
        return "GPT"
    if "gemini" in text:
        if "flash" in text:
            return "Gemini Flash"
        return "Gemini Pro"
    return "Other"


def format_display_name(model_id: str, raw_display_name: str | None = None) -> str:
    if raw_display_name and raw_display_name.strip():
        return raw_display_name.strip()
    name = model_id
    replacements = {
        "gemini-": "Gemini ",
        "claude-": "Claude ",
        "gpt-": "GPT-",
        "-thinking": " (Thinking)",
        "-high": " (High)",
        "-low": " (Low)",
    }
    for old, new in replacements.items():
        name = name.replace(old, new)
    return " ".join(w.capitalize() if w.islower() else w for w in name.split("-"))


def _is_supported_model(model_id: str, info: dict[str, Any]) -> bool:
    if info.get("isInternal"):
        return False
    lower = model_id.lower()
    if not re.search(r"gemini|claude|gpt", lower):
        return False
    # 过滤过于陈旧的 Gemini 1.x / 2.0 模型，保留 2.5+ 或无明确小版本号的新一代模型
    m = re.search(r"gemini-(\d+(?:\.\d+)?)", lower)
    if m:
        try:
            if float(m.group(1)) < 2.5:
                return False
        except ValueError:
            pass
    return "quotaInfo" in info or "quota_info" in info


# ---------------------------------------------------------------------------
# Token 存储与刷新
# ---------------------------------------------------------------------------


def load_saved_token() -> dict[str, Any] | None:
    if not TOKEN_FILE.exists():
        return None
    try:
        data = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
        if data.get("refresh_token") or data.get("access_token"):
            return data
    except Exception:
        pass
    return None


def save_token(token_data: dict[str, Any]) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = TOKEN_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(token_data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(TOKEN_FILE)


def clear_saved_token() -> None:
    if TOKEN_FILE.exists():
        TOKEN_FILE.unlink()
    reset_http_session()


def refresh_access_token(token_data: dict[str, Any], cfg: PetConfig) -> dict[str, Any]:
    refresh_token = token_data.get("refresh_token")
    if not refresh_token:
        raise RuntimeError("缺少 refresh_token，请重新登录 Google 账号。")

    client_id, client_secret = _resolve_oauth_client(token_data)
    if not client_id or not client_secret:
        raise RuntimeError(
            "未配置 OAuth 客户端凭据，请设置环境变量 ANTIGRAVITY_OAUTH_CLIENT_ID / "
            "ANTIGRAVITY_OAUTH_CLIENT_SECRET 或在 ~/.ruruka_pet/oauth_client.json 中填写。"
        )

    resp = _http_post(
        GOOGLE_TOKEN_ENDPOINT,
        cfg,
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=(5, 10),
    )
    if resp.status_code != 200:
        raise RuntimeError(f"刷新 Token 失败 (HTTP {resp.status_code}): {resp.text[:200]}")

    payload = resp.json()
    updated = {
        **token_data,
        "access_token": payload["access_token"],
        "expires_at": time.time() + int(payload.get("expires_in", 3600)),
        "token_type": payload.get("token_type", "Bearer"),
    }
    if payload.get("refresh_token"):
        updated["refresh_token"] = payload["refresh_token"]
    save_token(updated)
    return updated


def get_valid_access_token(cfg: PetConfig) -> dict[str, Any]:
    token_data = load_saved_token()
    if not token_data:
        raise RuntimeError("尚未登录 Google 账号")
    expires_at = float(token_data.get("expires_at", 0))
    if not token_data.get("access_token") or expires_at <= time.time() + 90:
        token_data = refresh_access_token(token_data, cfg)
    return token_data


# ---------------------------------------------------------------------------
# Google OAuth 2.0 浏览器 PKCE 登录
# ---------------------------------------------------------------------------


def run_google_oauth_login(cfg: PetConfig, timeout_sec: int = 180) -> dict[str, Any]:
    """打开系统浏览器执行 Google OAuth PKCE 登录，返回并保存 Token。"""
    client_id, client_secret = _resolve_oauth_client()
    if not client_id or not client_secret:
        raise RuntimeError(
            "未配置 OAuth 客户端凭据，请先设置环境变量 ANTIGRAVITY_OAUTH_CLIENT_ID / "
            "ANTIGRAVITY_OAUTH_CLIENT_SECRET 或创建 ~/.ruruka_pet/oauth_client.json。"
        )

    code_verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).decode("ascii").rstrip("=")
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    state = secrets.token_urlsafe(24)

    result_box: dict[str, str | None] = {"code": None, "error": None}
    done_event = threading.Event()

    class CallbackHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            qs = urllib.parse.parse_qs(parsed.query)
            if qs.get("state", [None])[0] != state:
                result_box["error"] = "OAuth state 校验失败"
            elif "error" in qs:
                result_box["error"] = qs["error"][0]
            elif "code" in qs:
                result_box["code"] = qs["code"][0]
            else:
                result_box["error"] = "未收到授权码"

            html = (
                "<!doctype html><html><meta charset='utf-8'>"
                "<body style='background:#141024;color:#f5ebff;font-family:sans-serif;"
                "display:flex;align-items:center;justify-content:center;height:100vh;'>"
                "<div style='text-align:center;border:1px solid #8b5cf6;padding:32px;border-radius:16px;'>"
                "<h2>✨ 森亚露露卡已收到授权</h2>"
                "<p>可以关闭此网页并回到桌面宠物了。</p>"
                "</div></body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            done_event.set()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), CallbackHandler)
    port = server.server_address[1]
    redirect_uri = f"http://127.0.0.1:{port}/callback"

    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    try:
        params = urllib.parse.urlencode(
            {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": GOOGLE_SCOPES,
                "state": state,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
                "access_type": "offline",
                "prompt": "consent",
            }
        )
        webbrowser.open(f"{GOOGLE_AUTH_ENDPOINT}?{params}")

        if not done_event.wait(timeout_sec):
            raise TimeoutError("Google 登录超时，请重试。")
        if result_box["error"]:
            raise RuntimeError(f"授权失败: {result_box['error']}")
        code = result_box["code"]
        if not code:
            raise RuntimeError("未获取到授权码")

        resp = requests.post(
            GOOGLE_TOKEN_ENDPOINT,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "code": code,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
                "code_verifier": code_verifier,
            },
            proxies=_build_proxies(cfg),
            timeout=15,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"换取 Token 失败: HTTP {resp.status_code} {resp.text[:200]}")

        payload = resp.json()
        token_data = {
            "access_token": payload["access_token"],
            "refresh_token": payload.get("refresh_token", ""),
            "expires_at": time.time() + int(payload.get("expires_in", 3600)),
            "token_type": payload.get("token_type", "Bearer"),
            "client_id": client_id,
            "client_secret": client_secret,
            "source": "google_oauth",
        }
        save_token(token_data)
        return token_data
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# 本机 Antigravity 凭证一键导入（参考 AntigravityQuotaWatcher & CodePet）
# ---------------------------------------------------------------------------


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while pos < len(buf):
        b = buf[pos]
        result |= (b & 0x7F) << shift
        pos += 1
        if (b & 0x80) == 0 or shift > 63:
            break
        shift += 7
    return result, pos


def _find_protobuf_field(buf: bytes, target_field: int) -> bytes | None:
    pos = 0
    while pos < len(buf):
        tag, pos = _read_varint(buf, pos)
        if pos > len(buf):
            break
        wire_type = tag & 0x07
        field_num = tag >> 3
        if wire_type == 2:
            length, pos = _read_varint(buf, pos)
            if field_num == target_field:
                return buf[pos : pos + length]
            pos += length
        elif wire_type == 0:
            _, pos = _read_varint(buf, pos)
        elif wire_type == 1:
            pos += 8
        elif wire_type == 5:
            pos += 4
        else:
            break
    return None


def _read_windows_credential(target_name: str) -> str | None:
    """在 Windows 下通过 Advapi32 CredReadW 读取 go-keyring 存储的凭据。"""
    if os.name != "nt":
        return None
    try:
        class CREDENTIAL(ctypes.Structure):
            _fields_ = [
                ("Flags", ctypes.c_uint32),
                ("Type", ctypes.c_uint32),
                ("TargetName", ctypes.c_wchar_p),
                ("Comment", ctypes.c_wchar_p),
                ("LastWritten", ctypes.c_uint64),
                ("CredentialBlobSize", ctypes.c_uint32),
                ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                ("Persist", ctypes.c_uint32),
                ("AttributeCount", ctypes.c_uint32),
                ("Attributes", ctypes.c_void_p),
                ("TargetAlias", ctypes.c_wchar_p),
                ("UserName", ctypes.c_wchar_p),
            ]

        advapi32 = ctypes.windll.advapi32
        p_cred = ctypes.POINTER(CREDENTIAL)()
        ok = advapi32.CredReadW(target_name, 1, 0, ctypes.byref(p_cred))
        if not ok:
            return None
        try:
            blob_size = p_cred.contents.CredentialBlobSize
            raw = bytes(p_cred.contents.CredentialBlob[:blob_size])
            text = raw.decode("utf-8", errors="ignore").strip("\x00").strip()
            if text.startswith("go-keyring-base64:"):
                return base64.b64decode(text[len("go-keyring-base64:") :]).decode("utf-8")
            if text.startswith("go-keyring-encoded:"):
                return bytes.fromhex(text[len("go-keyring-encoded:") :]).decode("utf-8")
            return text
        finally:
            advapi32.CredFree(p_cred)
    except Exception:
        return None


def _parse_token_expiry(tok: dict[str, Any]) -> float:
    """解析本机凭据中的过期时间戳（支持 Unix 秒/毫秒或 ISO-8601 字符串）。"""
    raw = tok.get("expires_at") or tok.get("expiry") or tok.get("expiry_date")
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val / 1000.0 if val > 1e12 else val
    if isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except Exception:
            pass
    return time.time() + 300 if tok.get("access_token") else 0.0


def import_local_antigravity_token(cfg: PetConfig) -> dict[str, Any]:
    """尝试从本机 Antigravity IDE 或 agy CLI 导入已登录凭据并持久化。"""
    existing = load_saved_token() or {}
    # 1. 检查 ~/.gemini/antigravity-cli/antigravity-oauth-token 或 Windows Credential Manager
    raw_cli_candidates: list[str] = []
    cli_token_file = Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    if cli_token_file.exists():
        try:
            raw_cli_candidates.append(cli_token_file.read_text(encoding="utf-8"))
        except Exception:
            pass
    win_cred = _read_windows_credential("gemini:antigravity")
    if win_cred:
        raw_cli_candidates.append(win_cred)

    last_import_err: Exception | None = None
    for raw in raw_cli_candidates:
        try:
            parsed = json.loads(raw)
            tok = parsed.get("token") or parsed
            if tok.get("access_token") or tok.get("refresh_token"):
                cid, csec = _resolve_oauth_client(tok)
                if not cid:
                    cid = str(existing.get("client_id") or "").strip()
                if not csec:
                    csec = str(existing.get("client_secret") or "").strip()
                expires_at = _parse_token_expiry(tok)
                token_data = {
                    "access_token": tok.get("access_token", ""),
                    "refresh_token": tok.get("refresh_token", ""),
                    "expires_at": expires_at,
                    "client_id": cid,
                    "client_secret": csec,
                    "source": "agy_cli_import",
                }
                if (not token_data["access_token"] or expires_at <= time.time() + 90) and token_data["refresh_token"]:
                    token_data = refresh_access_token(token_data, cfg)
                else:
                    save_token(token_data)
                return token_data
        except Exception as exc:
            last_import_err = exc
            continue

    # 2. 检查 Antigravity IDE state.vscdb（只读拷贝，不锁库）
    appdata = os.environ.get("APPDATA", "")
    db_candidates = [
        Path(appdata) / "Antigravity" / "User" / "globalStorage" / "state.vscdb" if appdata else None,
        Path.home() / ".config" / "Antigravity" / "User" / "globalStorage" / "state.vscdb",
    ]
    for db_path in db_candidates:
        if not db_path or not db_path.exists():
            continue
        tmp_dir = tempfile.mkdtemp(prefix="ruruka_vscdb_")
        try:
            tmp_db = Path(tmp_dir) / "state.vscdb"
            shutil.copy2(db_path, tmp_db)
            conn = sqlite3.connect(str(tmp_db))
            try:
                cur = conn.execute(
                    "SELECT value FROM ItemTable WHERE key = ?",
                    ("jetskiStateSync.agentManagerInitState",),
                )
                row = cur.fetchone()
            finally:
                conn.close()
            if row and row[0]:
                buf = base64.b64decode(str(row[0]).strip())
                oauth_blob = _find_protobuf_field(buf, 6)
                refresh_bytes = _find_protobuf_field(oauth_blob, 3) if oauth_blob else None
                if refresh_bytes:
                    refresh_token = refresh_bytes.decode("utf-8", errors="ignore").strip()
                    if refresh_token:
                        cid, csec = _resolve_oauth_client(existing)
                        token_data = {
                            "access_token": "",
                            "refresh_token": refresh_token,
                            "expires_at": 0,
                            "client_id": cid,
                            "client_secret": csec,
                            "source": "antigravity_ide_import",
                        }
                        return refresh_access_token(token_data, cfg)
        except Exception as exc:
            last_import_err = exc
            continue
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    if last_import_err is not None:
        raise RuntimeError(f"导入本机凭据失败：{last_import_err}")
    raise RuntimeError("未检测到本机已登录的 Antigravity IDE 或 agy CLI 凭据，请使用 Google 账号登录。")


# ---------------------------------------------------------------------------
# Cloud Code Quota 查询（复用 Keep-Alive 长连接 + 缓存账号元信息实现单请求极速同步）
# ---------------------------------------------------------------------------


def _get_cached_account_meta(token_data: dict[str, Any]) -> tuple[str, str, str] | None:
    """读取缓存的 (project_id, plan_tier, preferred_base)；超过 TTL 则失效。"""
    updated_at = float(token_data.get("meta_updated_at") or 0.0)
    plan_tier = str(token_data.get("plan_tier") or "").strip()
    preferred_base = str(token_data.get("preferred_base") or "").strip()
    project_id = str(token_data.get("project_id") or "").strip()
    if (
        updated_at > 0
        and (time.time() - updated_at) < ACCOUNT_META_TTL_SEC
        and plan_tier
        and preferred_base in CLOUD_CODE_BASES
    ):
        return project_id, plan_tier, preferred_base
    return None


def _persist_account_meta(
    token_data: dict[str, Any],
    project_id: str,
    plan_tier: str,
    preferred_base: str,
) -> dict[str, Any]:
    """将几乎不变的账号元信息持久化到 token 文件，避免每次刷新重复调用 loadCodeAssist。"""
    updated = {
        **token_data,
        "project_id": project_id,
        "plan_tier": plan_tier,
        "preferred_base": preferred_base,
        "meta_updated_at": time.time(),
    }
    try:
        save_token(updated)
    except Exception:
        pass
    return updated


def _post_with_auto_reauth(
    url: str,
    headers: dict[str, str],
    json_body: dict[str, Any],
    token_data: dict[str, Any],
    cfg: PetConfig,
    timeout: tuple[int, int] = (5, 10),
) -> tuple[requests.Response, dict[str, Any]]:
    """发送 Cloud Code POST 请求；遇 401 时自动刷新 Access Token 并重试一次。"""
    resp = _http_post(url, cfg, headers=headers, json=json_body, timeout=timeout)
    if resp.status_code == 401 and token_data.get("refresh_token"):
        token_data = refresh_access_token(token_data, cfg)
        headers["Authorization"] = f"Bearer {token_data['access_token']}"
        resp = _http_post(url, cfg, headers=headers, json=json_body, timeout=timeout)
    return resp, token_data


def _query_quota_groups(
    base: str,
    project_id: str,
    headers: dict[str, str],
    token_data: dict[str, Any],
    cfg: PetConfig,
) -> tuple[list[ModelQuota], dict[str, Any], str]:
    """单端点查询配额组：优先 retrieveUserQuotaSummary，必要时回退 fetchAvailableModels。"""
    body = {"project": project_id} if project_id else {}
    summary_resp, token_data = _post_with_auto_reauth(
        f"{base}/v1internal:retrieveUserQuotaSummary",
        headers,
        body,
        token_data,
        cfg,
        timeout=(5, 10),
    )
    if summary_resp.status_code == 200:
        parsed_groups = parse_quota_summary_groups(summary_resp.json())
        if parsed_groups:
            return parsed_groups, token_data, ""

    models_resp, token_data = _post_with_auto_reauth(
        f"{base}/v1internal:fetchAvailableModels",
        headers,
        body,
        token_data,
        cfg,
        timeout=(5, 10),
    )
    if models_resp.status_code != 200:
        return [], token_data, f"fetchAvailableModels HTTP {models_resp.status_code}"
    raw_models = models_resp.json().get("models") or {}
    parsed_groups = _aggregate_models_to_groups(raw_models)
    if not parsed_groups:
        return [], token_data, "未返回任何模型配额组"
    return parsed_groups, token_data, ""


def _localize_group_name(name: str) -> str:
    low = name.strip().lower()
    if low == "gemini models":
        return "Gemini 模型"
    if low == "claude and gpt models":
        return "Claude 和 GPT 模型"
    return name.strip() or "其他模型"


def _localize_bucket_label(bucket: dict[str, Any]) -> tuple[str, str]:
    bid = str(bucket.get("bucketId") or "").lower()
    win = str(bucket.get("window") or "").lower()
    raw_disp = str(bucket.get("displayName") or "").strip()
    if win == "weekly" or "weekly" in bid:
        return "weekly", "周限额"
    if win == "5h" or "5h" in bid or "five hour" in raw_disp.lower():
        return "5h", "5 小时限额"
    return (win or "other"), (raw_disp or "当前限额")


def parse_quota_summary_groups(payload: dict[str, Any]) -> list[ModelQuota]:
    """解析 retrieveUserQuotaSummary 返回的模型组与周/5小时限额。"""
    container = payload.get("response") if isinstance(payload.get("response"), dict) else payload
    raw_groups = container.get("groups") or []
    result: list[ModelQuota] = []
    for idx, grp in enumerate(raw_groups):
        if not isinstance(grp, dict):
            continue
        raw_name = str(grp.get("displayName") or f"Group {idx + 1}")
        disp_name = _localize_group_name(raw_name)
        desc = str(grp.get("description") or "").strip()
        raw_buckets = grp.get("buckets") or []
        buckets: list[QuotaBucket] = []
        for b in raw_buckets:
            if not isinstance(b, dict):
                continue
            bid = str(b.get("bucketId") or f"bucket-{len(buckets)}")
            win, label = _localize_bucket_label(b)
            frac_raw = b.get("remainingFraction")
            if frac_raw is None:
                frac_raw = b.get("remaining_fraction")
            # Proto3 JSON 中 0 值有时会被省略，若缺失则仅在有 resetTime 且无 remainingFraction 时按 0 处理；默认 0.0
            frac = float(frac_raw) if frac_raw is not None else 0.0
            pct = max(0.0, min(100.0, round(frac * 100.0, 1)))
            reset_iso = str(b.get("resetTime") or b.get("reset_time") or "")
            buckets.append(
                QuotaBucket(
                    bucket_id=bid,
                    window=win,
                    label=label,
                    remaining_pct=pct,
                    reset_time_iso=reset_iso,
                    reset_countdown=format_countdown(reset_iso),
                    is_exhausted=pct <= 0.0,
                )
            )
        if not buckets:
            continue
        # 周限额放前面，5小时限额放后面，与官方使用量卡片一致
        buckets.sort(key=lambda x: 0 if x.window == "weekly" else (1 if x.window == "5h" else 2))
        primary = min(buckets, key=lambda x: x.remaining_pct)
        group_slug = re.sub(r"[^a-z0-9]+", "-", raw_name.lower()).strip("-") or f"group-{idx}"
        result.append(
            ModelQuota(
                model_id=f"group:{group_slug}",
                display_name=disp_name,
                pool=disp_name,
                remaining_pct=primary.remaining_pct,
                reset_time_iso=primary.reset_time_iso,
                reset_countdown=primary.reset_countdown,
                is_exhausted=any(b.is_exhausted for b in buckets),
                buckets=buckets,
                description=desc,
            )
        )
    return result


def _aggregate_models_to_groups(raw_models: dict[str, Any]) -> list[ModelQuota]:
    """当 retrieveUserQuotaSummary 不可用时，从 fetchAvailableModels 聚合精简大类。"""
    grouped: dict[str, list[tuple[float, str]]] = {}
    for model_id, info in raw_models.items():
        if not isinstance(info, dict) or not _is_supported_model(model_id, info):
            continue
        q_info = info.get("quotaInfo") or info.get("quota_info") or {}
        frac_raw = q_info.get("remainingFraction")
        if frac_raw is None:
            frac_raw = q_info.get("remaining_fraction")
        frac = float(frac_raw) if frac_raw is not None else 0.0
        pct = max(0.0, min(100.0, round(frac * 100.0, 1)))
        reset_iso = str(q_info.get("resetTime") or q_info.get("reset_time") or "")
        low = model_id.lower()
        if "argon" in low:
            group_key = "Gemini 4 Argon"
        elif "gemini" in low:
            group_key = "Gemini 模型"
        elif any(k in low for k in ("claude", "sonnet", "opus", "haiku", "gpt", "o1", "o3", "codex")):
            group_key = "Claude 和 GPT 模型"
        else:
            group_key = "其他模型"
        grouped.setdefault(group_key, []).append((pct, reset_iso))

    order = ["Gemini 模型", "Claude 和 GPT 模型", "Gemini 4 Argon", "其他模型"]
    out: list[ModelQuota] = []
    for gname in order:
        items = grouped.get(gname)
        if not items:
            continue
        min_pct, reset_iso = min(items, key=lambda x: x[0])
        countdown = format_countdown(reset_iso)
        bucket = QuotaBucket(
            bucket_id=f"{gname}-5h",
            window="5h",
            label="5 小时限额",
            remaining_pct=min_pct,
            reset_time_iso=reset_iso,
            reset_countdown=countdown,
            is_exhausted=min_pct <= 0.0,
        )
        slug = "gemini" if gname == "Gemini 模型" else ("claude-gpt" if gname == "Claude 和 GPT 模型" else "argon")
        out.append(
            ModelQuota(
                model_id=f"group:{slug}",
                display_name=gname,
                pool=gname,
                remaining_pct=min_pct,
                reset_time_iso=reset_iso,
                reset_countdown=countdown,
                is_exhausted=min_pct <= 0.0,
                buckets=[bucket],
            )
        )
    return out


def _offline_fallback(
    raw_error: str,
    cache_file: Path = QUOTA_CACHE_FILE,
) -> QuotaSnapshot:
    """断网或拉取异常时的优雅降级：优先保留上次真实缓存，绝不显示长英文堆栈。"""
    short_msg, detail = summarize_network_error(raw_error)
    cached = load_quota_cache(cache_file)
    if cached is not None:
        cached.is_cached = True
        cached.is_offline = True
        cached.error_message = short_msg
        cached.error_detail = detail
        return cached
    snap = build_demo_snapshot(error_message=f"{short_msg} · 联网后自动同步")
    snap.is_offline = True
    snap.error_detail = detail
    return snap


def fetch_quota_snapshot(
    cfg: PetConfig,
    cache_file: Path = QUOTA_CACHE_FILE,
    force_refresh_meta: bool = False,
) -> QuotaSnapshot:
    """获取当前 Antigravity 模型剩余额度快照；默认复用长连接并跳过重复元数据查询实现单请求极速同步。"""
    if cfg.quota_source == "demo":
        return build_demo_snapshot()

    token_data = load_saved_token()
    if not token_data and cfg.quota_source in ("auto", "local_import"):
        try:
            token_data = import_local_antigravity_token(cfg)
        except Exception as exc:
            if cfg.quota_source == "local_import":
                return _offline_fallback(str(exc), cache_file)

    if not token_data:
        cached = load_quota_cache(cache_file)
        if cached is not None:
            cached.error_message = "未登录 · 显示上次记录"
            return cached
        return build_demo_snapshot(error_message="未登录 · 点击此处连接账号")

    try:
        token_data = get_valid_access_token(cfg)
    except Exception as exc:
        return _offline_fallback(str(exc), cache_file)

    headers = {
        "Authorization": f"Bearer {token_data['access_token']}",
        "Content-Type": "application/json",
        # 与 Antigravity 2.32.x Hub 一致的端点与 User-Agent，确保同时返回 Gemini / Claude+GPT / Argon 真实余量
        "User-Agent": "antigravity/hub/2.32.1",
    }

    last_error = ""

    # 快速通道：命中未过期账号元信息缓存时，直发 1 次 retrieveUserQuotaSummary（跳过 loadCodeAssist 与 userinfo）
    cached_meta = None if force_refresh_meta else _get_cached_account_meta(token_data)
    if cached_meta is not None:
        cached_pid, cached_tier, cached_base = cached_meta
        try:
            parsed_groups, token_data, err = _query_quota_groups(
                cached_base, cached_pid, headers, token_data, cfg
            )
            if parsed_groups:
                snapshot = QuotaSnapshot(
                    source_name="Google Cloud Code API",
                    plan_tier=cached_tier.upper(),
                    models=parsed_groups,
                    is_demo=False,
                    is_cached=False,
                    is_offline=False,
                )
                save_quota_cache(snapshot, cache_file)
                return snapshot
            last_error = err
        except Exception as exc:
            last_error = str(exc)
            # 明确的纯网络/代理断连无需再去打 loadCodeAssist 徒增等待，直接走离线降级
            short_msg, _ = summarize_network_error(last_error)
            if short_msg in ("未联网", "代理未连接", "网络超时"):
                return _offline_fallback(last_error, cache_file)

    # 常规/自愈通道：首次同步、元信息过期或缓存失效时查询 loadCodeAssist 并更新持久化缓存
    bases = list(CLOUD_CODE_BASES)
    if cached_meta is not None and cached_meta[2] in bases:
        bases.remove(cached_meta[2])
        bases.insert(0, cached_meta[2])

    for base in bases:
        try:
            load_resp, token_data = _post_with_auto_reauth(
                f"{base}/v1internal:loadCodeAssist",
                headers,
                {"metadata": {"ideType": "ANTIGRAVITY"}},
                token_data,
                cfg,
                timeout=(5, 10),
            )
            if load_resp.status_code != 200:
                last_error = f"loadCodeAssist HTTP {load_resp.status_code}"
                continue

            assist = load_resp.json()
            proj_val = assist.get("cloudaicompanionProject")
            project_id = proj_val if isinstance(proj_val, str) else (proj_val or {}).get("id", "")
            tier_obj = assist.get("paidTier") or assist.get("currentTier") or {}
            plan_tier = str(
                tier_obj if isinstance(tier_obj, str) else tier_obj.get("displayName") or tier_obj.get("id") or "FREE"
            ).upper()

            parsed_groups, token_data, err = _query_quota_groups(
                base, project_id, headers, token_data, cfg
            )
            if not parsed_groups:
                last_error = err
                continue

            token_data = _persist_account_meta(token_data, project_id, plan_tier, base)
            snapshot = QuotaSnapshot(
                source_name="Google Cloud Code API",
                plan_tier=plan_tier,
                models=parsed_groups,
                is_demo=False,
                is_cached=False,
                is_offline=False,
            )
            save_quota_cache(snapshot, cache_file)
            return snapshot
        except Exception as exc:
            last_error = str(exc)

    return _offline_fallback(last_error, cache_file)


def build_demo_snapshot(error_message: str = "") -> QuotaSnapshot:
    """生成演示用 Antigravity 分组模型额度数据。"""
    demo_models = [
        ModelQuota(
            model_id="group:gemini-models",
            display_name="Gemini 模型",
            pool="Gemini 模型",
            remaining_pct=96.0,
            reset_time_iso="",
            reset_countdown="6 天 18 小时",
            is_exhausted=False,
            buckets=[
                QuotaBucket(
                    bucket_id="gemini-weekly",
                    window="weekly",
                    label="周限额",
                    remaining_pct=96.0,
                    reset_time_iso="",
                    reset_countdown="6 天 18 小时",
                    is_exhausted=False,
                ),
                QuotaBucket(
                    bucket_id="gemini-5h",
                    window="5h",
                    label="5 小时限额",
                    remaining_pct=100.0,
                    reset_time_iso="",
                    reset_countdown="4 小时 59 分",
                    is_exhausted=False,
                ),
            ],
        ),
        ModelQuota(
            model_id="group:claude-and-gpt-models",
            display_name="Claude 和 GPT 模型",
            pool="Claude 和 GPT 模型",
            remaining_pct=58.0,
            reset_time_iso="",
            reset_countdown="6 天 17 小时",
            is_exhausted=False,
            buckets=[
                QuotaBucket(
                    bucket_id="3p-weekly",
                    window="weekly",
                    label="周限额",
                    remaining_pct=58.0,
                    reset_time_iso="",
                    reset_countdown="6 天 17 小时",
                    is_exhausted=False,
                ),
                QuotaBucket(
                    bucket_id="3p-5h",
                    window="5h",
                    label="5 小时限额",
                    remaining_pct=100.0,
                    reset_time_iso="",
                    reset_countdown="4 小时 59 分",
                    is_exhausted=False,
                ),
            ],
        ),
        ModelQuota(
            model_id="group:gemini-4-argon",
            display_name="Gemini 4 Argon",
            pool="Gemini 4 Argon",
            remaining_pct=86.0,
            reset_time_iso="",
            reset_countdown="6 天 18 小时",
            is_exhausted=False,
            buckets=[
                QuotaBucket(
                    bucket_id="gemini-argon-wtu-weekly",
                    window="weekly",
                    label="周限额",
                    remaining_pct=86.0,
                    reset_time_iso="",
                    reset_countdown="6 天 18 小时",
                    is_exhausted=False,
                ),
            ],
        ),
    ]
    return QuotaSnapshot(
        source_name="演示模式",
        account_email="demo@antigravity",
        plan_tier="DEMO",
        models=demo_models,
        is_demo=True,
        error_message=error_message,
    )
