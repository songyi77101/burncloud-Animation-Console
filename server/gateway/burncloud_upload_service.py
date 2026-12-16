from __future__ import annotations

import base64
import email.policy
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from email.parser import BytesParser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:  # 可选依赖：没装也不影响上传/记录功能，模型目录会退化为静态信息
    import pymysql
except ImportError:  # pragma: no cover
    pymysql = None

try:  # 可选依赖：站点账号密码是 bcrypt / argon2id 两种格式，两种都要能校验
    import bcrypt
except ImportError:  # pragma: no cover
    bcrypt = None

try:  # 可选依赖：argon2id（站点新格式）
    from argon2.low_level import Type as Argon2Type
    from argon2.low_level import hash_secret_raw as argon2_hash_raw
except ImportError:  # pragma: no cover
    Argon2Type = None
    argon2_hash_raw = None


NEWAPI_BASE = os.environ.get("NEWAPI_BASE", "http://burncloud-apihk:3000").rstrip("/")
PUBLIC_BASE = os.environ.get("PUBLIC_BASE", "https://apihk.burncloud.com").rstrip("/")
# 站点额度换算：quota / QUOTA_PER_UNIT = 余额（站点当前按人民币展示、汇率 1，见 /api/status）
QUOTA_PER_UNIT = float(os.environ.get("QUOTA_PER_UNIT", "500000") or "500000")
# 客户端插件目录（市场清单里查这两个插件的已发布版本）
PLUGIN_IDS = ("burncloud_seedance", "burncloud_image")
MARKET_BASE = os.environ.get("MARKET_BASE", PUBLIC_BASE + "/plugin-market").rstrip("/")
_published_versions_cache: dict = {"at": 0.0, "data": {}}
UPLOAD_DIR = Path(os.environ.get("UPLOAD_DIR", "/var/www/uploads"))
MAX_AGE_HOURS = int(os.environ.get("MAX_AGE_HOURS", "24"))
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_BYTES", str(64 * 1024 * 1024)))

# All writes and deletions stay inside this subdirectory so cleanup can never
# touch unrelated static assets served from the same web root.
UPLOAD_SUBDIR = "uploads"

# Plugin request records (parameters reported by the plugin before each call).
RECORD_DIR = Path(os.environ.get("RECORD_DIR", "/records"))
RECORD_TOKEN = os.environ.get("RECORD_TOKEN", "").strip()
RECORD_MAX_AGE_DAYS = int(os.environ.get("RECORD_MAX_AGE_DAYS", "90"))
MAX_RECORD_BYTES = 256 * 1024
MAX_PROMPT_CHARS = 4000

# 模型管理：静态能力（来自插件与站点适配器契约）+ 站点实时分组/渠道
DB_HOST = os.environ.get("NEWAPI_DB_HOST", "").strip()
DB_PORT = int(os.environ.get("NEWAPI_DB_PORT", "3306") or 3306)
DB_USER = os.environ.get("NEWAPI_DB_USER", "").strip()
DB_PASSWORD = os.environ.get("NEWAPI_DB_PASSWORD", "")
DB_NAME = os.environ.get("NEWAPI_DB_NAME", "new-api").strip() or "new-api"
CATALOG_CACHE_SECONDS = int(os.environ.get("CATALOG_CACHE_SECONDS", "60") or 60)

# 手动维护的模型清单（页面增删改；插件按它显示模型、决定请求参数）
MODEL_CONFIG_PATH = Path(os.environ.get("MODEL_CONFIG_PATH", "/data/models.json"))
ADMIN_TOKEN = (os.environ.get("ADMIN_TOKEN", "").strip() or RECORD_TOKEN)
MAX_MODELS = int(os.environ.get("MAX_MODELS", "200") or 200)

# 客户端大语言模型配置（字字动画「软件设置 → 大语言模型设置」那一块）：
# 地址全站固定，key 与模型每个用户一套；客户端登录后调 /v1/plugin/llm-credential 取自己的那份。
LLM_CONFIG_PATH = Path(os.environ.get("LLM_CONFIG_PATH", "/data/llm_credentials.json"))
# 下发给客户端的固定 Base URL（客户端会写进「自定义平台」的 Base URL）；留空表示暂不下发
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "").strip()
MAX_LLM_USERS = int(os.environ.get("MAX_LLM_USERS", "2000") or 2000)
MAX_LLM_API_KEY_CHARS = 256
MAX_LLM_MODEL_CHARS = 120
MAX_LLM_TOKEN_NAME_CHARS = 80

# 用户管理：账号数据**只读复用 apihk 站点库**（users / tokens 两张表），本站不再存第二份账号。
# 登录凭证 = 站点账号 + 站点登录密码（账号密码只读比对站点存的哈希，本站不落密码）。
SESSIONS_PATH = Path(os.environ.get("SESSIONS_PATH", "/data/sessions.json"))
SESSION_TTL_SECONDS = int(os.environ.get("SESSION_TTL_SECONDS", str(12 * 3600)) or 12 * 3600)
MAX_USERS = int(os.environ.get("MAX_USERS", "500") or 500)
# 登录失败节流（按来源 IP）：窗口内失败次数到上限就先挡住
LOGIN_MAX_FAILURES = int(os.environ.get("LOGIN_MAX_FAILURES", "8") or 8)
LOGIN_FAILURE_WINDOW = int(os.environ.get("LOGIN_FAILURE_WINDOW", "300") or 300)
SITE_USER_STATUS_ENABLED = 1
SITE_ROLE_ADMIN = 10
# 站点密码哈希参数（与站点 common/account_password.go 对齐）
ARGON2_SALT_BYTES = 16
ARGON2_KEY_BYTES = 32
ARGON2_TIME_COST_RANGE = (1, 10)
ARGON2_MEMORY_COST_RANGE = (8, 1 << 20)
ROLE_ADMIN = "admin"
ROLE_USER = "user"
ROLES = (ROLE_ADMIN, ROLE_USER)

# 适配器类型（插件已实现的请求模板）
ADAPTER_OPENAI_V1 = "openai_v1"
ADAPTER_SEEDANCE_V3 = "seedance_v3"
ADAPTER_GROK_VIDEO = "grok_video"
ADAPTER_MINIMAX_H3 = "minimax_h3"
ADAPTER_OPENAI_IMAGE = "openai_image"

ADAPTERS = {
    ADAPTER_OPENAI_V1: {
        "kind": "video",
        "label": "OpenAI V1 视频接口",
        "endpoint": "POST /v1/video/generations",
        "query": "GET /v1/video/generations/<task_id>",
        "params": "seconds / resolution / ratio / image_urls[]",
        "usage": "只给 sp-sd-* 这类特殊渠道使用",
    },
    ADAPTER_SEEDANCE_V3: {
        "kind": "video",
        "label": "Seedance V3 原生接口",
        "endpoint": "POST /api/v3/contents/generations/tasks",
        "query": "GET /api/v3/contents/generations/tasks/<task_id>",
        "params": "duration / ratio / resolution / content[]",
        "usage": "Seedance 常规走这个",
    },
    ADAPTER_GROK_VIDEO: {
        "kind": "video",
        "label": "grok-imagine-video（xAI）",
        "endpoint": "POST /v1/video/generations",
        "query": "GET /v1/video/generations/<task_id>",
        "params": "seconds / resolution / aspect_ratio / image 或 reference_images[]",
        "usage": "xAI Grok Imagine",
    },
    ADAPTER_MINIMAX_H3: {
        "kind": "video",
        "label": "MiniMax-H3",
        "endpoint": "POST /v2/video_generation",
        "query": "GET /v2/query/video_generation/<task_id>",
        "params": "duration / resolution / ratio / content[]",
        "usage": "MiniMax-H3 官方 V2 协议",
    },
    ADAPTER_OPENAI_IMAGE: {
        "kind": "image",
        "label": "OpenAI 图片接口",
        "endpoint": "POST /v1/images/generations",
        "query": "同步返回",
        "params": "size / quality / n / image(s)",
        "usage": "gpt-image-2 系列图片模型（图片插件专用）",
    },
}

MODEL_KINDS = ("video", "image")
IMAGE_DEFAULT_SIZES = ["1024x1024", "1536x1024", "1024x1536", "auto"]
IMAGE_DEFAULT_QUALITIES = ["auto", "low", "medium", "high"]


def _normalize_kind(value: object, adapter: str = "") -> str:
    """模型类型：image / video，缺省按适配器推断，再缺省为 video。"""
    kind = str(value or "").strip().lower()
    if kind in MODEL_KINDS:
        return kind
    adapter_kind = str((ADAPTERS.get(adapter) or {}).get("kind") or "").strip().lower()
    return adapter_kind if adapter_kind in MODEL_KINDS else "video"


def _normalize_durations(values: object, fallback: int = 15) -> list[int]:
    """可用时长（秒）：去重、限幅到 1-3600；为空时退化为单个 fallback。"""
    result: list[int] = []
    if isinstance(values, (list, tuple, set)):
        for value in values:
            try:
                seconds = int(value)
            except (TypeError, ValueError):
                continue
            seconds = max(1, min(seconds, 3600))
            if seconds not in result:
                result.append(seconds)
    if not result:
        try:
            seconds = int(fallback)
        except (TypeError, ValueError):
            seconds = 15
        result = [max(1, min(seconds, 3600))]
    return result


def _model_entry(
    model: str,
    adapter: str,
    display_name: str = "",
    resolutions: list[str] | None = None,
    default_resolution: str = "",
    ratios: list[str] | None = None,
    reference_limit: int = 9,
    duration: int = 15,
    note: str = "",
    enabled: bool = True,
    kind: str = "",
    sizes: list[str] | None = None,
    default_size: str = "",
    qualities: list[str] | None = None,
    max_images: int = 1,
    durations: list[int] | None = None,
) -> dict:
    res = list(resolutions or ["720p"])
    entry_kind = _normalize_kind(kind, adapter)
    image = entry_kind == "image"
    size_list = list(sizes or (IMAGE_DEFAULT_SIZES if image else []))
    duration_list = _normalize_durations(durations, duration)
    duration = duration if duration in duration_list else duration_list[0]
    return {
        "model": model,
        "display_name": display_name,
        "enabled": enabled,
        "kind": entry_kind,
        "adapter": adapter,
        "resolutions": res,
        "default_resolution": default_resolution or res[0],
        "duration": duration,
        "durations": duration_list,
        "ratios": list(ratios or ["16:9", "9:16"]),
        "reference_limit": reference_limit,
        "note": note,
        "sizes": size_list,
        "default_size": (default_size or (size_list[0] if size_list else "")),
        "qualities": list(qualities or (IMAGE_DEFAULT_QUALITIES if image else [])),
        "max_images": max(1, min(int(max_images or 1), 16)),
    }


