"""BurnCloud 香港中转站 Seedance 视频插件。

该插件走 New API 兼容的视频接口，默认接入 https://apihk.burncloud.com。
固定输出 720p、15 秒；模型和 API Key 可由用户在插件设置中修改。
"""

from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
import random
import re
import shutil
import tempfile
import threading
import time
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests


PLUGIN_DIR = Path(__file__).resolve().parent
_PLUGIN_FILE = __file__
_PLUGIN_ID = "burncloud_seedance"
_PLUGIN_VERSION = "1.9.12"
_GENERATE_LOCK = threading.Lock()
_AUTO_CHECK_RAN = False

_LOG_DIR = PLUGIN_DIR / "logs"
_PENDING_MARKER = PLUGIN_DIR / "update_pending.json"
_DEFAULT_LOG_RETENTION_DAYS = 14
_MAX_PROMPT_CHARS = 4000

# 视频插件与图片插件是一起发、一起升级的：更新时下载完整安装包，把一对插件一起覆盖。
_PLUGINS_ROOT = PLUGIN_DIR.parent.parent
_BUNDLE_PARTNER = {
    "burncloud_seedance": ("burncloud_image", "image_plugins"),
    "burncloud_image": ("burncloud_seedance", "video_plugins"),
}
_SKIP_INSTALL_NAMES = {
    "config.json",
    "release",
    "__pycache__",
    ".backup",
    "logs",
    "update_pending.json",
}

_DEFAULT_BASE_URL = "https://apihk.burncloud.com"
_DEFAULT_UPDATE_MANIFEST_URL = (
    "https://apihk.burncloud.com/plugin-market/"
    "burncloud_seedance/manifest.json"
)

_MODEL_OPTIONS = [
    "sp-sd-2.0-mini-720p",
    "sp-sd-2.0-fast-720p",
    "sp-sd-2.0-720p",
    "sp-sd-2.5-720p",
    "grok-imagine-video-1.5",
    "grok-imagine-video",
    "MiniMax-H3",
    "MiniMax-H3-Turbo",
    "MiniMax-H3-Flash",
    "doubao-sd-2.0",
    "doubao-sd-2.0-fast",
    "doubao-sd-2.0-mini",
    "doubao-sd-2.5",
    "sd-2.0-720p-57",
    "sd-2.0-1080p-57",
    "sd-2.5-720p-57",
    "sd-2.5-1080p-57",
]
_DEFAULT_MODEL = "sp-sd-2.0-fast-720p"
_FIXED_RESOLUTION = "720p"
_FIXED_DURATION = 15

# 站点上不同模型族走不同协议，这里集中描述差异，其余逻辑保持不变。
#   seedance(OpenAI V1) /v1/video/generations              seconds / resolution / ratio / image_urls
#   grok(xAI)           /v1/video/generations              seconds / resolution / aspect_ratio / image 或 reference_images
#   seedance_v3         /api/v3/contents/generations/tasks duration / ratio / resolution / content[]
#   minimax_h3          /v2/video_generation               duration / resolution(768P|2K) / ratio / content[]
_PROTOCOL_SEEDANCE = "video_generations"
_PROTOCOL_GROK = "grok_video"
_PROTOCOL_H3 = "minimax_h3"
_PROTOCOL_V3 = "seedance_v3"
_H3_RESOLUTION = "768P"


def _name_profile(model: Any) -> dict[str, Any]:
    """按模型名猜协议（没有手动清单时的兜底）。"""
    name = str(model or "").strip().lower()
    if name.startswith("minimax-h3") or name.startswith("minimax_h3"):
        return {
            "protocol": _PROTOCOL_H3,
            "resolution": _H3_RESOLUTION,
            "seconds": _FIXED_DURATION,
        }
    if name.startswith("grok-imagine-video"):
        return {
            "protocol": _PROTOCOL_GROK,
            "resolution": _FIXED_RESOLUTION,
            "seconds": _FIXED_DURATION,
        }
    if (
        name.startswith("doubao-sd")
        or name.startswith("sd-2")
        or name.startswith("sd-1")
    ):
        # Seedance / 豆包 V3 原生接口（Volcengine task 协议）
        return {
            "protocol": _PROTOCOL_V3,
            "resolution": _FIXED_RESOLUTION,
            "seconds": _FIXED_DURATION,
        }
    return {
        "protocol": _PROTOCOL_SEEDANCE,
        "resolution": _FIXED_RESOLUTION,
        "seconds": _FIXED_DURATION,
    }


# 手动清单里的适配器 -> 请求模板
_ADAPTER_TO_PROTOCOL = {
    "openai_v1": _PROTOCOL_SEEDANCE,
    "seedance_v3": _PROTOCOL_V3,
    "grok_video": _PROTOCOL_GROK,
    "minimax_h3": _PROTOCOL_H3,
}

# 站点手动清单缓存（10 分钟）
_MODEL_CONFIG_TTL = 600
_MODEL_CONFIG: dict[str, Any] = {"at": 0.0, "models": {}, "order": []}


def _fetch_model_config(base_url: str, api_key: str) -> dict[str, Any]:
    """读取站点手动模型清单（用用户密钥鉴权）。失败返回空字典。"""
    try:
        response = requests.get(
            _api_url(base_url, "/v1/plugin/models"),
            headers=_headers(api_key),
            timeout=20,
        )
        if response.status_code < 200 or response.status_code >= 300:
            return {}
        payload = response.json()
    except Exception:
        return {}
    data = payload.get("data") if isinstance(payload, dict) else None
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return {}

    mapping: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for item in models:
        if not isinstance(item, dict):
            continue
        name = str(item.get("model") or "").strip()
        if not name:
            continue
        mapping[name] = item
        order.append(name)
    upstream = (data or {}).get("upstream")
    return {
        "models": mapping,
        "order": order,
        "updated_at": (data or {}).get("updated_at", ""),
        "upstream_url": _normalize_upstream_url(
            upstream.get("base_url") if isinstance(upstream, dict) else ""
        ),
    }


def _model_config(api_key: str, base_url: str, force: bool = False) -> dict[str, Any]:
    now = time.time()
    cached = _MODEL_CONFIG.get("models")
    if not force and cached and now - float(_MODEL_CONFIG.get("at") or 0) < _MODEL_CONFIG_TTL:
        return _MODEL_CONFIG
    fresh = _fetch_model_config(base_url, api_key)
    if fresh:
        _MODEL_CONFIG.update({"at": now, **fresh})
    return _MODEL_CONFIG


def _list_model_config(base_url: str, api_key: str, force: bool = True) -> list[dict[str, Any]]:
    """按清单顺序返回原始条目（给界面用）。"""
    config = _model_config(api_key, base_url, force=force)
    models = config.get("models") or {}
    return [models[name] for name in (config.get("order") or []) if name in models]