def _default_models() -> list[dict]:
    seedance = ["16:9", "9:16"]
    return [
        _model_entry("sp-sd-2.0-mini-720p", ADAPTER_OPENAI_V1, "Seedance 2.0 mini", ["720p"], "720p", seedance, 9, 15, "特殊渠道，走 OpenAI 接口"),
        _model_entry("sp-sd-2.0-fast-720p", ADAPTER_OPENAI_V1, "Seedance 2.0 fast", ["720p"], "720p", seedance, 9, 15, "主力模型"),
        _model_entry("sp-sd-2.0-720p", ADAPTER_OPENAI_V1, "Seedance 2.0", ["720p"], "720p", seedance, 9, 15, "特殊渠道，走 OpenAI 接口"),
        _model_entry("sp-sd-2.5-720p", ADAPTER_OPENAI_V1, "Seedance 2.5", ["720p"], "720p", seedance, 9, 15, "特殊渠道，走 OpenAI 接口"),
        _model_entry("doubao-sd-2.0", ADAPTER_SEEDANCE_V3, "Seedance 2.0（V3 原生）", ["720p", "1080p"], "720p", ["adaptive", "16:9", "9:16"], 9, 15, "V3 原生"),
        _model_entry("doubao-sd-2.0-fast", ADAPTER_SEEDANCE_V3, "Seedance 2.0 fast（V3 原生）", ["720p", "1080p"], "720p", ["adaptive", "16:9", "9:16"], 9, 15, "V3 原生"),
        _model_entry("doubao-sd-2.5", ADAPTER_SEEDANCE_V3, "Seedance 2.5（V3 原生）", ["720p", "1080p"], "720p", ["adaptive", "16:9", "9:16"], 9, 15, "V3 原生"),
        _model_entry("sd-2.0-720p-57", ADAPTER_SEEDANCE_V3, "Seedance 2.0 720p", ["720p"], "720p", ["adaptive", "16:9", "9:16"], 9, 15, "V3 原生"),
        _model_entry("grok-imagine-video-1.5", ADAPTER_GROK_VIDEO, "xAI Grok Imagine 1.5", ["480p", "720p", "1080p"], "720p", ["1:1", "16:9", "9:16", "4:3", "3:4"], 4, 15, "xAI"),
        _model_entry("MiniMax-H3", ADAPTER_MINIMAX_H3, "MiniMax H3", ["480P", "576", "720P", "768P", "1080P", "2K"], "768P", ["adaptive", "16:9", "9:16", "1:1", "4:3", "3:4"], 9, 15, "多模态参考，走 /v2 协议"),
        _model_entry("MiniMax-H3-Turbo", ADAPTER_MINIMAX_H3, "MiniMax H3 Turbo", ["768P", "2K"], "768P", ["adaptive", "16:9", "9:16"], 9, 15, "走 /v2 协议"),
        _model_entry("MiniMax-H3-Flash", ADAPTER_MINIMAX_H3, "MiniMax H3 Flash", ["768P"], "768P", ["adaptive", "16:9", "9:16"], 9, 15, "走 /v2 协议"),
        # --- 图片模型（图片插件用；上游为独立站点，先在后台开启再使用）---
        _model_entry(
            "gpt-image-2", ADAPTER_OPENAI_IMAGE, "GPT Image 2",
            [], "", [], 16, 0, "gpt-image-2 系列主力模型",
            False, "image", IMAGE_DEFAULT_SIZES, "1024x1024", IMAGE_DEFAULT_QUALITIES, 4,
        ),
        _model_entry(
            "gpt-image-2-1k", ADAPTER_OPENAI_IMAGE, "GPT Image 2 (1K)",
            [], "", [], 16, 0, "按张计费", False, "image",
            ["1024x1024"], "1024x1024", IMAGE_DEFAULT_QUALITIES, 4,
        ),
        _model_entry(
            "gpt-image-2-2k", ADAPTER_OPENAI_IMAGE, "GPT Image 2 (2K)",
            [], "", [], 16, 0, "按张计费", False, "image",
            ["2048x2048", "2048x1152", "1152x2048"], "2048x2048", IMAGE_DEFAULT_QUALITIES, 4,
        ),
        _model_entry(
            "gpt-image-2-4k", ADAPTER_OPENAI_IMAGE, "GPT Image 2 (4K)",
            [], "", [], 16, 0, "按张计费", False, "image",
            ["4096x4096", "4096x2304", "2304x4096"], "4096x4096", IMAGE_DEFAULT_QUALITIES, 4,
        ),
        _model_entry(
            "gpt-image-2.5", ADAPTER_OPENAI_IMAGE, "GPT Image 2.5",
            [], "", [], 16, 0, "", False, "image",
            IMAGE_DEFAULT_SIZES, "1024x1024", IMAGE_DEFAULT_QUALITIES, 4,
        ),
        _model_entry(
            "gpt-image-2.6", ADAPTER_OPENAI_IMAGE, "GPT Image 2.6",
            [], "", [], 16, 0, "", False, "image",
            IMAGE_DEFAULT_SIZES, "1024x1024", IMAGE_DEFAULT_QUALITIES, 4,
        ),
    ]


def _load_models() -> dict:
    """读手动清单；文件不存在时用默认清单初始化。"""
    try:
        if MODEL_CONFIG_PATH.exists():
            raw = json.loads(MODEL_CONFIG_PATH.read_text(encoding="utf-8"))
            models = raw.get("models")
            if isinstance(models, list) and models:
                return {
                    "version": int(raw.get("version") or 1),
                    "updated_at": str(raw.get("updated_at") or ""),
                    "models": [_normalize_model_entry(item) for item in models],
                }
    except (OSError, ValueError, TypeError):
        pass
    return {"version": 1, "updated_at": "", "models": _default_models()}


def _normalize_model_entry(item: dict) -> dict:
    adapter = str(item.get("adapter") or "").strip()
    if adapter not in ADAPTERS:
        adapter = (
            ADAPTER_OPENAI_IMAGE
            if str(item.get("kind") or "").strip().lower() == "image"
            else ADAPTER_OPENAI_V1
        )
    kind = _normalize_kind(item.get("kind"), adapter)
    resolutions = [
        str(value).strip() for value in (item.get("resolutions") or []) if str(value).strip()
    ] or ["720p"]
    default_resolution = str(item.get("default_resolution") or "").strip()
    if default_resolution not in resolutions:
        default_resolution = resolutions[0]
    ratios = [
        str(value).strip() for value in (item.get("ratios") or []) if str(value).strip()
    ] or ["16:9", "9:16"]
    try:
        duration = int(item.get("duration") or 15)
    except (TypeError, ValueError):
        duration = 15
    duration = max(1, min(duration, 3600))
    durations = _normalize_durations(item.get("durations"), duration)
    if duration not in durations:
        duration = durations[0]
    try:
        reference_limit = int(item.get("reference_limit") or 0)
    except (TypeError, ValueError):
        reference_limit = 0
    reference_limit = max(0, min(reference_limit, 20))
    sizes = [
        str(value).strip() for value in (item.get("sizes") or []) if str(value).strip()
    ]
    if kind == "image" and not sizes:
        sizes = list(IMAGE_DEFAULT_SIZES)
    if kind != "image":
        sizes = []
    default_size = str(item.get("default_size") or "").strip()
    if sizes and default_size not in sizes:
        default_size = sizes[0]
    qualities = [
        str(value).strip() for value in (item.get("qualities") or []) if str(value).strip()
    ]
    if kind == "image" and not qualities:
        qualities = list(IMAGE_DEFAULT_QUALITIES)
    if kind != "image":
        qualities = []
    try:
        max_images = int(item.get("max_images") or 1)
    except (TypeError, ValueError):
        max_images = 1
    max_images = max(1, min(max_images, 16)) if kind == "image" else 1
    return {
        "model": str(item.get("model") or "").strip(),
        "display_name": str(item.get("display_name") or "").strip(),
        "enabled": bool(item.get("enabled", True)),
        "kind": kind,
        "adapter": adapter,
        "resolutions": resolutions,
        "default_resolution": default_resolution,
        "duration": duration,
        "durations": durations,
        "ratios": ratios,
        "reference_limit": reference_limit,
        "note": str(item.get("note") or "").strip()[:200],
        "sizes": sizes,
        "default_size": default_size,
        "qualities": qualities,
        "max_images": max_images,
    }


def _save_models(models: list) -> dict:
    cleaned: list[dict] = []
    seen: set[str] = set()
    for item in models[:MAX_MODELS]:
        if not isinstance(item, dict):
            continue
        entry = _normalize_model_entry(item)
        if not entry["model"] or entry["model"] in seen:
            continue
        seen.add(entry["model"])
        cleaned.append(entry)
    payload = {
        "version": 1,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "models": cleaned,
    }
    MODEL_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = MODEL_CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, MODEL_CONFIG_PATH)
    return payload


# ---------------------------------------------------------------------------
# 客户端大语言模型配置（地址固定；key / 模型每个用户一套）
# ---------------------------------------------------------------------------

_llm_lock = threading.RLock()
_llm_cache: dict | None = None


def _clean_llm_value(value: object, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _normalize_llm_entry(item: dict) -> dict:
    try:
        token_id = int(item.get("token_id") or 0)
    except (TypeError, ValueError):
        token_id = 0
    return {
        "token_id": max(0, token_id),
        "token_name": _clean_llm_value(item.get("token_name"), MAX_LLM_TOKEN_NAME_CHARS),
        # 兼容最早那一版「手填 key」的数据；新数据一律只存 token_id
        "api_key": _clean_llm_value(item.get("api_key"), MAX_LLM_API_KEY_CHARS),
        "model": _clean_llm_value(item.get("model"), MAX_LLM_MODEL_CHARS),
        "added_at": str(item.get("added_at") or ""),
        "updated_at": str(item.get("updated_at") or ""),
    }


def _mask_key(value: object) -> str:
    text = str(value or "")
    if len(text) <= 14:
        return text
    return text[:6] + "…" + text[-4:]


def _load_llm_credentials() -> dict:
    """读「按账号存的大语言模型配置」；文件不存在或坏了就当没配过。"""
    try:
        if LLM_CONFIG_PATH.exists():
            raw = json.loads(LLM_CONFIG_PATH.read_text(encoding="utf-8"))
            rows = raw.get("credentials")
            if isinstance(rows, dict):
                return {
                    str(name).strip(): _normalize_llm_entry(entry)
                    for name, entry in rows.items()
                    if isinstance(entry, dict) and str(name).strip()
                }
    except (OSError, ValueError, TypeError):
        pass
    return {}


def _persist_llm_credentials(rows: dict) -> None:
    LLM_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "credentials": rows,
    }
    tmp = LLM_CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, LLM_CONFIG_PATH)


def _llm_credentials() -> dict:
    """内存缓存（与 sessions 同样的写法）；写操作在 _llm_lock 内改完再落盘。"""
    global _llm_cache
    with _llm_lock:
        if _llm_cache is None:
            _llm_cache = _load_llm_credentials()
        return _llm_cache


def _llm_entry(username: str) -> dict | None:
    """选了密钥、也填了模型才算「配好」，避免下发半套配置把客户端带偏。"""
    entry = _llm_credentials().get(str(username or "").strip())
    if not entry or not entry.get("model"):
        return None
    if not (entry.get("token_id") or entry.get("api_key")):
        return None
    return entry


def _llm_summary(username: str) -> dict:
    """列表 / 详情用：只说配没配、用的哪个模型，不回 key。"""
    entry = _llm_entry(username)
    return {"configured": bool(entry), "model": (entry or {}).get("model", "")}


def _save_llm_entry(
    username: str,
    *,
    token_id: object = 0,
    token_name: object = "",
    api_key: object = "",
    model: object = "",
) -> dict | None:
    """写一套配置；密钥与模型都留空 = 删除该账号的配置。返回落盘后的条目。"""
    name = str(username or "").strip()
    if not name:
        return None
    try:
        clean_token_id = max(0, int(token_id or 0))
    except (TypeError, ValueError):
        clean_token_id = 0
    clean_token_name = _clean_llm_value(token_name, MAX_LLM_TOKEN_NAME_CHARS)
    clean_key = _clean_llm_value(api_key, MAX_LLM_API_KEY_CHARS)
    clean_model = _clean_llm_value(model, MAX_LLM_MODEL_CHARS)
    with _llm_lock:
        rows = _llm_credentials()
        existing = rows.get(name)
        if not clean_token_id and not clean_key and not clean_model:
            # 只清配置，不把人从名单里去掉（要从名单移除请走 «移除账号»）
            if existing is None:
                return None
            rows[name] = {
                **existing,
                "token_id": 0,
                "token_name": "",
                "api_key": "",
                "model": "",
                "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
        else:
            rows[name] = {
                "token_id": clean_token_id,
                "token_name": clean_token_name,
                "api_key": clean_key,
                "model": clean_model,
                # 名单里已存在就保留加入时间；顺手保存配置也不要把它清掉
                "added_at": str((existing or {}).get("added_at") or ""),
                "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
        _persist_llm_credentials(rows)
        return dict(rows[name]) if name in rows else None


def _add_llm_account(username: str) -> dict | None:
    """把一个站点账号加入我们的名单（已存在就原样保留它已有的配置）。"""
    name = str(username or "").strip()
    if not name:
        return None
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with _llm_lock:
        rows = _llm_credentials()
        entry = rows.get(name)
        if entry is None:
            entry = {
                "token_id": 0,
                "token_name": "",
                "api_key": "",
                "model": "",
                "added_at": now,
                "updated_at": now,
            }
            rows[name] = entry
        _persist_llm_credentials(rows)
        return dict(entry)


def _remove_llm_account(username: str) -> bool:
    """把一个账号移出名单（连同它的配置一起删掉）。"""
    name = str(username or "").strip()
    if not name:
        return False
    with _llm_lock:
        rows = _llm_credentials()
        if rows.pop(name, None) is None:
            return False
        _persist_llm_credentials(rows)
        return True


def _llm_account_names() -> list[str]:
    """名单里的账号（按加入时间排，早的在前）。"""
    rows = _llm_credentials()
    return sorted(rows, key=lambda name: (str(rows[name].get("added_at") or ""), name))


# ---------------------------------------------------------------------------
# 用户管理（只读复用 apihk 站点库）
# ---------------------------------------------------------------------------

class SiteDbUnavailable(RuntimeError):
    """站点侧用不了（没配 / 连不上 / 依赖缺失 / 密码格式不认识）——要和"账号密码不对"分开。"""


def _site_rows(sql: str, params: tuple = ()) -> list[dict]:
    """只读查询 apihk 站点库，返回 dict 列表；读不了就抛 SiteDbUnavailable。"""
    if not (pymysql and DB_HOST and DB_USER):
        raise SiteDbUnavailable("site database not configured")
    try:
        conn = pymysql.connect(
            host=DB_HOST,
            port=DB_PORT,
            user=DB_USER,
            password=DB_PASSWORD,
            database=DB_NAME,
            charset="utf8mb4",
            cursorclass=pymysql.cursors.DictCursor,
            connect_timeout=3,
            read_timeout=5,
        )
    except Exception as exc:  # noqa: BLE001 - 统一转成"读不了"
        raise SiteDbUnavailable(f"connect failed: {exc}") from exc
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return [dict(row) for row in (cur.fetchall() or [])]
    except Exception as exc:  # noqa: BLE001
        raise SiteDbUnavailable(f"query failed: {exc}") from exc
    finally:
        try:
            conn.close()
        except Exception:
            pass


# users / tokens 里我们只读这几列（`group`、`key` 是 MySQL 保留字，必须反引号）
# 只有"校验登录"那条路会读 password 列，列表接口不碰它。
SITE_USER_COLUMNS = "id, username, display_name, password, role, status, `group`, quota, access_token"
SITE_USER_LIST_COLUMNS = "id, username, display_name, role, status, `group`, quota, access_token"
SITE_TOKEN_COLUMNS = (
    "id, name, `key`, `group`, status, remain_quota, unlimited_quota, expired_time, accessed_time"
)


def _site_user_by_name(username: str) -> dict | None:
    rows = _site_rows(
        f"SELECT {SITE_USER_LIST_COLUMNS} FROM users "
        "WHERE username = %s AND deleted_at IS NULL LIMIT 1",
        (username,),
    )
    return rows[0] if rows else None


def _site_user_by_login(identifier: str) -> dict | None:
    """按账号查；带 @ 的再按邮箱查一次（与站点登录口一致）。"""
    if "@" in identifier:
        sql = (
            f"SELECT {SITE_USER_COLUMNS} FROM users "
            "WHERE (username = %s OR email = %s) AND deleted_at IS NULL LIMIT 1"
        )
        params: tuple = (identifier, identifier)
    else:
        sql = (
            f"SELECT {SITE_USER_COLUMNS} FROM users "
            "WHERE username = %s AND deleted_at IS NULL LIMIT 1"
        )
        params = (identifier,)
    rows = _site_rows(sql, params)
    return rows[0] if rows else None


def _site_user_by_access_token(access_token: str) -> dict | None:
    """按用户 Token（users.access_token）查账号；只读，不碰 password 列。"""
    rows = _site_rows(
        f"SELECT {SITE_USER_LIST_COLUMNS} FROM users "
        "WHERE access_token = %s AND deleted_at IS NULL LIMIT 1",
        (access_token,),
    )
    return rows[0] if rows else None


def _site_user_by_id(user_id: int) -> dict | None:
    rows = _site_rows(
        f"SELECT {SITE_USER_LIST_COLUMNS} FROM users WHERE id = %s AND deleted_at IS NULL LIMIT 1",
        (user_id,),
    )
    return rows[0] if rows else None


def _site_user_by_token_key(key: str) -> dict | None:
    """按站点 API 密钥（tokens.key）反查账号。

    站点上有相当一部分账号没有 users.access_token，客户端拿自己任意一把可用密钥
    来认领「我的大语言模型配置」即可，不必依赖那个字段。
    """
    rows = _site_rows(
        "SELECT user_id FROM tokens WHERE `key` = %s AND deleted_at IS NULL AND status = 1 LIMIT 1",
        (key,),
    )
    if not rows:
        return None
    try:
        user_id = int(rows[0].get("user_id") or 0)
    except (TypeError, ValueError):
        return None
    return _site_user_by_id(user_id) if user_id else None


def _password_hash_kind(stored: str) -> str:
    if stored.startswith("$argon2id$"):
        return "argon2id"
    if stored.startswith(("$2a$", "$2b$", "$2y$")):
        return "bcrypt"
    return "unknown"


def _verify_argon2id(password: str, stored: str) -> bool:
    """按站点 PHC 串严格校验：$argon2id$v=19$m=..,t=..,p=..$salt$hash（RawStd base64）。"""
    if argon2_hash_raw is None or Argon2Type is None:
        raise SiteDbUnavailable("argon2 依赖没装，没法校验站点密码")
    parts = stored.split("$")
    if len(parts) != 6 or parts[0] != "" or parts[1] != "argon2id" or parts[2] != "v=19":
        return False
    try:
        params = dict(item.split("=", 1) for item in parts[3].split(","))
        time_cost = int(params["t"])
        memory_cost = int(params["m"])
        parallelism = int(params["p"])
    except (ValueError, KeyError):
        return False
    if not (ARGON2_TIME_COST_RANGE[0] <= time_cost <= ARGON2_TIME_COST_RANGE[1]):
        return False
    if not (ARGON2_MEMORY_COST_RANGE[0] <= memory_cost <= ARGON2_MEMORY_COST_RANGE[1]):
        return False
    if parallelism != 1:
        return False
    try:
        salt = base64.b64decode(parts[4] + "=" * (-len(parts[4]) % 4))
        expected = base64.b64decode(parts[5] + "=" * (-len(parts[5]) % 4))
    except Exception:  # noqa: BLE001 - base64 解码失败一律按不通过
        return False
    if len(salt) != ARGON2_SALT_BYTES or len(expected) != ARGON2_KEY_BYTES:
        return False
    try:
        actual = argon2_hash_raw(
            password.encode("utf-8"),
            salt,
            time_cost=time_cost,
            memory_cost=memory_cost,
            parallelism=parallelism,
            hash_len=len(expected),
            type=Argon2Type.ID,
        )
    except Exception:  # noqa: BLE001
        return False
    return hmac.compare_digest(actual, expected)


def _verify_bcrypt(password: str, stored: str) -> bool:
    if bcrypt is None:
        raise SiteDbUnavailable("bcrypt 依赖没装，没法校验站点密码")
    try:
        return bcrypt.checkpw(password.encode("utf-8"), stored.encode("utf-8"))
    except (ValueError, TypeError):
        return False


def _verify_site_password(password: str, stored: str) -> bool:
    kind = _password_hash_kind(stored)
    if kind == "argon2id":
        return _verify_argon2id(password, stored)
    if kind == "bcrypt":
        return _verify_bcrypt(password, stored)
    return False


def _site_user_tokens(user_id: int, enabled_only: bool = True) -> list[dict]:
    sql = f"SELECT {SITE_TOKEN_COLUMNS} FROM tokens WHERE user_id = %s AND deleted_at IS NULL"
    if enabled_only:
        sql += " AND status = 1"
    sql += " ORDER BY id"
    return _site_rows(sql, (user_id,))


def _site_token_counts() -> dict:
    rows = _site_rows(
        "SELECT user_id, COUNT(*) AS c FROM tokens "
        "WHERE deleted_at IS NULL AND status = 1 GROUP BY user_id"
    )
    counts: dict = {}
    for row in rows:
        try:
            counts[int(row.get("user_id") or 0)] = int(row.get("c") or 0)
        except (TypeError, ValueError):
            continue
    return counts


def _site_users(keyword: str = "", limit: int = MAX_USERS) -> list[dict]:
    if keyword:
        rows = _site_rows(
            f"SELECT {SITE_USER_COLUMNS} FROM users "
            "WHERE deleted_at IS NULL AND username LIKE %s ORDER BY id LIMIT %s",
            (f"%{keyword}%", limit),
        )
    else:
        rows = _site_rows(
            f"SELECT {SITE_USER_COLUMNS} FROM users WHERE deleted_at IS NULL ORDER BY id LIMIT %s",
            (limit,),
        )
    counts = _site_token_counts()
    for row in rows:
        try:
            row["token_count"] = counts.get(int(row.get("id") or 0), 0)
        except (TypeError, ValueError):
            row["token_count"] = 0
    return rows


def _site_users_search(keyword: str, limit: int = 50) -> list[dict]:
    """添加账号时的搜索：账号或名称模糊匹配（不含 password 列）。"""
    if keyword:
        rows = _site_rows(
            f"SELECT {SITE_USER_LIST_COLUMNS} FROM users "
            "WHERE deleted_at IS NULL AND (username LIKE %s OR display_name LIKE %s) "
            "ORDER BY id LIMIT %s",
            (f"%{keyword}%", f"%{keyword}%", limit),
        )
    else:
        rows = _site_rows(
            f"SELECT {SITE_USER_LIST_COLUMNS} FROM users "
            "WHERE deleted_at IS NULL ORDER BY id LIMIT %s",
            (limit,),
        )
    counts = _site_token_counts()
    for row in rows:
        try:
            row["token_count"] = counts.get(int(row.get("id") or 0), 0)
        except (TypeError, ValueError):
            row["token_count"] = 0
    return rows


def _role_label(role: object) -> str:
    try:
        value = int(role or 0)
    except (TypeError, ValueError):
        value = 0
    return ROLE_ADMIN if value >= SITE_ROLE_ADMIN else ROLE_USER


def _site_status(user: dict) -> int:
    try:
        return int(user.get("status") or 0)
    except (TypeError, ValueError):
        return 0


def _public_site_user(user: dict) -> dict:
    """对外视图：带用户 Token（运营/客户端后续接口要用），但绝不含 password 列。"""
    return {
        "id": int(user.get("id") or 0),
        "username": str(user.get("username") or ""),
        "display_name": str(user.get("display_name") or ""),
        "role": _role_label(user.get("role")),
        "site_role": int(user.get("role") or 0),
        "status": _site_status(user),
        "status_text": "启用" if _site_status(user) == SITE_USER_STATUS_ENABLED else "禁用",
        "group": str(user.get("group") or ""),
        "quota": int(user.get("quota") or 0),
        "access_token": str(user.get("access_token") or ""),
        "token_count": int(user.get("token_count") or 0),
    }


def _public_site_token(row: dict) -> dict:
    return {
        "id": int(row.get("id") or 0),
        "name": str(row.get("name") or ""),
        "key": str(row.get("key") or ""),
        "group": str(row.get("group") or ""),
        "remain_quota": int(row.get("remain_quota") or 0),
        "unlimited_quota": bool(row.get("unlimited_quota")),
        "expired_time": int(row.get("expired_time") or -1),
        "accessed_time": int(row.get("accessed_time") or 0),
    }


def _published_plugin_versions() -> dict:
    """市场清单里这两个插件的已发布版本（5 分钟缓存；读不到就给空 dict）。"""
    now = time.time()
    cached = _published_versions_cache
    if cached["data"] and now - float(cached["at"] or 0) < 300:
        return dict(cached["data"])
    versions: dict = {}
    for plugin_id in PLUGIN_IDS:
        url = f"{MARKET_BASE}/{plugin_id}/manifest.json"
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except Exception:  # noqa: BLE001 - 取不到就不显示版本
            continue
        for item in payload.get("plugins") or []:
            if str(item.get("plugin_id") or "") != plugin_id:
                continue
            version = str(item.get("version") or "").strip()
            if version:
                versions[plugin_id] = version
        if plugin_id not in versions:
            bundle = str((payload.get("bundle") or {}).get("download_url") or "")
            match = re.search(r"-(\d+\.\d+\.\d+)\.zip$", bundle)
            if match:
                versions[plugin_id] = match.group(1)
    if versions:
        cached["at"] = now
        cached["data"] = dict(versions)
    return versions


def _verify_site_login(identifier: str, password: str) -> tuple:
    """账号（或邮箱）+ 站点登录密码 → (用户, 密钥列表)。

    凭证不对给 (None, [])；站点侧用不了（连不上 / 依赖缺失 / 密码格式不认识）抛 SiteDbUnavailable。
    """
    name = str(identifier or "").strip()
    secret = str(password or "")
    if not name or not secret:
        return None, []
    user = _site_user_by_login(name)
    if not user:
        return None, []
    stored = str(user.get("password") or "")
    if _password_hash_kind(stored) == "unknown":
        raise SiteDbUnavailable("站点这个账号的密码既不是 argon2id 也不是 bcrypt，本站不认识")
    if not _verify_site_password(secret, stored):
        return None, []
    if _site_status(user) != SITE_USER_STATUS_ENABLED:
        return None, []
    return user, _site_user_tokens(int(user.get("id") or 0))


_login_lock = threading.Lock()
_login_failures: dict = {}


def _login_throttled(ip: str) -> bool:
    now = time.time()
    with _login_lock:
        stamps = [t for t in _login_failures.get(ip, []) if now - t < LOGIN_FAILURE_WINDOW]
        _login_failures[ip] = stamps
        return len(stamps) >= LOGIN_MAX_FAILURES


def _login_record_failure(ip: str) -> None:
    now = time.time()
    with _login_lock:
        stamps = [t for t in _login_failures.get(ip, []) if now - t < LOGIN_FAILURE_WINDOW]
        stamps.append(now)
        _login_failures[ip] = stamps


def _login_clear(ip: str) -> None:
    with _login_lock:
        _login_failures.pop(ip, None)


_sessions_lock = threading.RLock()  # 可重入：加锁函数内部还会再调 _sessions()
_sessions_cache: dict | None = None


def _load_sessions() -> dict:
    try:
        if SESSIONS_PATH.exists():
            raw = json.loads(SESSIONS_PATH.read_text(encoding="utf-8"))
            sessions = raw.get("sessions")
            if isinstance(sessions, dict):
                return {k: v for k, v in sessions.items() if isinstance(v, dict)}
    except (OSError, ValueError, TypeError):
        pass
    return {}


def _persist_sessions(sessions: dict) -> None:
    SESSIONS_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "sessions": sessions}
    tmp = SESSIONS_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, SESSIONS_PATH)