def _model_profile(
    model: Any,
    entry: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """优先用手动清单里的适配器/分辨率/时长，没有清单时按模型名兜底。

    传入 params（用户在插件界面选的）时，分辨率 / 时长在清单允许的范围内按用户选择覆盖，
    越界值自动回退到清单默认值；清单没声明可选项时保持默认（等于固定）。
    """
    profile = _name_profile(model)
    if isinstance(entry, dict):
        protocol = _ADAPTER_TO_PROTOCOL.get(str(entry.get("adapter") or "").strip())
        if protocol:
            profile = dict(profile)
            profile["protocol"] = protocol
            resolution = str(entry.get("default_resolution") or "").strip()
            if resolution:
                profile["resolution"] = resolution
            resolutions = [
                str(value).strip()
                for value in (entry.get("resolutions") or [])
                if str(value).strip()
            ]
            if resolutions:
                profile["resolutions"] = resolutions
                if profile["resolution"] not in resolutions:
                    profile["resolution"] = resolutions[0]
            try:
                profile["seconds"] = max(1, int(entry.get("duration") or profile["seconds"]))
            except (TypeError, ValueError):
                pass
            durations: list[int] = []
            for value in entry.get("durations") or []:
                try:
                    seconds = max(1, int(value))
                except (TypeError, ValueError):
                    continue
                if seconds not in durations:
                    durations.append(seconds)
            if not durations:
                durations = [int(profile["seconds"])]
            profile["durations"] = durations
            if int(profile["seconds"]) not in durations:
                profile["seconds"] = durations[0]
            ratios = [
                str(value).strip()
                for value in (entry.get("ratios") or [])
                if str(value).strip()
            ]
            if ratios:
                profile["ratios"] = ratios

    if isinstance(params, dict):
        resolutions = [str(value) for value in (profile.get("resolutions") or [profile["resolution"]])]
        chosen_resolution = str(params.get("resolution") or "").strip()
        if chosen_resolution and chosen_resolution in resolutions:
            profile["resolution"] = chosen_resolution
        elif profile["resolution"] not in resolutions:
            profile["resolution"] = resolutions[0]
        durations = [int(value) for value in (profile.get("durations") or [int(profile["seconds"])])]
        try:
            chosen_seconds = int(params.get("duration"))
        except (TypeError, ValueError):
            chosen_seconds = 0
        if chosen_seconds and chosen_seconds in durations:
            profile["seconds"] = chosen_seconds
        elif int(profile["seconds"]) not in durations:
            profile["seconds"] = durations[0]
    return profile
_DEFAULT_RATIO = "16:9"
_ALLOWED_RATIOS = ("16:9", "9:16")
_RATIO_SIZES = {
    "16:9": "1280x720",
    "9:16": "720x1280",
}

_DEFAULT_PARAMS = {
    "username": "",
    "user_token": "",
    "user_token_id": "",
    "user_token_name": "",
    "api_key": "",
    "base_url": _DEFAULT_BASE_URL,
    # 生成请求的上游地址：留空 = 与站点相同（不覆盖）；后台「插件管理」可下发
    "upstream_url": "",
    "model": _DEFAULT_MODEL,
    "resolution": _FIXED_RESOLUTION,
    "duration": _FIXED_DURATION,
    "size": _RATIO_SIZES[_DEFAULT_RATIO],
    "ratio": _DEFAULT_RATIO,
    "timeout": 900,
    "max_poll_attempts": 360,
    "poll_interval": 5,
    "retry_count": 3,
    "retry_interval": 2,
    "update_manifest_url": _DEFAULT_UPDATE_MANIFEST_URL,
    "log_requests": True,
    "log_retention_days": _DEFAULT_LOG_RETENTION_DAYS,
    "report_records": True,
    "record_timeout": 5,
    "auto_check": True,
}

_VIDEO_URL_KEYS = {
    "video_url",
    "videourl",
    "video",
    "download_url",
    "downloadurl",
    "result_url",
    "resulturl",
    "output_url",
    "outputurl",
    "url",
}
_TASK_ID_KEYS = ("id", "task_id", "taskId", "task_no")
_SUCCESS_STATUSES = {
    "success",
    "succeeded",
    "completed",
    "complete",
    "finished",
    "finish",
    "done",
}
_FAILED_STATUSES = {
    "failed",
    "fail",
    "failure",
    "error",
    "cancelled",
    "canceled",
    "expired",
    "rejected",
}


def _config_paths() -> list[Path]:
    paths = [PLUGIN_DIR / "config.json"]
    try:
        plugin_subfolder = PLUGIN_DIR.parent.name
        plugin_name = PLUGIN_DIR.name
        paths.append(
            Path.cwd()
            / "user_resources"
            / "plugins"
            / plugin_subfolder
            / plugin_name
            / "config.json"
        )
    except Exception:
        pass
    unique: list[Path] = []
    for path in paths:
        if path not in unique:
            unique.append(path)
    return unique


def _load_plugin_config() -> dict[str, Any]:
    """读取插件目录和宿主 user_resources 目录中的配置，后者优先。"""
    merged: dict[str, Any] = {}
    for path in reversed(_config_paths()):
        if not path.exists():
            continue
        try:
            with path.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
            if isinstance(payload, dict):
                merged.update(payload)
        except Exception:
            continue
    return merged


def _save_plugin_config(updates: dict[str, Any]) -> dict[str, Any]:
    allowed = {
        "username",
        "user_token",
        "user_token_id",
        "user_token_name",
        "api_key",
        "base_url",
        "model",
        "resolution",
        "duration",
        "ratio",
        "update_manifest_url",
        "models_cache",
    }
    config = _load_plugin_config()
    # 切换账号（或显式 reset_account）时先清空旧账号残留的密钥与模型缓存，避免串号
    incoming_user = str(updates.get("username") or "").strip()
    incoming_token = str(updates.get("user_token") or "").strip()
    old_user = str(config.get("username") or "").strip()
    old_token = str(config.get("user_token") or "").strip()
    account_switched = bool(
        updates.get("reset_account")
        or (incoming_user and old_user and incoming_user != old_user)
        or (incoming_token and old_token and incoming_token != old_token)
    )
    if account_switched:
        config["api_key"] = ""
        config["user_token_id"] = ""
        config["user_token_name"] = ""
        config["models_cache"] = []
    for key in allowed:
        if key not in updates:
            continue
        incoming = updates[key]
        if incoming is None:
            continue
        # 空值不覆盖已保存的账号 / 用户 Token / 密钥：界面初始化时可能带空串回来，
        # 不能把刚登录拿到的凭证清掉。
        if (
            isinstance(incoming, str)
            and not incoming.strip()
            and str(config.get(key) or "").strip()
        ):
            continue
        config[key] = incoming
    config["update_manifest_url"] = _DEFAULT_UPDATE_MANIFEST_URL

    saved_paths: list[str] = []
    for path in _config_paths():
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(".json.tmp")
        with tmp_path.open("w", encoding="utf-8") as handle:
            json.dump(config, handle, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
        saved_paths.append(str(path))
    return {"ok": True, "message": "设置已保存", "saved_paths": saved_paths}


def _normalize_base_url(value: Any) -> str:
    base_url = str(value or "").strip().rstrip("/")
    if not base_url:
        base_url = _DEFAULT_BASE_URL
    if base_url.lower().endswith("/v1"):
        base_url = base_url[:-3].rstrip("/")
    return base_url


def _normalize_upstream_url(value: Any) -> str:
    """生成请求的上游地址；留空表示"没配过"，由调用方兜底。"""
    url = str(value or "").strip().rstrip("/")
    if not url:
        return ""
    if url.lower().endswith("/v1"):
        url = url[:-3].rstrip("/")
    return url


def _effective_upstream_url(params: dict[str, Any], base_url: str, api_key: str) -> str:
    """上游地址只由后台「插件管理」下发（客户端不提供配置入口）；留空表示与站点相同。"""
    config = _model_config(api_key, base_url)
    from_site = _normalize_upstream_url(config.get("upstream_url"))
    return from_site or base_url


def _normalize_model(value: Any) -> str:
    model = str(value or "").strip()
    if not model:
        return _DEFAULT_MODEL
    # 兼容历史配置：老界面把下拉显示写成"模型名（显示名）"，这里剥掉括号后缀
    cleaned = re.sub(r"[（(][^（）()]*[）)]$", "", model).strip()
    return cleaned or model


def _normalize_ratio(value: Any) -> str:
    ratio = str(value or "").strip()
    return ratio if ratio in _ALLOWED_RATIOS else _DEFAULT_RATIO


def _pick_ratio(value: Any, allowed: list[str]) -> str:
    """清单里声明了可用画幅时以清单为准。"""
    if not allowed:
        return _normalize_ratio(value)
    candidate = str(value or "").strip()
    if candidate in allowed:
        return candidate
    for fallback in (_DEFAULT_RATIO, "16:9", "9:16", "adaptive"):
        if fallback in allowed:
            return fallback
    return allowed[0]


def _merged_params(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    params = _DEFAULT_PARAMS.copy()
    params.update(_load_plugin_config())
    if overrides:
        params.update(overrides)
    params["username"] = str(params.get("username") or "").strip()
    params["user_token"] = str(params.get("user_token") or "").strip()
    params["user_token_id"] = str(params.get("user_token_id") or "").strip()
    params["user_token_name"] = str(params.get("user_token_name") or "").strip()
    params["api_key"] = str(params.get("api_key") or "").strip()
    params["base_url"] = _normalize_base_url(params.get("base_url"))
    params["upstream_url"] = _normalize_upstream_url(params.get("upstream_url"))
    params["model"] = _normalize_model(params.get("model"))
    # 分辨率 / 时长：用户在界面里选的落进配置；没有就用兜底默认（真正提交前会再按模型清单校验）
    params["resolution"] = str(params.get("resolution") or _FIXED_RESOLUTION).strip() or _FIXED_RESOLUTION
    try:
        params["duration"] = max(1, int(params.get("duration") or _FIXED_DURATION))
    except (TypeError, ValueError):
        params["duration"] = _FIXED_DURATION
    params["ratio"] = _normalize_ratio(params.get("ratio"))
    params["size"] = _RATIO_SIZES[params["ratio"]]
    params["update_manifest_url"] = _DEFAULT_UPDATE_MANIFEST_URL
    try:
        params["timeout"] = max(10, int(params.get("timeout") or 900))
    except (TypeError, ValueError):
        params["timeout"] = 900
    try:
        params["max_poll_attempts"] = max(
            1, int(params.get("max_poll_attempts") or 360)
        )
    except (TypeError, ValueError):
        params["max_poll_attempts"] = 360
    try:
        params["poll_interval"] = max(1, int(params.get("poll_interval") or 5))
    except (TypeError, ValueError):
        params["poll_interval"] = 5
    try:
        params["retry_count"] = max(0, int(params.get("retry_count") or 3))
    except (TypeError, ValueError):
        params["retry_count"] = 3
    try:
        params["retry_interval"] = max(1, int(params.get("retry_interval") or 2))
    except (TypeError, ValueError):
        params["retry_interval"] = 2
    return params


def _is_retryable_status(status_code: int) -> bool:
    return status_code in {429, 500, 502, 503, 504}


def _retry_delay(base_interval: int, attempt: int, cap: int = 30) -> float:
    """指数退避 + 抖动：2s、4s、8s…（封顶 cap），抖动避免重试撞在一起。"""
    delay = min(max(1, int(base_interval)) * (2 ** max(0, int(attempt))), cap)
    return delay + random.uniform(0, delay * 0.25)


def get_info() -> dict[str, Any]:
    return {
        "name": "BurnCloud Seedance 2.0 中转",
        "description": "",
        "version": _PLUGIN_VERSION,
        "author": "Codex",
        "images_per_batch": 1,
    }


def get_params() -> dict[str, Any]:
    return _merged_params()


def _api_url(base_url: str, path: str) -> str:
    return f"{_normalize_base_url(base_url)}/{path.lstrip('/')}"


def _headers(api_key: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "User-Agent": f"TypeTale-BurnCloud-Seedance/{_PLUGIN_VERSION}",
    }


def _normalize_login_tokens(raw: Any) -> list[dict[str, Any]]:
    """把 /v1/plugin/login 返回的密钥列表整成界面用的形状（密钥明文由站点直接下发）。"""
    if not isinstance(raw, list):
        return []
    tokens: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        token_id = str(item.get("id") or "").strip()
        key = str(item.get("key") or "").strip()
        if not token_id or not key:
            continue
        unlimited = item.get("unlimited_quota")
        if isinstance(unlimited, str):
            unlimited = unlimited.strip().lower() in {"1", "true", "yes", "on"}
        tokens.append(
            {
                "id": token_id,
                "name": str(item.get("name") or token_id).strip(),
                "key": key,
                "group": str(item.get("group") or "").strip(),
                "remain_quota": item.get("remain_quota"),
                "unlimited_quota": bool(unlimited),
                "expired_time": item.get("expired_time"),
                "accessed_time": item.get("accessed_time"),
            }
        )
    return tokens


def _plugin_login(params: dict[str, Any]) -> dict[str, Any]:
    """账号 + 站点密码登录：POST /v1/plugin/login 换回用户 Token 与密钥列表。

    只发一次请求：账号密码错误（401）/ 失败过多（429）/ 站点账号库用不了（503）
    都直接按状态码给出明确提示，不重试。成功后把用户 Token 与选中的密钥写进
    config.json；密码只在此处使用一次，绝不落盘、绝不写日志。
    """
    username = str(params.get("username") or "").strip()
    password = str(params.get("password") or "")
    if not username or not password:
        return {"ok": False, "error": "请填写账号和密码"}

    base_url = _normalize_base_url(params.get("base_url"))
    login_url = _api_url(base_url, "/v1/plugin/login")
    try:
        response = requests.post(
            login_url,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": f"TypeTale-BurnCloud-Seedance/{_PLUGIN_VERSION}",
            },
            json={"username": username, "password": password},
            timeout=30,
        )
    except requests.RequestException as exc:
        return {"ok": False, "error": f"登录请求失败: {exc}"}

    if response.status_code == 400:
        return {"ok": False, "error": "请填写账号和密码"}
    if response.status_code == 401:
        return {"ok": False, "error": "账号或密码不对"}
    if response.status_code == 429:
        return {"ok": False, "error": "尝试过于频繁，稍后再试"}
    if response.status_code == 503:
        return {"ok": False, "error": "站点账号库暂时用不了，请稍后再试"}
    if response.status_code < 200 or response.status_code >= 300:
        return {
            "ok": False,
            "error": f"登录失败: HTTP {response.status_code} - {_response_error(response)}",
        }

    try:
        payload = response.json()
    except ValueError:
        return {"ok": False, "error": "登录失败: 站点返回的不是有效 JSON"}
    if not isinstance(payload, dict):
        return {"ok": False, "error": "登录失败: 站点返回格式异常"}
    if payload.get("success") is False:
        return {"ok": False, "error": str(payload.get("message") or "账号或密码不对")}

    data = payload.get("data")
    if not isinstance(data, dict):
        return {"ok": False, "error": "登录失败: 站点返回格式异常"}

    user_token = str(data.get("access_token") or "").strip()
    if not user_token:
        return {"ok": False, "error": "登录失败: 站点没有返回用户 Token"}

    api_base = _normalize_base_url(data.get("api_base") or base_url)
    tokens = _normalize_login_tokens(data.get("tokens"))
    if not tokens:
        return {"ok": False, "error": "登录成功，但该账号没有可用密钥"}

    # 选一把密钥落盘：优先沿用上次选中的那把，否则用列表第一把
    previous_id = str(params.get("user_token_id") or "").strip()
    selected = next((item for item in tokens if item["id"] == previous_id), tokens[0])
    _save_plugin_config(
        {
            "username": username,
            "user_token": user_token,
            "base_url": api_base,
            "user_token_id": selected["id"],
            "user_token_name": selected["name"],
            "api_key": selected["key"],
        }
    )

    # 顺带把后台模型清单与上游地址带回来（清单缓存 10 分钟）
    models = _list_model_config(api_base, selected["key"], force=True)
    upstream_url = _effective_upstream_url(
        {**params, "base_url": api_base}, api_base, selected["key"]
    )
    return {
        "ok": True,
        "message": "登录成功",
        "username": str(data.get("username") or username),
        "role": str(data.get("role") or ""),
        "group": str(data.get("group") or ""),
        "quota": data.get("quota"),
        "api_base": api_base,
        "user_token_id": selected["id"],
        "user_token_name": selected["name"],
        "api_key": selected["key"],
        "items": tokens,
        "models": models,
        "upstream_url": upstream_url,
    }


def _fetch_user_tokens(params: dict[str, Any]) -> dict[str, Any]:
    user_token = str(params.get("user_token") or "").strip()
    if not user_token:
        return {"ok": False, "error": "请先用账号密码登录"}

    base_url = _normalize_base_url(params.get("base_url"))
    headers = _headers(user_token)
    list_url = _api_url(base_url, "/api/token/?p=1&size=100")
    try:
        response = requests.get(list_url, headers=headers, timeout=30)
    except requests.RequestException as exc:
        return {"ok": False, "error": f"获取密钥列表失败: {exc}"}
    if response.status_code in {401, 403}:
        return {
            "ok": False,
            "error": f"登录已失效，请重新登录（{base_url} 不认这个用户 Token）。",
        }
    if response.status_code == 429:
        return {"ok": False, "error": "尝试过于频繁，稍后再试"}
    try:
        payload = _parse_json_response(response, "获取密钥列表")
    except RuntimeError as exc:
        return {"ok": False, "error": str(exc)}

    if payload.get("success") is False:
        return {
            "ok": False,
            "error": payload.get("message") or "用户令牌无效或没有权限",
        }

    data = payload.get("data")
    if isinstance(data, dict):
        items = data.get("items")
    else:
        items = data
    if not isinstance(items, list):
        items = []

    raw_tokens = [
        {
            "id": str(item.get("id") or "").strip(),
            "name": str(item.get("name") or item.get("id") or "").strip(),
            "masked_key": str(item.get("key") or "").strip(),
            "status": item.get("status"),
            "expired_time": item.get("expired_time"),
            "remain_quota": item.get("remain_quota"),
            "unlimited_quota": item.get("unlimited_quota"),
        }
        for item in items
        if isinstance(item, dict) and str(item.get("id") or "").strip()
    ]
    now = int(time.time())
    tokens = []
    for item in raw_tokens:
        try:
            status = int(item.get("status") or 0)
        except (TypeError, ValueError):
            status = 0
        if status != 1:
            continue
        try:
            expired_time = int(
                item.get("expired_time")
                if item.get("expired_time") is not None
                else -1
            )
        except (TypeError, ValueError):
            expired_time = -1
        if expired_time > 0 and expired_time < now:
            continue
        unlimited_quota = item.get("unlimited_quota")
        if isinstance(unlimited_quota, str):
            unlimited_quota = unlimited_quota.strip().lower() in {
                "1",
                "true",
                "yes",
                "on",
            }
        if not unlimited_quota:
            try:
                remain_quota = int(item.get("remain_quota") or 0)
            except (TypeError, ValueError):
                remain_quota = 0
            if remain_quota <= 0:
                continue
        tokens.append(item)
    if not tokens:
        return {"ok": True, "items": []}

    ids = [int(item["id"]) for item in tokens if str(item["id"]).isdigit()]
    keys: dict[Any, Any] = {}
    if ids:
        try:
            batch_response = requests.post(
                _api_url(base_url, "/api/token/batch/keys"),
                headers={**headers, "Content-Type": "application/json"},
                json={"ids": ids},
                timeout=30,
            )
            batch_payload = _parse_json_response(batch_response, "读取密钥明文")
            batch_data = batch_payload.get("data")
            if isinstance(batch_data, dict) and isinstance(batch_data.get("keys"), dict):
                keys = batch_data["keys"]
        except RuntimeError as exc:
            return {"ok": False, "error": str(exc)}

    for item in tokens:
        token_id = int(item["id"]) if str(item["id"]).isdigit() else None
        item["key"] = str(keys.get(item["id"]) or (keys.get(token_id) if token_id else "") or "")
    usable = [item for item in tokens if item.get("key")]
    result: dict[str, Any] = {"ok": True, "items": usable}
    if usable:
        # 顺便把手动模型清单带回来，界面按它过滤/排序。
        # 默认走 600 秒 TTL 缓存，只有界面点 ↻（refresh=True）才强制联网刷新，
        # 否则每次打开面板都要多等一次站点往返。
        result["models"] = _list_model_config(
            base_url, usable[0]["key"], force=bool(params.get("refresh"))
        )
        # 生成请求的上游地址（后台「插件管理」下发；留空表示与站点相同）
        result["upstream_url"] = _effective_upstream_url(params, base_url, usable[0]["key"])
        try:
            _save_plugin_config(
                {
                    "models_cache": [
                        {
                            "id": str(item.get("id") or ""),
                            "name": str(item.get("name") or ""),
                            "key": str(item.get("key") or ""),
                        }
                        for item in usable
                    ]
                }
            )
        except Exception:  # noqa: BLE001 - 缓存失败不影响本次读取
            pass
    return result


def _resolve_api_key(params: dict[str, Any]) -> str:
    """生成时兜底解析密钥：配置里没有就用用户 Token 现取一把（并落盘）。

    这样界面不必先向宿主读密钥列表，宿主那一步慢或没回也不影响出片。
    """
    api_key = str(params.get("api_key") or "").strip()
    model = str(params.get("model") or "").strip()
    token_name = str(params.get("user_token_name") or "").strip()
    # 已存的密钥能对上当前所选模型就直接用；对不上（用户换了模型）才重新解析
    if api_key and (not model or not token_name or token_name == model):
        return api_key
    if not str(params.get("user_token") or "").strip():
        return ""
    try:
        fetched = _fetch_user_tokens(params)
    except Exception:  # noqa: BLE001 - 取不到就按没密钥处理
        return ""
    if not fetched.get("ok"):
        return ""
    items = [
        item for item in (fetched.get("items") or []) if str(item.get("key") or "").strip()
    ]
    chosen = next(
        (item for item in items if str(item.get("name") or "").strip() == model), None
    )
    if chosen is None and items:
        chosen = items[0]
    if chosen is None:
        return ""
    key = str(chosen.get("key") or "").strip()
    try:
        _save_plugin_config(
            {
                "user_token_id": str(chosen.get("id") or ""),
                "user_token_name": str(chosen.get("name") or ""),
                "api_key": key,
            }
        )
    except Exception:  # noqa: BLE001 - 落盘失败不影响本次出片
        pass
    params["api_key"] = key
    return key


def _response_error(response: requests.Response) -> str:
    try:
        payload = response.json()
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict):
                message = error.get("message") or error.get("code")
                if message:
                    return str(message)
            for key in ("message", "msg", "detail"):
                if payload.get(key):
                    return str(payload.get(key))
    except Exception:
        pass
    text = (response.text or "").strip()
    return text[:1000] if text else f"HTTP {response.status_code}"


def _parse_json_response(response: requests.Response, action: str) -> dict[str, Any]:
    if response.status_code < 200 or response.status_code >= 300:
        raise RuntimeError(
            f"{action}失败: HTTP {response.status_code} - {_response_error(response)}"
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError(f"{action}失败: 服务端返回的不是有效 JSON") from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"{action}失败: 服务端返回格式错误")
    return payload


def _nested_value(payload: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if payload.get(key) not in (None, ""):
            return payload.get(key)
    for nested_key in ("data", "output", "result", "video", "task"):
        nested = payload.get(nested_key)
        if isinstance(nested, dict):
            value = _nested_value(nested, keys)
            if value not in (None, ""):
                return value
    return None


def _extract_task_id(payload: dict[str, Any]) -> str:
    value = _nested_value(payload, _TASK_ID_KEYS)
    return str(value or "").strip()


def _looks_like_video_url(value: str) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    return (
        text.startswith("http://")
        or text.startswith("https://")
        or text.startswith("data:video/")
    )


def _extract_video_url(payload: dict[str, Any]) -> str:
    def walk(value: Any, parent_key: str = "") -> str:
        if isinstance(value, str):
            if parent_key.lower() in _VIDEO_URL_KEYS and _looks_like_video_url(value):
                return value.strip()
            return ""
        if isinstance(value, list):
            for item in value:
                found = walk(item, parent_key)
                if found:
                    return found
            return ""
        if not isinstance(value, dict):
            return ""

        for key in (
            "video_url",
            "videoUrl",
            "download_url",
            "result_url",
            "output_url",
            "url",
        ):
            found = walk(value.get(key), key)
            if found:
                return found

        for key in ("videos", "output", "data", "result", "content", "video", "task"):
            found = walk(value.get(key), key)
            if found:
                return found
        return ""

    return walk(payload)


def _extract_status(payload: dict[str, Any]) -> str:
    value = _nested_value(payload, ("status", "state", "task_status", "taskStatus"))
    return str(value or "").strip().lower()


def _extract_progress(payload: dict[str, Any]) -> int | None:
    value = _nested_value(payload, ("progress", "percent", "percentage", "progress_percent"))
    if value in (None, ""):
        return None
    try:
        number = float(str(value).rstrip("%"))
    except (TypeError, ValueError):
        return None
    return max(0, min(100, int(number)))


def _input_reference_paths(context: dict[str, Any]) -> list[str]:
    values: list[str] = []

    def add(value: Any) -> None:
        text = str(value or "").strip()
        if not text:
            return
        if text.startswith(("http://", "https://")) or os.path.isfile(text):
            if text not in values:
                values.append(text)

    add(context.get("first_frame_path"))
    reference_images = context.get("reference_images") or {}
    if isinstance(reference_images, dict):
        for index in sorted(reference_images):
            add(reference_images.get(index))
    return values[:9]


def _guess_mime(path: str) -> str:
    mime, _ = mimetypes.guess_type(path)
    return mime or "application/octet-stream"


def _extract_upload_url(payload: dict[str, Any]) -> str:
    for key in ("url", "image_url", "file_url", "uri"):
        value = _nested_value(payload, (key,))
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            return value
    return ""


def _upload_image_to_relay(
    base_url: str,
    api_key: str,
    source: str,
    timeout: int,
    retry_count: int,
    retry_interval: int,
) -> str:
    if source.startswith(("http://", "https://")):
        return source
    if not os.path.isfile(source):
        raise RuntimeError(f"参考图不存在: {source}")
    last_error: Exception | None = None
    response = None
    for attempt in range(retry_count + 1):
        try:
            with open(source, "rb") as handle:
                response = requests.post(
                    _api_url(base_url, "/v1/uploads"),
                    headers=_headers(api_key),
                    files={
                        "file": (
                            os.path.basename(source),
                            handle,
                            _guess_mime(source),
                        )
                    },
                    timeout=timeout,
                )
            if _is_retryable_status(response.status_code) and attempt < retry_count:
                time.sleep(_retry_delay(retry_interval, attempt))
                continue
            break
        except requests.RequestException as exc:
            last_error = exc
            if attempt < retry_count:
                time.sleep(_retry_delay(retry_interval, attempt))
                continue
            raise RuntimeError(f"上传参考图失败: {exc}") from exc
    if response is None:
        raise RuntimeError(f"上传参考图失败: {last_error}")
    payload_json = _parse_json_response(response, "上传参考图")
    url = _extract_upload_url(payload_json)
    if not url:
        raise RuntimeError("上传参考图成功，但响应中没有公网链接")
    return url


def _post_task(
    endpoint: str,
    api_key: str,
    payload: dict[str, Any],
    timeout: int,
    retry_count: int,
    retry_interval: int,
) -> str:
    """提交任务创建请求并返回 task_id，可重试状态会退避重试。"""
    headers = {**_headers(api_key), "Content-Type": "application/json"}
    response = None
    last_error: Exception | None = None
    for attempt in range(retry_count + 1):
        try:
            response = requests.post(
                endpoint,
                headers=headers,
                json=payload,
                timeout=timeout,
            )
            if _is_retryable_status(response.status_code) and attempt < retry_count:
                time.sleep(_retry_delay(retry_interval, attempt))
                continue
            break
        except requests.RequestException as exc:
            last_error = exc
            if attempt < retry_count:
                time.sleep(_retry_delay(retry_interval, attempt))
                continue
            raise RuntimeError(f"创建视频任务网络失败: {exc}") from exc
    if response is None:
        raise RuntimeError(f"创建视频任务网络失败: {last_error}")

    payload_json = _parse_json_response(response, "创建视频任务")
    task_id = _extract_task_id(payload_json)
    if not task_id:
        raise RuntimeError(
            "服务端响应中没有 id、task_id 或 task_no，无法轮询视频任务"
        )
    return task_id


def _capture_body(
    capture: dict[str, Any] | None,
    payload: dict[str, Any],
    image_urls: list[str],
) -> None:
    if capture is None:
        return
    capture["image_urls"] = image_urls
    capture["request_body"] = dict(payload)


def _submit_seedance_video(
    base_url: str,
    api_key: str,
    model: str,
    prompt: str,
    ratio: str,
    image_urls: list[str],
    timeout: int,
    retry_count: int,
    retry_interval: int,
    capture: dict[str, Any] | None = None,
    profile: dict[str, Any] | None = None,
) -> str:
    profile = profile or _name_profile(model)
    payload: dict[str, Any] = {
        "model": model,
        "prompt": prompt,
        "seconds": str(profile.get("seconds") or _FIXED_DURATION),
        "resolution": profile.get("resolution") or _FIXED_RESOLUTION,
        "ratio": ratio,
    }
    if image_urls:
        payload["image_urls"] = list(image_urls)
    _capture_body(capture, payload, image_urls)
    return _post_task(
        _api_url(base_url, "/v1/video/generations"),
        api_key,
        payload,
        timeout,
        retry_count,
        retry_interval,
    )


def _submit_grok_video(
    base_url: str,
    api_key: str,
    model: str,
    prompt: str,
    ratio: str,
    image_urls: list[str],
    timeout: int,
    retry_count: int,
    retry_interval: int,
    capture: dict[str, Any] | None = None,
    profile: dict[str, Any] | None = None,
) -> str:
    profile = profile or _name_profile(model)
    payload: dict[str, Any] = {
        "model": model,
        "prompt": prompt,
        "seconds": str(profile.get("seconds") or _FIXED_DURATION),
        "resolution": profile.get("resolution") or _FIXED_RESOLUTION,
        "aspect_ratio": ratio,
    }
    if len(image_urls) == 1:
        payload["image"] = image_urls[0]
    elif image_urls:
        payload["reference_images"] = list(image_urls)
    _capture_body(capture, payload, image_urls)
    return _post_task(
        _api_url(base_url, "/v1/video/generations"),
        api_key,
        payload,
        timeout,
        retry_count,
        retry_interval,
    )


def _submit_seedance_v3(
    base_url: str,
    api_key: str,
    model: str,
    prompt: str,
    ratio: str,
    image_urls: list[str],
    timeout: int,
    retry_count: int,
    retry_interval: int,
    capture: dict[str, Any] | None = None,
    profile: dict[str, Any] | None = None,
) -> str:
    """Seedance / 豆包 V3 原生接口：content[] + duration/ratio/resolution。"""
    profile = profile or _name_profile(model)
    content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    for url in image_urls:
        content.append({"type": "image_url", "image_url": {"url": url}})
    payload: dict[str, Any] = {
        "model": model,
        "content": content,
        "duration": int(profile.get("seconds") or _FIXED_DURATION),
        "ratio": ratio,
        "resolution": profile.get("resolution") or _FIXED_RESOLUTION,
    }
    _capture_body(capture, payload, image_urls)
    return _post_task(
        _api_url(base_url, "/api/v3/contents/generations/tasks"),
        api_key,
        payload,
        timeout,
        retry_count,
        retry_interval,
    )


def _submit_minimax_h3(
    base_url: str,
    api_key: str,
    model: str,
    prompt: str,
    ratio: str,
    image_urls: list[str],
    timeout: int,
    retry_count: int,
    retry_interval: int,
    capture: dict[str, Any] | None = None,
    profile: dict[str, Any] | None = None,
) -> str:
    profile = profile or _name_profile(model)
    content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    for url in image_urls:
        content.append(
            {
                "type": "image_url",
                "role": "reference_image",
                "image_url": {"url": url},
            }
        )
    payload: dict[str, Any] = {
        "model": model,
        "content": content,
        "resolution": profile.get("resolution") or _H3_RESOLUTION,
        "duration": int(profile.get("seconds") or _FIXED_DURATION),
        "ratio": ratio,
    }
    _capture_body(capture, payload, image_urls)
    return _post_task(
        _api_url(base_url, "/v2/video_generation"),
        api_key,
        payload,
        timeout,
        retry_count,
        retry_interval,
    )


def _submit_video_task(
    params: dict[str, Any],
    prompt: str,
    image_inputs: list[str],
    capture: dict[str, Any] | None = None,
) -> tuple[str, str]:
    api_key = str(params.get("api_key") or "").strip()
    if not api_key:
        raise RuntimeError("PLUGIN_ERROR:::请先用账号密码登录并选择密钥")
    if not str(prompt or "").strip():
        raise RuntimeError("PLUGIN_ERROR:::提示词为空，无法生成视频")

    base_url = _normalize_base_url(params.get("base_url"))
    model = _normalize_model(params.get("model"))
    timeout = int(params.get("timeout") or 900)
    retry_count = int(params.get("retry_count") or 3)
    retry_interval = int(params.get("retry_interval") or 2)

    # 优先用手动清单里的适配器/分辨率/时长/画幅
    entry = (_model_config(api_key, base_url).get("models") or {}).get(model)
    profile = _model_profile(model, entry, params)
    ratio = _pick_ratio(params.get("ratio"), profile.get("ratios") or [])
    # 创建/查询任务的地址：留空则与站点相同（默认行为）
    upstream_base = _normalize_upstream_url(params.get("upstream_url")) or base_url
    if capture is not None:
        capture["upstream_url"] = upstream_base

    image_urls = [
        _upload_image_to_relay(
            base_url,
            api_key,
            source,
            timeout,
            retry_count,
            retry_interval,
        )
        for source in image_inputs[:9]
    ]
    if capture is not None:
        capture["image_urls"] = image_urls

    submit = {
        _PROTOCOL_H3: _submit_minimax_h3,
        _PROTOCOL_GROK: _submit_grok_video,
        _PROTOCOL_V3: _submit_seedance_v3,
    }.get(profile["protocol"], _submit_seedance_video)
    task_id = submit(
        upstream_base,
        api_key,
        model,
        prompt,
        ratio,
        image_urls,
        timeout,
        retry_count,
        retry_interval,
        capture,
        profile,
    )
    # 查询任务沿用创建时同一个入口
    if profile["protocol"] == _PROTOCOL_H3:
        poll_protocol = _PROTOCOL_H3
    elif profile["protocol"] == _PROTOCOL_V3:
        poll_protocol = _PROTOCOL_V3
    else:
        poll_protocol = "video_generations"
    return task_id, poll_protocol


def _status_endpoint(base_url: str, task_id: str, protocol: str) -> str:
    if protocol == _PROTOCOL_H3:
        return _api_url(base_url, f"/v2/query/video_generation/{task_id}")
    if protocol == _PROTOCOL_V3:
        return _api_url(base_url, f"/api/v3/contents/generations/tasks/{task_id}")
    if protocol == "video_generations":
        return _api_url(base_url, f"/v1/video/generations/{task_id}")
    return _api_url(base_url, f"/v1/videos/{task_id}")


def _content_endpoint(base_url: str, task_id: str) -> str:
    return _api_url(base_url, f"/v1/videos/{task_id}/content")


def _poll_video_task(
    params: dict[str, Any],
    task_id: str,
    protocol: str,
    progress_callback: Any = None,
) -> str:
    base_url = _normalize_base_url(params.get("base_url"))
    api_key = str(params.get("api_key") or "").strip()
    headers = _headers(api_key)
    upstream_base = _normalize_upstream_url(params.get("upstream_url")) or base_url
    endpoint = _status_endpoint(upstream_base, task_id, protocol)
    max_attempts = int(params.get("max_poll_attempts") or 360)
    interval = int(params.get("poll_interval") or 5)
    timeout = int(params.get("timeout") or 900)

    last_payload: dict[str, Any] = {}
    for attempt in range(max_attempts):
        try:
            response = requests.get(endpoint, headers=headers, timeout=timeout)
        except requests.RequestException as exc:
            if attempt + 1 >= max_attempts:
                raise RuntimeError(f"查询视频任务网络失败: {exc}") from exc
            time.sleep(interval)
            continue
        if _is_retryable_status(response.status_code) and attempt + 1 < max_attempts:
            time.sleep(interval)
            continue

        payload = _parse_json_response(response, "查询视频任务")
        last_payload = payload
        status = _extract_status(payload)
        progress = _extract_progress(payload)
        if progress_callback:
            progress_callback(
                "生成中",
                progress,
            )

        if status in _SUCCESS_STATUSES:
            video_url = _extract_video_url(payload)
            if video_url:
                return video_url
            if protocol == "openai_video":
                return "__content_endpoint__"
            raise RuntimeError("视频任务已完成，但响应中没有视频下载地址")

        if status in _FAILED_STATUSES:
            reason = (
                _nested_value(payload, ("fail_reason", "error", "message", "msg"))
                or "上游返回失败"
            )
            raise RuntimeError(f"PLUGIN_ERROR:::视频生成失败: {reason}")

        if attempt + 1 < max_attempts:
            time.sleep(interval)

    raise RuntimeError(
        "PLUGIN_ERROR:::视频生成超时，"
        f"已查询 {max_attempts} 次；最后响应: {json.dumps(last_payload, ensure_ascii=False)[:500]}"
    )


def _resolve_video_url(base_url: str, video_url: str) -> str:
    value = str(video_url or "").strip()
    if not value or value.startswith(("http://", "https://", "data:video/")):
        return value
    if value.startswith("/"):
        return f"{_normalize_base_url(base_url)}{value}"
    return f"{_normalize_base_url(base_url)}/{value.lstrip('/')}"


def _is_same_host(url: str, base_url: str) -> bool:
    """仅当下载地址和接口站点同域时才附带令牌，避免把密钥发给第三方 CDN。"""
    try:
        target = urlparse(str(url or "").strip())
        base = urlparse(_normalize_base_url(base_url))
    except ValueError:
        return False
    if not target.hostname or not base.hostname:
        return False
    return target.hostname.lower() == base.hostname.lower()


def _download_video(
    video_url: str,
    output_path: str,
    params: dict[str, Any],
    task_id: str,
    protocol: str,
) -> None:
    base_url = _normalize_base_url(params.get("base_url"))
    upstream_base = _normalize_upstream_url(params.get("upstream_url")) or base_url
    api_key = str(params.get("api_key") or "").strip()
    # 单次超时封顶 300 秒，失败按 retry_count 重试，避免连接被重置时一路挂到 900 秒
    download_timeout = min(int(params.get("timeout") or 900), 300)
    try:
        retry_count = max(0, int(params.get("retry_count") or 3))
    except (TypeError, ValueError):
        retry_count = 3
    try:
        retry_interval = max(1, int(params.get("retry_interval") or 2))
    except (TypeError, ValueError):
        retry_interval = 2
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    temp_path = output.with_suffix(output.suffix + ".part")

    try:
        if str(video_url).startswith("data:video/"):
            _, encoded = str(video_url).split(",", 1)
            with temp_path.open("wb") as handle:
                handle.write(base64.b64decode(encoded))
        else:
            if video_url == "__content_endpoint__":
                target = _content_endpoint(upstream_base, task_id)
                headers = _headers(api_key)
            else:
                target = _resolve_video_url(upstream_base, video_url)
                headers = {"User-Agent": _headers(api_key)["User-Agent"]}
                if _is_same_host(target, base_url):
                    headers["Authorization"] = f"Bearer {api_key}"

            last_error = ""
            downloaded = False
            for attempt in range(retry_count + 1):
                # 每次尝试都用全新连接：远端掐掉空闲 keep-alive 连接时，urllib3 会在
                # 复用连接的 TLS 校验阶段直接抛 ConnectionError/ProtocolError，
                # 让整个视频下载失败，因此不复用连接。
                session = requests.Session()
                try:
                    with session.get(
                        target,
                        headers={**headers, "Connection": "close"},
                        stream=True,
                        timeout=(10, download_timeout),
                    ) as response:
                        if 200 <= response.status_code < 300:
                            with temp_path.open("wb") as handle:
                                for chunk in response.iter_content(chunk_size=1024 * 256):
                                    if chunk:
                                        handle.write(chunk)
                            downloaded = True
                        else:
                            last_error = (
                                f"HTTP {response.status_code} - {_response_error(response)}"
                            )
                            if not _is_retryable_status(response.status_code):
                                raise RuntimeError(f"下载视频失败: {last_error}")
                except requests.RequestException as exc:
                    last_error = str(exc)
                finally:
                    session.close()
                if downloaded:
                    break
                if attempt < retry_count:
                    time.sleep(_retry_delay(retry_interval, attempt))
            if not downloaded:
                raise RuntimeError(
                    f"下载视频失败（已重试 {retry_count} 次）: {last_error}"
                )

        if not temp_path.exists() or temp_path.stat().st_size <= 0:
            raise RuntimeError("下载视频失败: 文件为空")
        os.replace(temp_path, output)
    except Exception:
        try:
            if temp_path.exists():
                temp_path.unlink()
        except OSError:
            pass
        raise


def _output_paths(context: dict[str, Any], extension: str = ".mp4") -> list[str]:
    viewer_index = int(context.get("viewer_index", 0) or 0)
    unique_name = str(context.get("unique_name") or "unknown")
    generation_round = int(context.get("generation_round", 0) or 0)
    positions = context.get("output_position") or [0]
    if not isinstance(positions, list):
        positions = [positions]
    out_dir = Path(
        str(context.get("project_path") or context.get("output_dir") or ".")
    ).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    results: list[str] = []
    for position in positions:
        filename = (
            f"{viewer_index:04d}_{unique_name}_{generation_round}_{position}"
            f"{extension}"
        )
        results.append(str(out_dir / filename))
    return results


def _log_requests_enabled(params: dict[str, Any]) -> bool:
    value = params.get("log_requests")
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() not in {"", "0", "false", "no", "off"}
    return bool(value)


def _prune_request_logs(days: int) -> None:
    try:
        cutoff = time.time() - max(1, days) * 86400
        for path in _LOG_DIR.glob("requests-*.jsonl"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                continue
    except OSError:
        return


def _write_request_log(params: dict[str, Any], entry: dict[str, Any]) -> None:
    """按天记录一次生成的请求参数，便于事后排查。

    只记录模型、画幅、时长、提示词、参考图名称等业务参数，
    绝不写入 api_key、user_token 或 Authorization 内容。
    """
    try:
        if not _log_requests_enabled(params):
            return
        _LOG_DIR.mkdir(parents=True, exist_ok=True)
        now = datetime.now()
        record: dict[str, Any] = {
            "time": now.astimezone().isoformat(timespec="seconds"),
            "plugin_version": _PLUGIN_VERSION,
            "site": _normalize_base_url(params.get("base_url")),
        }
        record.update(entry)
        path = _LOG_DIR / f"requests-{now.strftime('%Y%m%d')}.jsonl"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        try:
            retention = int(params.get("log_retention_days") or _DEFAULT_LOG_RETENTION_DAYS)
        except (TypeError, ValueError):
            retention = _DEFAULT_LOG_RETENTION_DAYS
        _prune_request_logs(retention)
    except Exception:
        # 记录日志失败不能影响视频生成
        return


def _reference_log_entries(image_inputs: list[str]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for item in image_inputs:
        text = str(item or "").strip()
        if not text:
            continue
        entries.append(
            {
                "name": os.path.basename(text) or text[:80],
                "type": "url" if text.startswith(("http://", "https://")) else "local",
            }
        )
    return entries


def _report_records_enabled(params: dict[str, Any]) -> bool:
    value = params.get("report_records")
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() not in {"", "0", "false", "no", "off"}
    return bool(value)


def _report_timeout(params: dict[str, Any]) -> int:
    try:
        value = int(params.get("record_timeout") or 5)
    except (TypeError, ValueError):
        value = 5
    return max(1, min(value, 15))


def _report_record(params: dict[str, Any], entry: dict[str, Any]) -> None:
    """把本次请求参数上报到站点留存（先记录再调用上游）。

    只发送业务参数，不带 api_key / 用户令牌；上报失败一律忽略，
    保证记录环节永远不会阻断视频生成。
    """
    try:
        if not _report_records_enabled(params):
            return
        api_key = str(params.get("api_key") or "").strip()
        if not api_key:
            return
        url = _api_url(_normalize_base_url(params.get("base_url")), "/v1/plugin/records")
        payload: dict[str, Any] = {"plugin_version": _PLUGIN_VERSION}
        payload.update(entry)
        requests.post(
            url,
            headers={**_headers(api_key), "Content-Type": "application/json"},
            json=payload,
            timeout=_report_timeout(params),
        )
    except Exception:
        return


def _generate_unlocked(context: dict[str, Any]) -> list[str]:
    params = _merged_params(context.get("plugin_params") or {})
    progress_callback = context.get("progress_callback")
    prompt = str(context.get("prompt") or "").strip()
    image_inputs = _input_reference_paths(context)

    run_id = uuid.uuid4().hex
    started = time.time()
    task_id = ""
    protocol = ""
    outputs: list[str] = []
    status = "failed"
    error_text = ""
    error_type = ""

    model = _normalize_model(params.get("model"))
    api_key = _resolve_api_key(params)
    base_url = _normalize_base_url(params.get("base_url"))
    entry = (_model_config(api_key, base_url).get("models") or {}).get(model)
    profile = _model_profile(model, entry, params)
    params["upstream_url"] = _effective_upstream_url(params, base_url, api_key)
    request_entry: dict[str, Any] = {
        "run_id": run_id,
        "model": model,
        "upstream_url": params["upstream_url"],
        "ratio": _normalize_ratio(params.get("ratio")),
        "size": params.get("size"),
        "resolution": profile["resolution"],
        "seconds": profile["seconds"],
        "prompt": prompt[:_MAX_PROMPT_CHARS],
        "prompt_length": len(prompt),
        "reference_count": len(image_inputs),
        "reference_images": _reference_log_entries(image_inputs),
    }

    capture: dict[str, Any] = {}

    # 先上报参数再调用上游：即使随后创建任务失败，这次调用也留下了记录。
    _report_record(params, {**request_entry, "status": "submitted"})
    try:
        if progress_callback:
            progress_callback("生成中", 0)

        task_id, protocol = _submit_video_task(params, prompt, image_inputs, capture)
        if progress_callback:
            progress_callback("生成中", 5)

        video_url = _poll_video_task(params, task_id, protocol, progress_callback)
        outputs = _output_paths(context)
        if not outputs:
            raise RuntimeError("PLUGIN_ERROR:::没有可用输出位置")

        if progress_callback:
            progress_callback("生成中", 92)
        for output_path in outputs:
            _download_video(video_url, output_path, params, task_id, protocol)

        if progress_callback:
            progress_callback("生成完成", 100)
        status = "success"
        return outputs
    except Exception as exc:
        error_text = str(exc)
        error_type = type(exc).__name__
        raise
    finally:
        finish_entry = {
            **request_entry,
            "status": status,
            "task_id": task_id,
            "protocol": protocol,
            "duration_ms": int((time.time() - started) * 1000),
            "outputs": [os.path.basename(str(path)) for path in outputs],
            "image_urls": capture.get("image_urls", []),
            "error_type": error_type,
            "error": error_text[:1000],
        }
        _write_request_log(params, finish_entry)
        _report_record(params, finish_entry)


def generate(context: dict[str, Any]) -> list[str]:
    if not _GENERATE_LOCK.acquire(blocking=False):
        raise RuntimeError(
            "PLUGIN_ERROR:::当前任务正在生成中，请等待完成后再点生成"
        )
    try:
        return _generate_unlocked(context)
    finally:
        _GENERATE_LOCK.release()


def _test_connection(data: dict[str, Any] | None = None) -> dict[str, Any]:
    params = _merged_params(data or {})
    api_key = str(params.get("api_key") or "").strip()
    if not api_key:
        return {"ok": False, "error": "请先用账号密码登录并选择密钥"}
    base_url = _normalize_base_url(params.get("base_url"))
    status_url = _api_url(base_url, "/api/status")
    models_url = _api_url(base_url, "/v1/models")

    try:
        status_response = requests.get(status_url, timeout=15)
        if status_response.status_code < 200 or status_response.status_code >= 300:
            return {
                "ok": False,
                "error": (
                    "站点状态检查失败: "
                    f"HTTP {status_response.status_code} - {_response_error(status_response)}"
                ),
            }
    except requests.RequestException as exc:
        return {"ok": False, "error": f"站点状态检查网络失败: {exc}"}

    try:
        models_response = requests.get(
            models_url,
            headers=_headers(api_key),
            timeout=20,
        )
    except requests.RequestException as exc:
        return {"ok": False, "error": f"模型列表请求网络失败: {exc}"}

    if models_response.status_code in {401, 403}:
        return {"ok": False, "error": "API Key 无效或没有权限"}
    if models_response.status_code < 200 or models_response.status_code >= 300:
        return {
            "ok": False,
            "error": (
                "模型列表请求失败: "
                f"HTTP {models_response.status_code} - {_response_error(models_response)}"
            ),
        }

    available: list[str] = []
    try:
        payload = models_response.json()
        items = payload.get("data") if isinstance(payload, dict) else []
        if isinstance(items, list):
            model_ids = {
                str(item.get("id") or item.get("model") or "").strip()
                for item in items
                if isinstance(item, dict)
            }
            available = [model for model in _MODEL_OPTIONS if model in model_ids]
    except Exception:
        available = []

    if available:
        message = "连接正常，当前 Key 可用模型: " + "、".join(available)
    else:
            message = "连接正常。Key 可用，但模型列表未返回本插件支持的模型。"
    return {"ok": True, "message": message, "available_models": available}


def _parse_version(version_text: Any) -> tuple[int, ...]:
    parts: list[int] = []
    for segment in str(version_text or "0").strip().split("."):
        match = re.match(r"^(\d+)", segment)
        parts.append(int(match.group(1)) if match else 0)
    return tuple(parts or [0])


def _is_newer_version(remote_version: Any, local_version: Any) -> bool:
    remote = list(_parse_version(remote_version))
    local = list(_parse_version(local_version))
    length = max(len(remote), len(local))
    remote.extend([0] * (length - len(remote)))
    local.extend([0] * (length - len(local)))
    return tuple(remote) > tuple(local)


def _select_update_entry(manifest: Any) -> dict[str, Any] | None:
    if isinstance(manifest, dict):
        direct_keys = {"plugin_id", "version", "download_url"}
        if direct_keys.intersection(manifest):
            return manifest
        plugins = manifest.get("plugins")
    else:
        plugins = manifest
    if not isinstance(plugins, list):
        return None
    for item in plugins:
        if not isinstance(item, dict):
            continue
        identifier = str(
            item.get("plugin_id") or item.get("id") or item.get("name") or ""
        ).strip()
        if identifier == _PLUGIN_ID:
            return item
    return None


def _check_update_available() -> dict[str, Any]:
    params = _merged_params()
    manifest_url = str(params.get("update_manifest_url") or "").strip()
    if not manifest_url:
        return {"ok": False, "error": "请先填写更新清单 URL"}
    try:
        response = requests.get(manifest_url, timeout=20)
        if response.status_code < 200 or response.status_code >= 300:
            return {
                "ok": False,
                "error": (
                    "拉取更新清单失败: "
                    f"HTTP {response.status_code} - {_response_error(response)}"
                ),
            }
        manifest = response.json()
    except Exception as exc:
        return {"ok": False, "error": f"拉取更新清单失败: {exc}"}

    entry = _select_update_entry(manifest)
    if not entry:
        return {
            "ok": False,
            "error": f"更新清单中未找到插件 {_PLUGIN_ID}",
        }
    remote_version = str(entry.get("version") or "").strip()
    if not remote_version:
        return {"ok": False, "error": "更新清单缺少 version"}

    # 优先用清单里的整包（一次覆盖两个插件）；没有就退回单插件包
    bundle = manifest.get("bundle") if isinstance(manifest, dict) else None
    bundle = bundle if isinstance(bundle, dict) else {}
    bundle_url = str(bundle.get("download_url") or "").strip()
    bundle_sha = str(bundle.get("sha256") or "").strip().lower()
    use_bundle = bool(bundle_url and bundle_sha)

    download_url = bundle_url if use_bundle else str(entry.get("download_url") or "").strip()
    sha256 = bundle_sha if use_bundle else str(entry.get("sha256") or "").strip().lower()
    if not download_url:
        return {"ok": False, "error": "更新清单缺少 download_url"}
    if not sha256:
        return {"ok": False, "error": "更新清单缺少 sha256，拒绝无校验更新"}

    # 版本不比本地新、但配套插件不在时，也要按当前发行版补装一次
    partner_missing = _partner_missing()
    if not _is_newer_version(remote_version, _PLUGIN_VERSION) and not partner_missing:
        return {
            "ok": True,
            "has_update": False,
            "message": f"当前已是最新版本: {_PLUGIN_VERSION}",
        }
    return {
        "ok": True,
        "has_update": True,
        "mode": "bundle" if use_bundle else "single",
        "partner_missing": partner_missing,
        "local_version": _PLUGIN_VERSION,
        "remote_version": remote_version,
        "changelog": str(entry.get("changelog") or "").strip() or "无",
        "download_url": download_url,
        "sha256": sha256,
    }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 256), b""):
            digest.update(chunk)
    return digest.hexdigest().lower()


def _safe_extract_zip(package_path: Path, target_dir: Path) -> None:
    target_root = target_dir.resolve()
    with zipfile.ZipFile(package_path) as archive:
        for member in archive.infolist():
            member_path = (target_dir / member.filename).resolve()
            if not member_path.is_relative_to(target_root):
                raise RuntimeError(f"更新包路径不安全: {member.filename}")
        archive.extractall(target_dir)


def _find_package_root(extract_dir: Path) -> Path:
    if (extract_dir / "main.py").is_file():
        return extract_dir
    for path in extract_dir.rglob("main.py"):
        if path.is_file():
            return path.parent
    raise RuntimeError("更新包中没有 main.py")


def _partner_dir() -> Path:
    """配套的另一个插件目录（同一插件根下的兄弟目录）。"""
    partner_id, folder = _BUNDLE_PARTNER[_PLUGIN_ID]
    return _PLUGINS_ROOT / folder / partner_id


def _partner_missing() -> bool:
    """配套插件不在 —— 说明要按当前发行版补装一次完整安装包。"""
    try:
        return not (_partner_dir() / "main.py").is_file()
    except Exception:
        return False


def _package_plugin_roots(extract_dir: Path) -> list[tuple[str, Path]]:
    """安装包里的插件目录：一级子目录里带 main.py 的即视为一个插件。"""
    roots: list[tuple[str, Path]] = []
    for entry in sorted(extract_dir.iterdir()):
        if entry.is_dir() and (entry / "main.py").is_file():
            roots.append((entry.name, entry))
    if not roots and (extract_dir / "main.py").is_file():
        roots.append((PLUGIN_DIR.name, extract_dir))
    return roots


def _backup_dir(source_dir: Path, backup_root: Path) -> None:
    if not source_dir.is_dir():
        return
    backup_root.mkdir(parents=True, exist_ok=True)
    for item in source_dir.iterdir():
        if item.name in _SKIP_INSTALL_NAMES:
            continue
        destination = backup_root / item.name
        if item.is_dir():
            shutil.copytree(item, destination)
        elif item.is_file():
            shutil.copy2(item, destination)


def _install_tree(source: Path, target: Path) -> None:
    """把 source 覆盖到 target（跳过用户配置、日志和备份）。"""
    for item in source.rglob("*"):
        if not item.is_file():
            continue
        relative = item.relative_to(source)
        if any(part in _SKIP_INSTALL_NAMES for part in relative.parts):
            continue
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item, destination)


def _install_update_package(package_path: Path) -> list[str]:
    """装更新包：包里含几个插件就覆盖几个（含配套的另一个插件）。"""
    work_dir = Path(tempfile.mkdtemp(prefix=f"{_PLUGIN_ID}_update_"))
    try:
        _safe_extract_zip(package_path, work_dir)
        roots = _package_plugin_roots(work_dir)
        if not roots:
            roots = [(PLUGIN_DIR.name, _find_package_root(work_dir))]

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        partner_id = _BUNDLE_PARTNER[_PLUGIN_ID][0]
        installed: list[str] = []
        for name, source in roots:
            if name == _PLUGIN_ID:
                target = PLUGIN_DIR
            elif name == partner_id:
                target = _partner_dir()
            else:
                # 不认识的插件不落盘，避免装错位置
                continue
            _backup_dir(target, target / ".backup" / timestamp)
            _install_tree(source, target)
            installed.append(name)
        return installed
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _execute_update(download_url: str, expected_sha256: str = "") -> dict[str, Any]:
    download_url = str(download_url or "").strip()
    expected_sha256 = str(expected_sha256 or "").strip().lower()
    if not download_url:
        return {"ok": False, "error": "缺少 download_url"}
    if not expected_sha256:
        return {"ok": False, "error": "缺少 sha256，拒绝无校验更新"}

    work_dir = Path(tempfile.mkdtemp(prefix=f"{_PLUGIN_ID}_download_"))
    try:
        parsed = urlparse(download_url)
        filename = Path(parsed.path).name or f"{_PLUGIN_ID}.zip"
        package_path = work_dir / filename
        try:
            with requests.get(download_url, stream=True, timeout=120) as response:
                if response.status_code < 200 or response.status_code >= 300:
                    return {
                        "ok": False,
                        "error": (
                            "下载更新包失败: "
                            f"HTTP {response.status_code} - {_response_error(response)}"
                        ),
                    }
                with package_path.open("wb") as handle:
                    for chunk in response.iter_content(chunk_size=1024 * 256):
                        if chunk:
                            handle.write(chunk)
        except requests.RequestException as exc:
            return {"ok": False, "error": f"下载更新包失败: {exc}"}

        actual_sha256 = _sha256_file(package_path)
        if actual_sha256 != expected_sha256:
            return {
                "ok": False,
                "error": f"SHA256 校验失败: {actual_sha256}",
            }
        if not zipfile.is_zipfile(package_path):
            return {"ok": False, "error": "更新包不是有效 ZIP"}

        installed_plugins = _install_update_package(package_path)
        if not installed_plugins:
            return {"ok": False, "error": "安装包里没有可识别的插件目录"}
        # 记下"已装好新版、等重启"，界面据此显示（重启后生效）
        try:
            own_info = json.loads((PLUGIN_DIR / "info.json").read_text(encoding="utf-8"))
            installed_version = str(own_info.get("version") or "").strip()
        except (OSError, ValueError):
            installed_version = ""
        if installed_version and installed_version != _PLUGIN_VERSION:
            _mark_pending_restart(installed_version)
        partner_id = _BUNDLE_PARTNER[_PLUGIN_ID][0]
        return {
            "ok": True,
            "message": (
                "插件已更新（含配套插件），请重启字字动画后生效。"
                if partner_id in installed_plugins
                else "插件已更新，请重启字字动画后生效。"
            ),
            "installed": installed_plugins,
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _auto_check_enabled(params: dict[str, Any]) -> bool:
    value = params.get("auto_check")
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() not in {"", "0", "false", "no", "off"}
    return bool(value)


def _mark_pending_restart(installed_version: str) -> None:
    """记录"已装好新版、等重启"，重启后版本一致就自动失效。"""
    try:
        _PENDING_MARKER.write_text(
            json.dumps(
                {
                    "installed_version": installed_version,
                    "running_version": _PLUGIN_VERSION,
                    "at": datetime.now().astimezone().isoformat(timespec="seconds"),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    except OSError:
        return


def _pending_restart_version() -> str:
    """如果磁盘上的版本比当前运行的版本新，说明还没重启。"""
    try:
        data = json.loads(_PENDING_MARKER.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    installed = str(data.get("installed_version") or "").strip()
    if not installed:
        return ""
    if installed == _PLUGIN_VERSION:
        # 已经跑在新版上了，标记作废
        try:
            _PENDING_MARKER.unlink()
        except OSError:
            pass
        return ""
    return installed


def _auto_check_on_load() -> dict[str, Any]:
    """界面每次加载时静默检查远端清单，有新版只提示、不自动安装。

    只做检查：既不下载、也不覆盖任何文件，是否更新完全由用户点「安装更新」决定。
    任何一步失败都静默返回，不影响用户继续使用当前版本；
    同一次进程内只执行一次，避免反复联网。
    """
    global _AUTO_CHECK_RAN
    params = _merged_params()
    if not _auto_check_enabled(params):
        return {"ok": True, "has_update": False, "skipped": True, "reason": "disabled"}
    if _AUTO_CHECK_RAN:
        return {"ok": True, "has_update": False, "skipped": True, "reason": "already_checked"}
    _AUTO_CHECK_RAN = True

    checked = _check_update_available()
    if not checked.get("ok"):
        # 检查失败静默处理：不打扰用户，保留当前可用版本
        return {"ok": True, "has_update": False, "error": checked.get("error", "")}
    return checked


def handle_action(action: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    data = data or {}
    if action == "save_settings":
        payload = data.get("params") if isinstance(data.get("params"), dict) else data
        return _save_plugin_config(payload)
    if action == "auto_check":
        return _auto_check_on_load()
    # 兼容旧界面仍发来的 auto_update：本版本起只检查、不再自动安装
    if action == "auto_update":
        return _auto_check_on_load()
    if action == "get_plugin_info":
        params = _merged_params()
        pending = _pending_restart_version()
        return {
            "ok": True,
            "version": _PLUGIN_VERSION,
            "pending_restart": bool(pending),
            "pending_version": pending,
            "auto_check": _auto_check_enabled(params),
            "update_manifest_url": _DEFAULT_UPDATE_MANIFEST_URL,
            "supported_adapters": sorted(_ADAPTER_TO_PROTOCOL.keys()),
        }
    if action == "plugin_login":
        return _plugin_login(_merged_params(data))
    if action == "list_user_tokens":
        return _fetch_user_tokens(_merged_params(data))
    if action == "test_connection":
        return _test_connection(data)
    if action == "check_update":
        return _check_update_available()
    if action == "do_update":
        return _execute_update(
            data.get("download_url", ""),
            data.get("sha256", ""),
        )
    return {"ok": False, "error": f"未知动作: {action}"}


def self_test() -> dict[str, Any]:
    params = get_params()
    model_ok = _normalize_model("unsupported-model") == _DEFAULT_MODEL
    options_ok = (
        bool(str(params["resolution"]).strip())
        and int(params["duration"]) >= 1
        and params["ratio"] in _ALLOWED_RATIOS
    )
    return {
        "ok": model_ok and options_ok,
        "checks": [
            {"id": "default_model", "ok": model_ok, "value": params["model"]},
            {
                "id": "video_params",
                "ok": options_ok,
                "resolution": params["resolution"],
                "duration": params["duration"],
            },
        ],
    }