def _sessions() -> dict:
    """内存缓存 + 过期清理（每次访问顺手剔除过期会话）。"""
    global _sessions_cache
    with _sessions_lock:
        if _sessions_cache is None:
            _sessions_cache = _load_sessions()
        now = time.time()
        expired = [k for k, v in _sessions_cache.items() if float(v.get("expires_at") or 0) <= now]
        for token in expired:
            _sessions_cache.pop(token, None)
        if expired:
            _persist_sessions(_sessions_cache)
        return _sessions_cache


def _create_session(username: str, role: str) -> dict:
    now = time.time()
    entry = {
        "username": username,
        "role": role if role in ROLES else ROLE_USER,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "expires_at": now + SESSION_TTL_SECONDS,
    }
    token = secrets.token_urlsafe(32)
    with _sessions_lock:
        sessions = _sessions()
        sessions[token] = entry
        _persist_sessions(sessions)
    return {"token": token, **entry}


def _get_session(token: str) -> dict | None:
    if not token:
        return None
    entry = _sessions().get(token)
    if not entry:
        return None
    if float(entry.get("expires_at") or 0) <= time.time():
        _delete_session(token)
        return None
    return entry


def _delete_session(token: str) -> None:
    if not token:
        return
    with _sessions_lock:
        sessions = _sessions()
        if sessions.pop(token, None) is not None:
            _persist_sessions(sessions)


def _delete_user_sessions(username: str) -> None:
    with _sessions_lock:
        sessions = _sessions()
        doomed = [k for k, v in sessions.items() if str(v.get("username") or "") == username]
        for token in doomed:
            sessions.pop(token, None)
        if doomed:
            _persist_sessions(sessions)


def _new_user_entry(username: str, password: str, role: str, video_token: str, image_token: str) -> dict:
    salt, digest = _hash_password(password)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return {
        "username": username,
        "role": role if role in ROLES else ROLE_USER,
        "salt": salt,
        "password_hash": digest,
        "video_token": video_token,
        "image_token": image_token,
        "created_at": now,
        "updated_at": now,
    }


# NewAPI 渠道类型编号 -> 名称（只列本项目会用到的）
CHANNEL_TYPE_NAMES = {
    45: "VolcEngine",
    48: "xAI",
    54: "Doubao",
    61: "任务插件渠道(JS 插件)",
    10012: "定制-MiniMax-H3",
    10013: "定制-腾讯云-H3",
}

_SEEDANCE_SHAPE = {
    "family": "Seedance 2.0/2.5",
    "protocol": "POST /v1/video/generations",
    "query": "GET /v1/video/generations/<task_id>",
    "resolutions": ["720p"],
    "default_resolution": "720p",
    "duration": "5 / 10 / 15 秒，不计价差异；插件固定 15 秒",
    "fixed_seconds": 15,
    "ratio": ["16:9", "9:16"],
    "reference_images": "最多 9 张，字段 image_urls[]",
    "channel_types": ["任务插件渠道(sora 任务插件)"],
    "channel_type_ids": [61],
}

_GROK_SHAPE = {
    "family": "xAI Grok Imagine",
    "protocol": "POST /v1/video/generations",
    "query": "GET /v1/video/generations/<task_id>",
    "resolutions": ["480p", "720p", "1080p"],
    "default_resolution": "720p",
    "duration": "1-15 秒；插件固定 15 秒",
    "fixed_seconds": 15,
    "ratio": ["1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "21:9", "5:2"],
    "reference_images": "1 张走 image；多张走 reference_images[]",
    "channel_types": ["任务插件渠道(grok-video 插件)"],
    "channel_type_ids": [61],
}

_H3_SHAPE = {
    "family": "MiniMax H3",
    "protocol": "POST /v2/video_generation",
    "query": "GET /v2/query/video_generation/<task_id>",
    "resolutions": ["480P", "576", "720P", "720P-Pro", "768P", "1080P", "2K"],
    "default_resolution": "768P",
    "duration": "4-15 秒；插件固定 15 秒",
    "fixed_seconds": 15,
    "ratio": ["adaptive", "21:9", "16:9", "4:3", "1:1", "3:4", "9:16"],
    "reference_images": "最多 9 张，content[] 里 role=reference_image",
    "channel_types": ["定制-MiniMax-H3", "定制-腾讯云-H3"],
    "channel_type_ids": [10012, 10013],
}

MODEL_CATALOG = [
    {"model": "sp-sd-2.0-mini-720p", **_SEEDANCE_SHAPE},
    {"model": "sp-sd-2.0-fast-720p", **_SEEDANCE_SHAPE},
    {"model": "sp-sd-2.0-720p", **_SEEDANCE_SHAPE},
    {"model": "sp-sd-2.5-720p", **_SEEDANCE_SHAPE},
    {"model": "grok-imagine-video-1.5", **_GROK_SHAPE},
    {"model": "grok-imagine-video", **_GROK_SHAPE},
    {"model": "MiniMax-H3", **_H3_SHAPE},
    {"model": "MiniMax-H3-Turbo", **_H3_SHAPE},
    {"model": "MiniMax-H3-Flash", **_H3_SHAPE},
]

_catalog_cache: dict = {"at": 0.0, "payload": None}

# Never persist anything that looks like a credential, even if a client sends it.
_SECRET_KEYWORDS = ("key", "token", "password", "secret", "authorization", "bearer")

ALLOWED_EXTENSIONS = {
    "png": "png",
    "jpg": "jpg",
    "jpeg": "jpg",
    "webp": "webp",
    "bmp": "bmp",
    "gif": "gif",
}


def _valid_image_header(data: bytes, extension: str) -> bool:
    if extension == "png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if extension == "jpg":
        return data.startswith(b"\xff\xd8\xff")
    if extension == "webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if extension == "bmp":
        return data.startswith(b"BM")
    if extension == "gif":
        return data.startswith((b"GIF87a", b"GIF89a"))
    return False


def _validate_api_key(authorization: str) -> bool:
    if not authorization or not authorization.lower().startswith("bearer "):
        return False
    request = urllib.request.Request(
        f"{NEWAPI_BASE}/v1/models",
        headers={"Authorization": authorization, "Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return 200 <= response.status < 300
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError):
        return False


def _key_fingerprint(authorization: str) -> str:
    parts = str(authorization or "").split(" ", 1)
    token = parts[1].strip() if len(parts) == 2 else ""
    if not token:
        return ""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]


_QUERY_RE = re.compile(r"\?[^\s\"]*")


def _redact_query(text: str) -> str:
    """日志里不出现查询串：?token= / ?session= 这类凭证不该落进容器日志。"""
    return _QUERY_RE.sub("?[redacted]", str(text))


def _sanitize_record(payload: dict) -> dict:
    clean: dict = {}
    for key, value in payload.items():
        if not isinstance(key, str):
            continue
        lowered = key.lower()
        if any(word in lowered for word in _SECRET_KEYWORDS):
            continue
        clean[key] = value
    prompt = clean.get("prompt")
    if isinstance(prompt, str) and len(prompt) > MAX_PROMPT_CHARS:
        clean["prompt"] = prompt[:MAX_PROMPT_CHARS]
        clean["prompt_truncated"] = True
    error = clean.get("error")
    if isinstance(error, str) and len(error) > 1000:
        clean["error"] = error[:1000]
    return clean


def _record_path(day: str) -> Path:
    return RECORD_DIR / f"records-{day}.jsonl"


def _append_record(record: dict) -> str:
    RECORD_DIR.mkdir(parents=True, exist_ok=True)
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    path = _record_path(day)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    return day


def _read_records(day: str, limit: int, query: str) -> list[dict]:
    path = _record_path(day)
    if not path.exists():
        return []
    rows: list[dict] = []
    needle = query.strip().lower()
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            if needle:
                haystack = " ".join(
                    str(row.get(field, ""))
                    for field in ("prompt", "model", "task_id", "status", "error")
                ).lower()
                if needle not in haystack:
                    continue
            rows.append(row)
    if limit > 0:
        rows = rows[-limit:]
    return rows


def _available_days() -> list[str]:
    if not RECORD_DIR.exists():
        return []
    days = []
    for path in RECORD_DIR.glob("records-*.jsonl"):
        name = path.stem
        if "-" in name:
            days.append(name.split("-", 1)[1])
    return sorted(set(days), reverse=True)


def _read_all_records(limit: int, query: str) -> list[dict]:
    rows: list[dict] = []
    for day in sorted(_available_days()):
        rows.extend(_read_records(day, 0, query))
    if limit > 0:
        rows = rows[-limit:]
    return rows


def _cleanup_records() -> None:
    if not RECORD_DIR.exists():
        return
    cutoff = time.time() - RECORD_MAX_AGE_DAYS * 86400
    for path in RECORD_DIR.glob("records-*.jsonl"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError:
            continue


def _site_model_state(models: list[str]) -> dict[str, Any] | None:
    """只读查询 NewAPI 数据库，拿到模型对应的分组与渠道状态。"""
    if not (pymysql and DB_HOST and DB_USER and models):
        return None
    try:
        conn = pymysql.connect(
            host=DB_HOST,
            port=DB_PORT,
            user=DB_USER,
            password=DB_PASSWORD,
            database=DB_NAME,
            charset="utf8mb4",
            connect_timeout=3,
            read_timeout=5,
        )
    except Exception:
        return None
    try:
        with conn.cursor() as cur:
            placeholders = ",".join(["%s"] * len(models))
            cur.execute(
                "SELECT `group`, model, channel_id, enabled FROM abilities "
                f"WHERE model IN ({placeholders})",
                models,
            )
            abilities = cur.fetchall()
            channel_ids = sorted({int(row[2]) for row in abilities if row[2]})
            channels: list = []
            if channel_ids:
                ph = ",".join(["%s"] * len(channel_ids))
                cur.execute(
                    "SELECT id, type, status, COALESCE(balance, 0), name FROM channels "
                    f"WHERE id IN ({ph})",
                    channel_ids,
                )
                channels = cur.fetchall()
    except Exception:
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass

    chan_map: dict[int, dict] = {}
    for cid, ctype, status, balance, name in channels:
        chan_map[int(cid)] = {
            "id": int(cid),
            "type": int(ctype),
            "type_name": CHANNEL_TYPE_NAMES.get(int(ctype), f"类型 {int(ctype)}"),
            "status_text": {1: "启用", 2: "手动禁用", 3: "自动禁用"}.get(
                int(status), f"状态 {int(status)}"
            ),
            "balance": float(balance or 0),
            "name": name or "",
        }

    abilities_map: dict[str, dict[int, dict]] = {}
    for group, model, channel_id, enabled in abilities:
        entry = abilities_map.setdefault(str(model), {})
        info = entry.setdefault(int(channel_id), {"enabled": bool(enabled), "groups": []})
        if group:
            info["groups"].append(str(group))
    return {"channels": chan_map, "abilities": abilities_map}


def _build_catalog(force: bool = False) -> dict[str, Any]:
    now = time.time()
    cached = _catalog_cache.get("payload")
    if cached and not force and now - float(_catalog_cache.get("at") or 0) < CATALOG_CACHE_SECONDS:
        return cached

    config = _load_models()
    entries = config["models"]
    state = _site_model_state([item["model"] for item in entries])
    rows: list[dict] = []
    for item in entries:
        adapter = ADAPTERS.get(item["adapter"], {})
        row = dict(item)
        row["adapter_label"] = adapter.get("label", "")
        row["endpoint"] = adapter.get("endpoint", "")
        row["query"] = adapter.get("query", "")
        row["params"] = adapter.get("params", "")
        row["family"] = adapter.get("usage", "")
        site = {"live": bool(state), "groups": [], "channels": [], "usable": False, "notes": []}
        if state:
            chan_entries = state["abilities"].get(item["model"], {})
            groups: set[str] = set()
            for cid, info in sorted(chan_entries.items()):
                chan = state["channels"].get(cid, {})
                for group in info["groups"]:
                    groups.add(group)
                site["channels"].append(
                    {
                        "id": cid,
                        "group": ", ".join(sorted(set(info["groups"]))),
                        "ability_enabled": info["enabled"],
                        "type_name": chan.get("type_name", f"渠道 {cid}"),
                        "status_text": chan.get("status_text", "未知"),
                        "balance": chan.get("balance", 0),
                    }
                )
            site["groups"] = sorted(groups)
            # 只报配置事实：余额字段在这些渠道上并不可靠（Seedance 渠道余额同样是 0 但可用），
            # 所以不用它推断可用性，只标出"明显没开"的情况。
            enabled_channels = [
                c for c in site["channels"]
                if c["ability_enabled"] and c["status_text"] == "启用"
            ]
            site["usable"] = bool(enabled_channels)
            if not site["channels"]:
                site["notes"].append("站点没有给这个模型配置渠道")
            elif not enabled_channels:
                site["notes"].append("渠道未启用或该模型能力被禁用")
        else:
            site["notes"].append("未配置数据库只读账号，只显示静态能力")
        row["site"] = site
        rows.append(row)

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "live": bool(state),
        "updated_at": config.get("updated_at", ""),
        "adapters": ADAPTERS,
        "models": rows,
    }
    _catalog_cache["at"] = now
    _catalog_cache["payload"] = payload
    return payload


def _cleanup_expired() -> None:
    cutoff = time.time() - MAX_AGE_HOURS * 3600
    root = UPLOAD_DIR / UPLOAD_SUBDIR
    if not root.exists():
        return
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError:
            continue
    for path in sorted(root.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        if path.is_dir():
            try:
                path.rmdir()
            except OSError:
                continue


def _cleanup_loop() -> None:
    while True:
        _cleanup_expired()
        _cleanup_records()
        time.sleep(60)


class UploadHandler(BaseHTTPRequestHandler):
    server_version = "BurnCloudUpload/1.0"

    # 浏览器的跨域直连（字字动画 渲染进程 fetch 本站登录口）要先过 CORS：
    # 统一给所有响应补 CORS 头，并单独处理 OPTIONS 预检。
    def end_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, Authorization, X-Record-Token, X-Admin-Token, X-Session",
        )
        self.send_header("Access-Control-Max-Age", "86400")
        super().end_headers()

    def do_OPTIONS(self) -> None:  # noqa: N802 (BaseHTTPRequestHandler 约定)
        self.send_response(HTTPStatus.NO_CONTENT)
        self.end_headers()

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _path(self) -> str:
        return urllib.parse.urlparse(self.path).path

    def _query(self) -> dict[str, list[str]]:
        return urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)

    def _read_json(self, max_bytes: int):
        """读 JSON 请求体；出错时已回复响应并返回 None。"""
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > max_bytes:
            self._json(HTTPStatus.BAD_REQUEST, {"success": False, "message": "invalid body size"})
            return None
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._json(HTTPStatus.BAD_REQUEST, {"success": False, "message": "invalid json"})
            return None

    def _session_token(self) -> str:
        raw = str(self.headers.get("X-Session") or "").strip()
        if raw:
            return raw
        values = self._query().get("session") or []
        return values[0].strip() if values else ""

    def _session(self) -> dict | None:
        return _get_session(self._session_token())

    def _admin_ok(self, write: bool = False) -> bool:
        """读用查看口令；写优先管理口令，但也接受查看口令。

        运营只需要记一个口令：页面上填的那个既能查看也能保存。
        另外：管理员账号登录拿到的会话，读/写都放行（普通用户会话不行）。
        """
        provided = str(self.headers.get("X-Record-Token") or "").strip()
        if not provided:
            values = self._query().get("token") or []
            provided = values[0].strip() if values else ""
        if provided:
            expected = (ADMIN_TOKEN, RECORD_TOKEN) if write else (RECORD_TOKEN,)
            if any(
                candidate and hmac.compare_digest(provided, candidate) for candidate in expected
            ):
                return True
        session = self._session()
        return bool(session and session.get("role") == ROLE_ADMIN)

    def do_GET(self) -> None:
        path = self._path()
        if path == "/v1/plugin/models":
            self._handle_plugin_models()
            return
        if path == "/v1/plugin/me":
            self._handle_plugin_me()
            return
        if path == "/v1/plugin/versions":
            self._json(HTTPStatus.OK, {"success": True, "data": _published_plugin_versions()})
            return
        if path == "/v1/plugin/llm-credential":
            self._handle_llm_credential_client()
            return
        if path == "/api/plugin/me":
            self._handle_me()
            return
        if path == "/api/plugin/my-tokens":
            self._handle_my_tokens()
            return
        if path == "/api/plugin/users":
            self._handle_users_get()
            return
        if path not in {
            "/api/plugin/records",
            "/api/plugin/records/days",
            "/api/plugin/models",
            "/api/plugin/llm-credential",
            "/api/plugin/user-tokens",
            "/api/plugin/llm-accounts",
            "/api/plugin/site-users",
        }:
            self._json(HTTPStatus.NOT_FOUND, {"success": False, "message": "not found"})
            return
        if not self._admin_ok():
            self._json(HTTPStatus.UNAUTHORIZED, {"success": False, "message": "unauthorized"})
            return
        if path == "/api/plugin/llm-credential":
            self._handle_llm_credential_get()
            return
        if path == "/api/plugin/user-tokens":
            self._handle_user_tokens_get()
            return
        if path == "/api/plugin/llm-accounts":
            self._handle_llm_accounts_get()
            return
        if path == "/api/plugin/site-users":
            self._handle_site_users_get()
            return
        if path == "/api/plugin/models":
            refresh = (self._query().get("refresh") or [""])[0].strip().lower()
            catalog = _build_catalog(refresh in {"1", "true", "yes", "on"})
            self._json(HTTPStatus.OK, {"success": True, "data": catalog})
            return
        if path.endswith("/days"):
            self._json(
                HTTPStatus.OK,
                {"success": True, "data": {"days": _available_days()}},
            )
            return

        query = self._query()
        raw_day = (query.get("date") or [""])[0].strip()
        try:
            limit = int((query.get("limit") or ["500"])[0])
        except ValueError:
            limit = 500
        limit = max(1, min(limit, 20000))
        needle = (query.get("q") or [""])[0]

        if raw_day.lower() in {"all", "*"}:
            rows = _read_all_records(limit, needle)
            date_label = "all"
        else:
            if not raw_day:
                raw_day = datetime.now(timezone.utc).strftime("%Y%m%d")
            compact = raw_day.replace("-", "")
            if len(compact) != 8 or not compact.isdigit():
                self._json(HTTPStatus.BAD_REQUEST, {"success": False, "message": "invalid date"})
                return
            rows = _read_records(compact, limit, needle)
            date_label = f"{compact[:4]}-{compact[4:6]}-{compact[6:]}"

        lines = [str(row.get("status", "")) for row in rows]
        self._json(
            HTTPStatus.OK,
            {
                "success": True,
                "data": {
                    "date": date_label,
                    "days": _available_days(),
                    "count": len(rows),
                    "success_count": lines.count("success"),
                    "failed_count": lines.count("failed"),
                    "records": rows,
                },
            },
        )

    def do_POST(self) -> None:
        path = self._path()
        if path == "/api/plugin/login":
            self._handle_login()
            return
        if path == "/api/plugin/logout":
            self._handle_logout()
            return
        if path == "/v1/plugin/login":
            self._handle_plugin_login()
            return
        if path == "/api/plugin/llm-credential":
            self._handle_llm_credential_save()
            return
        if path == "/api/plugin/llm-accounts":
            self._handle_llm_accounts_post()
            return
        if path == "/api/plugin/models":
            self._handle_models_save()
            return
        if path == "/v1/plugin/records":
            self._handle_records()
            return
        if path != "/v1/uploads":
            self._json(HTTPStatus.NOT_FOUND, {"success": False, "message": "not found"})
            return
        self._handle_upload()

    def _handle_plugin_models(self) -> None:
        """给插件用的只读清单（Bearer 用户密钥），只返回已启用的模型。

        `?kind=image|video` 取对应类型；不带 kind 时只回视频，
        保证线上老版本视频插件不会看到图片模型。
        `?kind=image&public=1` 允许匿名只读：图片插件的用户令牌属于**上游站点**，
        在本站校验不了，所以图片清单公开（只有模型名/尺寸/质量/张数上限）。
        """
        query = self._query()
        raw_kind = (query.get("kind") or [""])[0].strip().lower()
        want_kind = raw_kind if raw_kind in MODEL_KINDS else "video"
        public_read = (query.get("public") or [""])[0].strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        if not (public_read and want_kind == "image") and not _validate_api_key(
            self.headers.get("Authorization", "")
        ):
            self._json(HTTPStatus.UNAUTHORIZED, {"success": False, "message": "Invalid token"})
            return
        config = _load_models()
        models = [
            {
                "model": item["model"],
                "display_name": item["display_name"],
                "kind": item["kind"],
                "adapter": item["adapter"],
                "resolutions": item["resolutions"],
                "default_resolution": item["default_resolution"],
                "duration": item["duration"],
                "durations": item["durations"],
                "ratios": item["ratios"],
                "reference_limit": item["reference_limit"],
                "sizes": item["sizes"],
                "default_size": item["default_size"],
                "qualities": item["qualities"],
                "max_images": item["max_images"],
            }
            for item in config["models"]
            if item["enabled"] and item["kind"] == want_kind
        ]
        data: dict[str, Any] = {
            "kind": want_kind,
            "models": models,
            "updated_at": config.get("updated_at", ""),
        }
        self._json(HTTPStatus.OK, {"success": True, "data": data})

    # ---- 登录 / 用户（账号只读复用站点，不落地第二份）----

    def _client_ip(self) -> str:
        return str(self.headers.get("X-Real-IP") or "").strip() or self.client_address[0]

    def _login_credentials(self, payload: dict) -> tuple:
        """登录字段：账号 + 站点登录密码。"""
        return str(payload.get("username") or "").strip(), str(payload.get("password") or "")

    def _handle_login(self) -> None:
        """控制台登录：站点账号 + 站点密码 → 本站会话。

        只读比对站点库里的密码哈希；**不调用站点的登录接口**，也不会在站点上留下登录会话。
        """
        payload = self._read_json(MAX_RECORD_BYTES)
        if payload is None:
            return
        if not isinstance(payload, dict):
            self._json(HTTPStatus.BAD_REQUEST, {"success": False, "message": "object required"})
            return
        username, password = self._login_credentials(payload)
        if not username or not password:
            self._json(HTTPStatus.BAD_REQUEST, {"success": False, "message": "账号和密码必填"})
            return
        ip = self._client_ip()
        if _login_throttled(ip):
            self._json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"success": False, "message": "尝试过于频繁，请稍后再试"},
            )
            return
        try:
            user, _tokens = _verify_site_login(username, password)
        except SiteDbUnavailable as exc:
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"success": False, "message": f"站点账号库用不了：{exc}"},
            )
            return
        if not user:
            _login_record_failure(ip)
            self._json(HTTPStatus.UNAUTHORIZED, {"success": False, "message": "账号或密码不正确"})
            return
        _login_clear(ip)
        profile = _public_site_user(user)
        session = _create_session(profile["username"], profile["role"])
        self._json(
            HTTPStatus.OK,
            {
                "success": True,
                "message": "登录成功",
                "data": {
                    "token": session["token"],
                    "username": profile["username"],
                    "role": profile["role"],
                    "group": profile["group"],
                    "access_token": profile["access_token"],
                    "expires_at": session["expires_at"],
                },
            },
        )

    def _handle_plugin_login(self) -> None:
        """给「字字动画」用的登录接口：站点账号 + 站点密码 → 站点地址 + 该账号的 API 密钥。

        同样只读比对站点库，不发本站会话：客户端直接拿返回的密钥去调 apihk 的接口。
        """
        payload = self._read_json(MAX_RECORD_BYTES)
        if payload is None:
            return
        if not isinstance(payload, dict):
            self._json(HTTPStatus.BAD_REQUEST, {"success": False, "message": "object required"})
            return
        username, password = self._login_credentials(payload)
        if not username or not password:
            self._json(HTTPStatus.BAD_REQUEST, {"success": False, "message": "账号和密码必填"})
            return
        ip = self._client_ip()
        if _login_throttled(ip):
            self._json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"success": False, "message": "尝试过于频繁，请稍后再试"},
            )
            return
        try:
            user, tokens = _verify_site_login(username, password)
        except SiteDbUnavailable as exc:
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"success": False, "message": f"站点账号库用不了：{exc}"},
            )
            return
        if not user:
            _login_record_failure(ip)
            self._json(HTTPStatus.UNAUTHORIZED, {"success": False, "message": "账号或密码不正确"})
            return
        _login_clear(ip)
        profile = _public_site_user(user)
        self._json(
            HTTPStatus.OK,
            {
                "success": True,
                "message": "登录成功",
                "data": {
                    "username": profile["username"],
                    "role": profile["role"],
                    "group": profile["group"],
                    "quota": profile["quota"],
                    "access_token": profile["access_token"],
                    "api_base": PUBLIC_BASE,
                    "tokens": [_public_site_token(row) for row in tokens],
                },
            },
        )
    def _handle_plugin_me(self) -> None:
        """给「字字动画」用的账号信息：用户 Token 鉴权，返回账号名 + 余额（额度原值）。

        只读站点库；用户 Token 不对 / 账号停用或被软删一律 401，不区分原因。
        """
        auth = str(self.headers.get("Authorization") or "").strip()
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not token or len(token) > 128:
            self._json(HTTPStatus.UNAUTHORIZED, {"success": False, "message": "登录已失效"})
            return
        try:
            user = _site_user_by_access_token(token)
        except SiteDbUnavailable as exc:
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"success": False, "message": f"站点账号库用不了：{exc}"},
            )
            return
        if not user or _site_status(user) != SITE_USER_STATUS_ENABLED:
            self._json(HTTPStatus.UNAUTHORIZED, {"success": False, "message": "登录已失效"})
            return
        profile = _public_site_user(user)
        self._json(
            HTTPStatus.OK,
            {
                "success": True,
                "data": {
                    "username": profile["username"],
                    "display_name": profile["display_name"],
                    "group": profile["group"],
                    "quota": profile["quota"],
                    "balance": round(profile["quota"] / QUOTA_PER_UNIT, 2),
                },
            },
        )

    # ---- 客户端大语言模型配置（用户管理页配，客户端登录后取）----

    def _handle_llm_credential_get(self) -> None:
        """管理员读某个账号的「大语言模型」配置（用户管理页编辑用）。"""
        if not self._admin_ok():
            self._json(HTTPStatus.UNAUTHORIZED, {"success": False, "message": "unauthorized"})
            return
        username = (self._query().get("user") or [""])[0].strip()
        if not username:
            self._json(HTTPStatus.BAD_REQUEST, {"success": False, "message": "user required"})
            return
        entry = _llm_credentials().get(username) or {}
        self._json(
            HTTPStatus.OK,
            {
                "success": True,
                "data": {
                    "user": username,
                    "token_id": int(entry.get("token_id") or 0),
                    "token_name": str(entry.get("token_name") or ""),
                    "model": str(entry.get("model") or ""),
                    "base_url": LLM_BASE_URL,
                    "configured": bool(_llm_entry(username)),
                    "updated_at": str(entry.get("updated_at") or ""),
                },
            },
        )

    def _handle_user_tokens_get(self) -> None:
        """管理员看某个账号在站点上的密钥清单（给「选一把密钥」的下拉用）。

        只回名称 / 分组 / 尾号，**不回完整 key**：密钥明细仍旧只在站点后台看。
        """
        if not self._admin_ok():
            self._json(HTTPStatus.UNAUTHORIZED, {"success": False, "message": "unauthorized"})
            return
        username = (self._query().get("user") or [""])[0].strip()
        if not username:
            self._json(HTTPStatus.BAD_REQUEST, {"success": False, "message": "user required"})
            return
        try:
            user = _site_user_by_name(username)
            tokens = _site_user_tokens(int(user.get("id") or 0)) if user else []
        except (SiteDbUnavailable, TypeError, ValueError) as exc:
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"success": False, "message": f"站点账号库用不了：{exc}"},
            )
            return
        if not user:
            self._json(HTTPStatus.NOT_FOUND, {"success": False, "message": "账号不存在"})
            return
        now = int(time.time())
        items = []
        for row in tokens:
            expired_time = int(row.get("expired_time") or -1)
            items.append(
                {
                    "id": int(row.get("id") or 0),
                    "name": str(row.get("name") or ""),
                    "key_masked": _mask_key(row.get("key")),
                    "group": str(row.get("group") or ""),
                    "remain_quota": int(row.get("remain_quota") or 0),
                    "unlimited_quota": bool(row.get("unlimited_quota")),
                    "expired_time": expired_time,
                    "expired": expired_time > 0 and expired_time < now,
                }
            )
        self._json(
            HTTPStatus.OK,
            {"success": True, "data": {"user": username, "count": len(items), "tokens": items}},
        )

    # ---- 账号名单（只处理「已添加」的账号，不再默认带出全站用户）----

    def _handle_llm_accounts_get(self) -> None:
        """我们这边的账号名单：只有添加过的才在这里。"""
        if not self._admin_ok():
            self._json(HTTPStatus.UNAUTHORIZED, {"success": False, "message": "unauthorized"})
            return
        names = _llm_account_names()
        site_ok = True
        index: dict = {}
        try:
            index = {str(row.get("username") or ""): row for row in _site_users("", MAX_USERS)}
        except SiteDbUnavailable:
            site_ok = False
        accounts = []
        for name in names:
            user = index.get(name)
            entry = _llm_credentials().get(name) or {}
            row = _public_site_user(user) if user else {
                "id": 0, "username": name, "display_name": "", "role": ROLE_USER, "site_role": 0,
                "status": 0, "status_text": "站点上已不存在", "group": "", "quota": 0,
                "access_token": "", "token_count": 0,
            }
            row["on_site"] = bool(user)
            row["llm"] = _llm_summary(name)
            row["added_at"] = str(entry.get("added_at") or "")
            row["updated_at"] = str(entry.get("updated_at") or "")
            accounts.append(row)
        self._json(
            HTTPStatus.OK,
            {
                "success": True,
                "data": {
                    "count": len(accounts),
                    "site_ok": site_ok,
                    "base_url": LLM_BASE_URL,
                    "accounts": accounts,
                },
            },
        )

    def _handle_llm_accounts_post(self) -> None:
        """添加 / 移除名单里的账号（只有加进来才归我们管）。"""
        if not self._admin_ok(write=True):
            self._json(HTTPStatus.UNAUTHORIZED, {"success": False, "message": "unauthorized"})
            return
        payload = self._read_json(MAX_RECORD_BYTES)
        if payload is None:
            return
        if not isinstance(payload, dict):
            self._json(HTTPStatus.BAD_REQUEST, {"success": False, "message": "object required"})
            return
        username = str(payload.get("user") or "").strip()
        action = str(payload.get("action") or "add").strip().lower()
        if not username:
            self._json(HTTPStatus.BAD_REQUEST, {"success": False, "message": "user required"})
            return
        if action not in {"add", "remove"}:
            self._json(HTTPStatus.BAD_REQUEST, {"success": False, "message": "unknown action"})
            return
        if action == "remove":
            removed = _remove_llm_account(username)
            message = f"已移除 {username}" if removed else f"{username} 不在名单里"
            self._json(
                HTTPStatus.OK,
                {"success": True, "message": message, "data": {"user": username, "removed": removed}},
            )
            return
        rows = _llm_credentials()
        if username not in rows and len(rows) >= MAX_LLM_USERS:
            self._json(
                HTTPStatus.BAD_REQUEST,
                {"success": False, "message": f"最多 {MAX_LLM_USERS} 个账号"},
            )
            return
        try:
            user = _site_user_by_name(username)
        except SiteDbUnavailable as exc:
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"success": False, "message": f"站点账号库用不了：{exc}"},
            )
            return
        if not user:
            self._json(HTTPStatus.NOT_FOUND, {"success": False, "message": "站点上没有这个账号"})
            return
        existed = username in rows
        entry = _add_llm_account(username)
        self._json(
            HTTPStatus.OK,
            {
                "success": True,
                "message": f"{username} 已在名单里" if existed else f"已添加 {username}",
                "data": {
                    "user": username,
                    "added": True,
                    "existed": existed,
                    "added_at": str((entry or {}).get("added_at") or ""),
                },
            },
        )

    def _handle_site_users_get(self) -> None:
        """站点账号搜索（「添加账号」的选择框用）；不回 password、不回密钥。"""
        if not self._admin_ok():
            self._json(HTTPStatus.UNAUTHORIZED, {"success": False, "message": "unauthorized"})
            return
        keyword = (self._query().get("q") or [""])[0].strip()
        try:
            users = _site_users_search(keyword)
        except SiteDbUnavailable as exc:
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"success": False, "message": f"站点账号库用不了：{exc}"},
            )
            return
        managed = set(_llm_credentials())
        items = []
        for user in users:
            row = _public_site_user(user)
            row["managed"] = str(row.get("username") or "") in managed
            items.append(row)
        self._json(
            HTTPStatus.OK,
            {"success": True, "data": {"keyword": keyword, "count": len(items), "users": items}},
        )

    def _handle_llm_credential_save(self) -> None:
        """管理员保存某个账号的「大语言模型」配置（key + 模型）。"""
        if not self._admin_ok(write=True):
            self._json(HTTPStatus.UNAUTHORIZED, {"success": False, "message": "unauthorized"})
            return
        payload = self._read_json(MAX_RECORD_BYTES)
        if payload is None:
            return
        if not isinstance(payload, dict):
            self._json(HTTPStatus.BAD_REQUEST, {"success": False, "message": "object required"})
            return
        username = str(payload.get("user") or "").strip()
        if not username:
            self._json(HTTPStatus.BAD_REQUEST, {"success": False, "message": "user required"})
            return
        rows = _llm_credentials()
        if username not in rows and len(rows) >= MAX_LLM_USERS:
            self._json(
                HTTPStatus.BAD_REQUEST,
                {"success": False, "message": f"最多 {MAX_LLM_USERS} 个账号"},
            )
            return
        try:
            token_id = int(payload.get("token_id") or 0)
        except (TypeError, ValueError):
            token_id = 0
        token_name = ""
        if token_id:
            # 只收「这个账号自己的、站点上还启用着的」密钥，避免存进一把不属于他的 key
            try:
                user = _site_user_by_name(username)
                tokens = _site_user_tokens(int(user.get("id") or 0)) if user else []
            except (SiteDbUnavailable, TypeError, ValueError) as exc:
                self._json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"success": False, "message": f"站点账号库用不了：{exc}"},
                )
                return
            match = next((row for row in tokens if int(row.get("id") or 0) == token_id), None)
            if not match:
                self._json(
                    HTTPStatus.BAD_REQUEST,
                    {"success": False, "message": "该账号下没有这把（启用中的）密钥"},
                )
                return
            token_name = str(match.get("name") or "")
        entry = _save_llm_entry(
            username,
            token_id=token_id,
            token_name=token_name,
            api_key=payload.get("api_key"),
            model=payload.get("model"),
        )
        configured = bool(_llm_entry(username))
        message = (
            f"已保存 {username} 的大语言模型配置"
            if configured
            else f"已清除 {username} 的大语言模型配置"
        )
        self._json(
            HTTPStatus.OK,
            {
                "success": True,
                "message": message,
                "data": {
                    "user": username,
                    "configured": configured,
                    "model": (entry or {}).get("model", ""),
                    "updated_at": (entry or {}).get("updated_at", ""),
                },
            },
        )

    def _handle_llm_credential_client(self) -> None:
        """给「字字动画」用：用户 Token 鉴权，返回固定地址 + 该账号的 key 与模型。

        没配过的账号一律 404 —— 客户端收到就保持原样，不覆盖本地已有的设置。
        """
        auth = str(self.headers.get("Authorization") or "").strip()
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not token or len(token) > 128:
            self._json(HTTPStatus.UNAUTHORIZED, {"success": False, "message": "登录已失效"})
            return
        try:
            # 先用用户 Token 认身份；站点上有大量账号没有 access_token，
            # 客户端拿自己任意一把可用密钥来认领「我的配置」也认。
            user = _site_user_by_access_token(token) or _site_user_by_token_key(token)
        except SiteDbUnavailable as exc:
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"success": False, "message": f"站点账号库用不了：{exc}"},
            )
            return
        if not user or _site_status(user) != SITE_USER_STATUS_ENABLED:
            self._json(HTTPStatus.UNAUTHORIZED, {"success": False, "message": "登录已失效"})
            return
        username = str(_public_site_user(user).get("username") or "")
        entry = _llm_entry(username) if LLM_BASE_URL else None
        if not entry:
            self._json(
                HTTPStatus.NOT_FOUND,
                {"success": False, "message": "该账号还没配置大语言模型"},
            )
            return
        api_key = str(entry.get("api_key") or "")
        if entry.get("token_id"):
            # 密钥值每次现取：站点上换过 key / 重建过令牌也不用重新配
            try:
                tokens = _site_user_tokens(int(user.get("id") or 0))
            except (SiteDbUnavailable, TypeError, ValueError) as exc:
                self._json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"success": False, "message": f"站点账号库用不了：{exc}"},
                )
                return
            match = next(
                (row for row in tokens if int(row.get("id") or 0) == int(entry["token_id"])), None
            )
            api_key = str((match or {}).get("key") or "")
            if not api_key:
                self._json(
                    HTTPStatus.NOT_FOUND,
                    {"success": False, "message": "绑定的密钥已失效，请联系管理员重新选择"},
                )
                return
        if not api_key:
            self._json(
                HTTPStatus.NOT_FOUND,
                {"success": False, "message": "该账号还没配置大语言模型"},
            )
            return
        self._json(
            HTTPStatus.OK,
            {
                "success": True,
                "data": {
                    "username": username,
                    "base_url": LLM_BASE_URL,
                    "api_key": api_key,
                    "model": entry["model"],
                    "updated_at": str(entry.get("updated_at") or ""),
                },
            },
        )

    def _handle_logout(self) -> None:
        token = self._session_token()
        if token:
            _delete_session(token)
        self._json(HTTPStatus.OK, {"success": True, "message": "已退出"})

    def _handle_me(self) -> None:
        session = self._session()
        if not session:
            self._json(HTTPStatus.UNAUTHORIZED, {"success": False, "message": "unauthorized"})
            return
        try:
            user = _site_user_by_name(str(session.get("username") or ""))
        except SiteDbUnavailable as exc:
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"success": False, "message": f"站点账号库用不了：{exc}"},
            )
            return
        if not user or _site_status(user) != SITE_USER_STATUS_ENABLED:
            _delete_session(self._session_token())
            self._json(HTTPStatus.UNAUTHORIZED, {"success": False, "message": "账号已失效，请重新登录"})
            return
        profile = _public_site_user(user)
        profile["session_expires_at"] = session.get("expires_at")
        self._json(HTTPStatus.OK, {"success": True, "data": profile})

    def _handle_my_tokens(self) -> None:
        """当前登录账号在站点上的 API 密钥（只读）。"""
        session = self._session()
        if not session:
            self._json(HTTPStatus.UNAUTHORIZED, {"success": False, "message": "unauthorized"})
            return
        try:
            user = _site_user_by_name(str(session.get("username") or ""))
            tokens = _site_user_tokens(int(user.get("id") or 0)) if user else []
        except SiteDbUnavailable as exc:
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"success": False, "message": f"站点账号库用不了：{exc}"},
            )
            return
        if not user:
            _delete_session(self._session_token())
            self._json(HTTPStatus.UNAUTHORIZED, {"success": False, "message": "账号已失效，请重新登录"})
            return
        self._json(
            HTTPStatus.OK,
            {"success": True, "data": {"tokens": [_public_site_token(row) for row in tokens]}},
        )

    def _handle_users_get(self) -> None:
        if not self._admin_ok():
            self._json(HTTPStatus.UNAUTHORIZED, {"success": False, "message": "unauthorized"})
            return
        keyword = (self._query().get("q") or [""])[0].strip()
        try:
            users = _site_users(keyword)
        except SiteDbUnavailable as exc:
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"success": False, "message": f"站点账号库用不了：{exc}"},
            )
            return
        self._json(
            HTTPStatus.OK,
            {
                "success": True,
                "data": {
                    "readonly": True,
                    "llm_editable": True,
                    "llm_base_url": LLM_BASE_URL,
                    "users": [
                        {**_public_site_user(u), "llm": _llm_summary(u.get("username"))}
                        for u in users
                    ],
                },
            },
        )

    def _handle_models_save(self) -> None:
        """保存手动清单（需要管理口令）。"""
        if not self._admin_ok(write=True):
            self._json(HTTPStatus.UNAUTHORIZED, {"success": False, "message": "unauthorized"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_RECORD_BYTES:
            self._json(HTTPStatus.BAD_REQUEST, {"success": False, "message": "invalid body size"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._json(HTTPStatus.BAD_REQUEST, {"success": False, "message": "invalid json"})
            return
        models = payload.get("models") if isinstance(payload, dict) else None
        if not isinstance(models, list):
            self._json(HTTPStatus.BAD_REQUEST, {"success": False, "message": "models array required"})
            return
        saved = _save_models(models)
        _catalog_cache["at"] = 0.0
        _catalog_cache["payload"] = None
        self._json(
            HTTPStatus.OK,
            {
                "success": True,
                "message": f"已保存 {len(saved['models'])} 个模型",
                "data": {"count": len(saved["models"]), "updated_at": saved["updated_at"]},
            },
        )

    def _handle_records(self) -> None:
        authorization = self.headers.get("Authorization", "")
        if not _validate_api_key(authorization):
            self._json(HTTPStatus.UNAUTHORIZED, {"success": False, "message": "Invalid token"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_RECORD_BYTES:
            self._json(HTTPStatus.BAD_REQUEST, {"success": False, "message": "invalid record size"})
            return
        raw_body = self.rfile.read(length)
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._json(HTTPStatus.BAD_REQUEST, {"success": False, "message": "invalid json"})
            return
        if not isinstance(payload, dict):
            self._json(HTTPStatus.BAD_REQUEST, {"success": False, "message": "json object required"})
            return

        record = _sanitize_record(payload)
        record["received_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        record["client_ip"] = self.headers.get("X-Real-IP") or self.client_address[0]
        record["key_fingerprint"] = _key_fingerprint(authorization)
        day = _append_record(record)
        self._json(
            HTTPStatus.OK,
            {
                "success": True,
                "message": "",
                "data": {"day": day, "run_id": record.get("run_id", "")},
            },
        )

    def _handle_upload(self) -> None:
        if not _validate_api_key(self.headers.get("Authorization", "")):
            self._json(HTTPStatus.UNAUTHORIZED, {"success": False, "message": "Invalid token"})
            return

        content_type = self.headers.get("Content-Type", "")
        if not content_type.lower().startswith("multipart/form-data"):
            self._json(HTTPStatus.BAD_REQUEST, {"success": False, "message": "multipart/form-data required"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_UPLOAD_BYTES:
            self._json(HTTPStatus.BAD_REQUEST, {"success": False, "message": "invalid file size"})
            return

        raw_body = self.rfile.read(length)
        message = BytesParser(policy=email.policy.default).parsebytes(
            b"Content-Type: " + content_type.encode("utf-8") + b"\r\n"
            b"MIME-Version: 1.0\r\n\r\n" + raw_body
        )

        file_data = None
        original_name = ""
        for part in message.iter_parts():
            if part.get_content_disposition() != "form-data":
                continue
            if part.get_param("name", header="content-disposition") != "file":
                continue
            file_data = part.get_payload(decode=True)
            original_name = part.get_filename() or ""
            break

        if not file_data:
            self._json(HTTPStatus.BAD_REQUEST, {"success": False, "message": "file field is required"})
            return

        raw_extension = Path(original_name).suffix.lower().lstrip(".")
        extension = ALLOWED_EXTENSIONS.get(raw_extension)
        if not extension:
            self._json(HTTPStatus.BAD_REQUEST, {"success": False, "message": "unsupported image format"})
            return
        if not _valid_image_header(file_data, extension):
            self._json(HTTPStatus.BAD_REQUEST, {"success": False, "message": "invalid image content"})
            return

        now = datetime.now(timezone.utc)
        relative_dir = Path(UPLOAD_SUBDIR) / f"{now.year:04d}" / f"{now.month:02d}" / f"{now.day:02d}"
        target_dir = UPLOAD_DIR / relative_dir
        target_dir.mkdir(parents=True, exist_ok=True)

        filename = f"{uuid.uuid4().hex}.{extension}"
        target_path = target_dir / filename
        temp_path = target_path.with_suffix(target_path.suffix + ".tmp")
        temp_path.write_bytes(file_data)
        os.replace(temp_path, target_path)

        public_url = f"{PUBLIC_BASE}/{relative_dir.as_posix()}/{filename}"
        self._json(
            HTTPStatus.OK,
            {
                "success": True,
                "message": "",
                "data": {
                    "url": public_url,
                    "expires_in": MAX_AGE_HOURS * 3600,
                },
            },
        )

    def log_message(self, fmt: str, *args) -> None:
        # 查询串里可能带口令 / 会话（?token= / ?session=），日志一律只留路径
        print(f"[gateway] {self.address_string()} - {_redact_query(fmt % args)}", flush=True)


def main() -> None:
    (UPLOAD_DIR / UPLOAD_SUBDIR).mkdir(parents=True, exist_ok=True)
    RECORD_DIR.mkdir(parents=True, exist_ok=True)
    MODEL_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    SESSIONS_PATH.parent.mkdir(parents=True, exist_ok=True)
    LLM_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    threading.Thread(target=_cleanup_loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", 8090), UploadHandler)
    site_users = "on" if (pymysql and DB_HOST and DB_USER) else "off"
    pw_missing = [
        name
        for name, module in (("argon2id", argon2_hash_raw), ("bcrypt", bcrypt))
        if module is None
    ]
    print(
        f"[gateway] listening on 0.0.0.0:8090 | uploads={UPLOAD_DIR / UPLOAD_SUBDIR} "
        f"| records={RECORD_DIR} | models={MODEL_CONFIG_PATH} "
        f"| sessions={SESSIONS_PATH} | llm={LLM_CONFIG_PATH} "
        f"| llm_base_url={'set' if LLM_BASE_URL else 'unset'} "
        f"| admin_api={'on' if RECORD_TOKEN else 'off'} "
        f"| write_api={'on' if ADMIN_TOKEN else 'off'} "
        f"| site_users={site_users} "
        f"| pw_verify={'ok' if not pw_missing else 'missing:' + ','.join(pw_missing)}",
        flush=True,
    )
    if site_users == "off":
        print(
            "[gateway] site users/tokens not configured: set NEWAPI_DB_HOST / NEWAPI_DB_USER "
            "and grant SELECT on users + tokens",
            flush=True,
        )
    if pw_missing:
        print(
            "[gateway] password hashing deps missing (pip install bcrypt argon2-cffi): "
            "site accounts cannot log in until then",
            flush=True,
        )
    server.serve_forever()


if __name__ == "__main__":
    main()
