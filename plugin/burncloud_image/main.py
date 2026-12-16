"""BurnCloud 图片插件（gpt-image-2 系列）。

链路：
  1. 用「站点账号 + 站点密码」登录（POST /v1/plugin/login），换回用户 Token 与该账号的
     API 密钥列表；用户 Token 存进 config.json，后续接口用它走站点 /api/...。
  2. 参考图直接内联成 data:URL 随请求发走（不经站点中转）。
  3. 生成请求统一发到登录返回的 api_base（apihk），不再走第二个站点地址，
     带 model / prompt / size / quality / n 与参考图字段。
  4. 结果按分镜槽位写盘，命名 {viewer_index:04d}_{unique_name}_{round}_{position}.ext。

本插件与视频插件完全独立：各自的 config.json、各自的用户 Token、各自的更新检查。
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
_PLUGIN_ID = "burncloud_image"
_PLUGIN_VERSION = "1.9.12"
_GENERATE_LOCK = threading.Lock()
_AUTO_CHECK_RAN = False
_PENDING_MARKER = PLUGIN_DIR / "update_pending.json"

_LOG_DIR = PLUGIN_DIR / "logs"
_DEFAULT_LOG_RETENTION_DAYS = 14
_MAX_PROMPT_CHARS = 4000

# 两个插件是一起发、一起升级的：更新时下载完整安装包，把这一对插件一起覆盖。
_PLUGINS_ROOT = PLUGIN_DIR.parent.parent
_BUNDLE_PARTNER = {
    "burncloud_seedance": ("burncloud_image", "image_plugins"),
    "burncloud_image": ("burncloud_seedance", "video_plugins"),
}
_KIND_FOLDERS = {
    "video": "video_plugins",
    "image": "image_plugins",
    "post_process": "post_process_plugins",
}
_SKIP_INSTALL_NAMES = {
    "config.json",
    "release",
    "__pycache__",
    ".backup",
    "logs",
    "update_pending.json",
}

# 站点：登录 / 密钥列表 / 模型清单 / 图片生成 / 记录上报全部走这一个地址（apihk）
_DEFAULT_BASE_URL = "https://apihk.burncloud.com"
_DEFAULT_UPDATE_MANIFEST_URL = (
    "https://apihk.burncloud.com/plugin-market/"
    "burncloud_image/manifest.json"
)

# 没有后台清单时用的兜底模型名（后台清单为准）
_MODEL_OPTIONS = [
    "gpt-image-2",
    "gpt-image-2-1k",
    "gpt-image-2-2k",
    "gpt-image-2-4k",
    "gpt-image-2-c",
    "gpt-image-2.5",
    "gpt-image-2.5-flare",
    "gpt-image-2.5-sunburst",
    "gpt-image-2.6",
]
_DEFAULT_MODEL = "gpt-image-2"

_DEFAULT_SIZES = ["1024x1024", "1536x1024", "1024x1536", "auto"]
_DEFAULT_SIZE = "1024x1024"
_DEFAULT_QUALITIES = ["auto", "low", "medium", "high"]
_DEFAULT_QUALITY = "auto"
_DEFAULT_MAX_IMAGES = 4
_HARD_MAX_IMAGES = 16
_DEFAULT_REFERENCE_LIMIT = 16

# 参考图在请求体里的字段名，联调时可按上游口味切换
_REFERENCE_FIELDS = ("auto", "images", "image_urls", "image", "off")
_DEFAULT_REFERENCE_FIELD = "auto"

_DEFAULT_RATIO_SIZES = {
    "1:1": "1024x1024",
    "16:9": "1536x1024",
    "9:16": "1024x1536",
}

_DEFAULT_PARAMS = {
    "username": "",
    "user_token": "",
    "user_token_id": "",
    "user_token_name": "",
    "api_key": "",
    "base_url": _DEFAULT_BASE_URL,
    # 上游地址恒等于 base_url（登录返回的 api_base）；这里保留字段只为兼容老配置
    "upstream_url": "",
    "model": _DEFAULT_MODEL,
    "size": _DEFAULT_SIZE,
    "ratio": "1:1",
    "quality": _DEFAULT_QUALITY,
    "images": 1,
    "reference_field": _DEFAULT_REFERENCE_FIELD,
    "response_format": "",
    "timeout": 300,
    "retry_count": 3,
    "retry_interval": 2,
    "download_retry_count": 3,
    "max_reference_images": _DEFAULT_REFERENCE_LIMIT,
    "update_manifest_url": _DEFAULT_UPDATE_MANIFEST_URL,
    "log_requests": True,
    "log_retention_days": _DEFAULT_LOG_RETENTION_DAYS,
    "auto_check": True,
}

# 站点手动清单缓存（10 分钟）
_MODEL_CONFIG_TTL = 600
_MODEL_CONFIG: dict[str, Any] = {"at": 0.0, "models": {}, "order": []}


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
        "size",
        "ratio",
        "quality",
        "images",
        "reference_field",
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
    """统一去掉结尾的 /v1 与斜杠；留空表示"没自己配过"。"""
    url = str(value or "").strip().rstrip("/")
    if not url:
        return ""
    # 统一去掉结尾的 /v1，拼接时再补
    if url.lower().endswith("/v1"):
        url = url[:-3].rstrip("/")
    return url


def _normalize_model(value: Any) -> str:
    model = str(value or "").strip()
    if not model:
        return _DEFAULT_MODEL
    # 兼容历史配置：老界面把下拉显示写成"模型名（显示名）"，这里剥掉括号后缀
    cleaned = re.sub(r"[（(][^（）()]*[）)]$", "", model).strip()
    return cleaned or model


def _normalize_size(value: Any, allowed: list[str] | None = None, fallback: str = "") -> str:
    """不传 allowed 时只做空白兜底，允许后台清单里的任意尺寸串。"""
    size = str(value or "").strip()
    if not allowed:
        return size or _DEFAULT_SIZE
    options = [str(item).strip() for item in allowed if str(item).strip()]
    if not options:
        return size or _DEFAULT_SIZE
    if size in options:
        return size
    if fallback and fallback in options:
        return fallback
    if _DEFAULT_SIZE in options:
        return _DEFAULT_SIZE
    return options[0]


def _normalize_quality(value: Any, allowed: list[str] | None = None, fallback: str = "") -> str:
    """不传 allowed 时只做空白兜底，允许后台清单里的任意质量串。"""
    quality = str(value or "").strip()
    if not allowed:
        return quality or _DEFAULT_QUALITY
    options = [str(item).strip() for item in allowed if str(item).strip()]
    if not options:
        return quality or _DEFAULT_QUALITY
    if quality and quality in options:
        return quality
    if fallback and fallback in options:
        return fallback
    return options[0]


def _normalize_count(value: Any, maximum: int = _DEFAULT_MAX_IMAGES) -> int:
    try:
        count = int(value)
    except (TypeError, ValueError):
        count = 1
    return max(1, min(count, max(1, int(maximum))))


def _normalize_reference_field(value: Any) -> str:
    field = str(value or "").strip().lower()
    return field if field in _REFERENCE_FIELDS else _DEFAULT_REFERENCE_FIELD


def _merged_params(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    params = _DEFAULT_PARAMS.copy()
    params.update(_load_plugin_config())
    if overrides:
        params.update(overrides)
    params["username"] = str(params.get("username") or "").strip()
    for key in ("user_token", "user_token_id", "user_token_name", "api_key"):
        params[key] = str(params.get(key) or "").strip()
    params["base_url"] = _normalize_base_url(params.get("base_url"))
    params["upstream_url"] = _normalize_upstream_url(params.get("upstream_url"))
    params["model"] = _normalize_model(params.get("model"))
    params["size"] = _normalize_size(params.get("size"))
    params["quality"] = _normalize_quality(params.get("quality"))
    params["images"] = _normalize_count(params.get("images"), _HARD_MAX_IMAGES)
    params["reference_field"] = _normalize_reference_field(params.get("reference_field"))
    params["response_format"] = str(params.get("response_format") or "").strip()
    params["update_manifest_url"] = _DEFAULT_UPDATE_MANIFEST_URL
    try:
        params["timeout"] = max(10, int(params.get("timeout") or 300))
    except (TypeError, ValueError):
        params["timeout"] = 300
    # 显式写 0 也要生效（原来 `or 2` 会把 0 变成 2）。
    for key, default, minimum, maximum in (
        ("retry_count", 3, 0, 8),
        ("retry_interval", 2, 1, 60),
        ("download_retry_count", 3, 0, 8),
    ):
        raw = params.get(key)
        try:
            value = default if raw is None or str(raw).strip() == "" else int(raw)
        except (TypeError, ValueError):
            value = default
        params[key] = max(minimum, min(value, maximum))
    try:
        params["max_reference_images"] = max(
            0, min(int(params.get("max_reference_images") or _DEFAULT_REFERENCE_LIMIT), 20)
        )
    except (TypeError, ValueError):
        params["max_reference_images"] = _DEFAULT_REFERENCE_LIMIT
    return params


def get_info() -> dict[str, Any]:
    return {
        "name": "BurnCloud 图片中转",
        "description": (
            "通过 BurnCloud 站点调用 gpt-image-2 系列图片模型；"
            "尺寸、质量、张数上限由后台模型清单维护。"
        ),
        "version": _PLUGIN_VERSION,
        "author": "Codex",
        "images_per_batch": 1,
    }


def get_params() -> dict[str, Any]:
    return _merged_params()


def _api_url(base_url: str, path: str) -> str:
    return f"{str(base_url).rstrip('/')}{path}"


def _headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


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


def _is_retryable_status(status_code: int) -> bool:
    return status_code in {429, 500, 502, 503, 504}


def _retry_delay(base_interval: int, attempt: int, cap: int = 30) -> float:
    """指数退避 + 抖动：2s、4s、8s…（封顶 cap），抖动避免重试撞在一起。"""
    delay = min(max(1, int(base_interval)) * (2 ** max(0, int(attempt))), cap)
    return delay + random.uniform(0, delay * 0.25)


def _retryable_generation_response(response: requests.Response) -> bool:
    """只有「确定还没出图」的失败才自动重试。

    站点到上游的传输失败（报文含 do request failed，上游一个字节都没回）与
    429/502/503/504 重试是安全的；其余 500 可能是上游已经出图后才报错，
    重试会造成重复计费，因此按不可重试处理。
    """
    if response.status_code not in {429, 500, 502, 503, 504}:
        return False
    if response.status_code != 500:
        return True
    body = (response.text or "")[:2000].lower()
    return "do request failed" in body or "do_request_failed" in body


# ---------------------------------------------------------------------------
# 站点：密钥列表 + 后台模型清单
# ---------------------------------------------------------------------------


def _fetch_user_tokens(params: dict[str, Any]) -> dict[str, Any]:
    user_token = str(params.get("user_token") or "").strip()
    if not user_token:
        return {"ok": False, "error": "请先用账号密码登录"}

    base_url = _normalize_base_url(params.get("base_url"))
    # 密钥列表用用户 Token 直接调站点 /api/...（不再有第二个站点地址）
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
    items = data.get("items") if isinstance(data, dict) else data
    if not isinstance(items, list):
        items = []

    now = int(time.time())
    tokens: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        token_id = str(item.get("id") or "").strip()
        if not token_id:
            continue
        try:
            status = int(item.get("status") or 0)
        except (TypeError, ValueError):
            status = 0
        if status != 1:
            continue
        try:
            expired_time = int(
                item.get("expired_time") if item.get("expired_time") is not None else -1
            )
        except (TypeError, ValueError):
            expired_time = -1
        if expired_time > 0 and expired_time < now:
            continue
        unlimited = item.get("unlimited_quota")
        if isinstance(unlimited, str):
            unlimited = unlimited.strip().lower() in {"1", "true", "yes", "on"}
        if not unlimited:
            try:
                remain = int(item.get("remain_quota") or 0)
            except (TypeError, ValueError):
                remain = 0
            if remain <= 0:
                continue
        tokens.append(
            {
                "id": token_id,
                "name": str(item.get("name") or token_id).strip(),
                "masked_key": str(item.get("key") or "").strip(),
                "status": item.get("status"),
                "expired_time": item.get("expired_time"),
                "remain_quota": item.get("remain_quota"),
                "unlimited_quota": item.get("unlimited_quota"),
            }
        )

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
    # 顺便把后台图片模型清单带回来（公开只读），界面按它过滤/排序并给出尺寸选项。
    # 默认走 600 秒 TTL 缓存，只有界面点 ↻（refresh=True）才强制联网刷新，
    # 否则每次打开面板/切模型都要多等一次站点往返。
    result["models"] = _list_model_config(base_url, force=bool(params.get("refresh")))
    result["upstream_url"] = base_url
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

    这样界面不必先向宿主读密钥列表，宿主那一步慢或没回也不影响出图。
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
    except Exception:  # noqa: BLE001 - 落盘失败不影响本次出图
        pass
    params["api_key"] = key
    return key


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
                "User-Agent": f"TypeTale-BurnCloud-Image/{_PLUGIN_VERSION}",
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

    # 顺带把后台图片模型清单带回来（公开只读；清单缓存 10 分钟）
    models = _list_model_config(api_base, force=True)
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
        "upstream_url": api_base,
    }


def _fetch_model_config(base_url: str) -> dict[str, Any]:
    """读取后台维护的图片模型清单。

    这个接口对图片清单是公开只读的（不需要令牌）。失败返回空字典
    （插件回退到内置默认档位）。
    """
    try:
        response = requests.get(
            _api_url(base_url, "/v1/plugin/models?kind=image&public=1"),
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
    return {
        "models": mapping,
        "order": order,
        "updated_at": (data or {}).get("updated_at", ""),
        "upstream_url": _normalize_upstream_url(
            ((data or {}).get("upstream") or {}).get("base_url")
            if isinstance((data or {}).get("upstream"), dict)
            else ""
        ),
    }


def _model_config(base_url: str, force: bool = False) -> dict[str, Any]:
    now = time.time()
    cached = _MODEL_CONFIG.get("models")
    if not force and cached and now - float(_MODEL_CONFIG.get("at") or 0) < _MODEL_CONFIG_TTL:
        return _MODEL_CONFIG
    fresh = _fetch_model_config(base_url)
    if fresh:
        _MODEL_CONFIG.update({"at": now, **fresh})
    return _MODEL_CONFIG


def _list_model_config(base_url: str, force: bool = True) -> list[dict[str, Any]]:
    """按清单顺序返回原始条目（给界面用）。"""
    config = _model_config(base_url, force=force)
    models = config.get("models") or {}
    return [models[name] for name in (config.get("order") or []) if name in models]


def _effective_upstream_url(base_url: str) -> str:
    """图片插件的上游恒等于站点地址（登录返回的 api_base），不再有第二个站点。"""
    return _normalize_base_url(base_url)


def _model_profile(model: Any, entry: dict[str, Any] | None = None) -> dict[str, Any]:
    """图片模型的能力：尺寸/质量/张数上限/参考图上限，清单优先，没有清单用默认。"""
    profile: dict[str, Any] = {
        "sizes": list(_DEFAULT_SIZES),
        "default_size": _DEFAULT_SIZE,
        "qualities": list(_DEFAULT_QUALITIES),
        "default_quality": _DEFAULT_QUALITY,
        "max_images": _DEFAULT_MAX_IMAGES,
        "reference_limit": _DEFAULT_REFERENCE_LIMIT,
    }
    if not isinstance(entry, dict):
        return profile
    sizes = [str(value).strip() for value in (entry.get("sizes") or []) if str(value).strip()]
    if sizes:
        profile["sizes"] = sizes
    default_size = str(entry.get("default_size") or "").strip()
    if default_size:
        profile["default_size"] = default_size
    qualities = [
        str(value).strip() for value in (entry.get("qualities") or []) if str(value).strip()
    ]
    if qualities:
        profile["qualities"] = qualities
    default_quality = str(entry.get("default_quality") or "").strip()
    if default_quality:
        profile["default_quality"] = default_quality
    try:
        profile["max_images"] = _normalize_count(
            entry.get("max_images") or profile["max_images"], _HARD_MAX_IMAGES
        )
    except (TypeError, ValueError):
        pass
    try:
        limit = int(entry.get("reference_limit"))
        profile["reference_limit"] = max(0, min(limit, 20))
    except (TypeError, ValueError):
        pass
    return profile


# ---------------------------------------------------------------------------
# 参考图：沿用视频插件那套「上传换公网链接」
# ---------------------------------------------------------------------------


def _input_reference_paths(context: dict[str, Any], limit: int = 20) -> list[str]:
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
    elif isinstance(reference_images, list):
        for item in reference_images:
            add(item)
    return values[: max(0, int(limit))] if limit else values


def _guess_mime(path: str) -> str:
    mime, _ = mimetypes.guess_type(path)
    return mime or "application/octet-stream"


def _reference_value(source: str) -> str:
    """参考图的值：公网链接 / data:URL 原样返回；本地文件转成 data:URL 直接随请求发走。

    图片插件的令牌属于上游站点，本站上传服务用不了，所以不再中转。
    """
    text = str(source or "").strip()
    if text.startswith(("http://", "https://", "data:")):
        return text
    if not os.path.isfile(text):
        raise RuntimeError(f"PLUGIN_ERROR:::参考图不存在: {text}")
    try:
        data = Path(text).read_bytes()
    except OSError as exc:
        raise RuntimeError(f"PLUGIN_ERROR:::读取参考图失败: {text}") from exc
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:{_guess_mime(text)};base64,{encoded}"

def _nested_value(payload: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if payload.get(key) not in (None, ""):
            return payload.get(key)
    for nested_key in ("data", "output", "result", "image", "images", "response"):
        nested = payload.get(nested_key)
        if isinstance(nested, dict):
            value = _nested_value(nested, keys)
            if value not in (None, ""):
                return value
        elif isinstance(nested, list):
            for item in nested:
                if isinstance(item, dict):
                    value = _nested_value(item, keys)
                    if value not in (None, ""):
                        return value
    return None


# ---------------------------------------------------------------------------
# 生成请求
# ---------------------------------------------------------------------------


def _reference_payload(values: list[str], mode: str) -> dict[str, Any]:
    """把参考图放进请求体：单张走 image，多张走 images（字段名可用 reference_field 调整）。"""
    if not values or mode == "off":
        return {}
    if mode == "images":
        return {"images": list(values)}
    if mode == "image_urls":
        return {"image_urls": list(values)}
    if mode == "image":
        return {"image": values[0] if len(values) == 1 else list(values)}
    # auto：单张走 image，多张走 images
    if len(values) == 1:
        return {"image": values[0]}
    return {"images": list(values)}


def _submit_image_task(
    params: dict[str, Any],
    prompt: str,
    image_inputs: list[str],
    count: int,
    capture: dict[str, Any],
) -> list[dict[str, Any]]:
    """调用上游图片接口，返回图片条目列表（b64_json 或 url）。"""
    api_key = str(params.get("api_key") or "").strip()
    if not api_key:
        raise RuntimeError("PLUGIN_ERROR:::没有可用密钥，请先用账号密码登录")
    upstream_url = _normalize_upstream_url(params.get("upstream_url")) or _normalize_base_url(
        params.get("base_url")
    )

    image_urls: list[str] = []
    if image_inputs:
        limit = int(params.get("max_reference_images") or _DEFAULT_REFERENCE_LIMIT)
        for source in image_inputs[: max(1, limit)]:
            image_urls.append(_reference_value(source))
    capture["image_urls"] = image_urls
    capture["upstream_url"] = upstream_url

    payload: dict[str, Any] = {
        "model": params["model"],
        "prompt": prompt[:_MAX_PROMPT_CHARS] if prompt else "",
        "size": params["size"],
        "n": max(1, int(count)),
    }
    quality = str(params.get("quality") or "").strip()
    if quality and quality != "auto":
        payload["quality"] = quality
    response_format = str(params.get("response_format") or "").strip()
    if response_format:
        payload["response_format"] = response_format
    payload.update(
        _reference_payload(image_urls, _normalize_reference_field(params.get("reference_field")))
    )
    capture["request_body"] = {
        key: value for key, value in payload.items() if key != "prompt"
    }
    capture["prompt"] = payload["prompt"]

    endpoint = _api_url(upstream_url, "/v1/images/generations")
    timeout = int(params.get("timeout") or 300)
    retry_count = int(params.get("retry_count") or 3)
    retry_interval = int(params.get("retry_interval") or 2)

    response = None
    last_error: Exception | None = None
    for attempt in range(retry_count + 1):
        try:
            response = requests.post(
                endpoint,
                headers={**_headers(api_key), "Content-Type": "application/json"},
                json=payload,
                timeout=timeout,
            )
        except requests.RequestException as exc:
            last_error = exc
            if attempt < retry_count:
                time.sleep(_retry_delay(retry_interval, attempt))
                continue
            raise RuntimeError(f"PLUGIN_ERROR:::请求上游失败: {exc}") from exc
        if _retryable_generation_response(response) and attempt < retry_count:
            time.sleep(_retry_delay(retry_interval, attempt))
            continue
        break

    if response is None:
        raise RuntimeError(f"PLUGIN_ERROR:::请求上游失败: {last_error}")
    if response.status_code in {401, 403}:
        raise RuntimeError("PLUGIN_ERROR:::上游密钥无效或没有权限")
    payload_json = _parse_json_response(response, "生成图片")
    items = _extract_image_items(payload_json)
    if not items:
        message = _response_error(response)
        raise RuntimeError(f"PLUGIN_ERROR:::上游没有返回图片: {message}")
    return items


def _extract_image_items(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """从上游响应里取出图片条目：{b64_json} 或 {url}。"""
    found: list[dict[str, Any]] = []

    def collect(value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                collect(item)
            return
        if isinstance(value, str):
            text = value.strip()
            if text.startswith(("http://", "https://")):
                found.append({"url": text})
            elif len(text) > 128 and re.fullmatch(r"[A-Za-z0-9+/=\s]+", text):
                found.append({"b64_json": text})
            return
        if not isinstance(value, dict):
            return
        b64 = value.get("b64_json") or value.get("b64") or value.get("image_base64")
        if isinstance(b64, str) and b64.strip():
            entry = {"b64_json": b64.strip()}
            mime = str(value.get("mime_type") or value.get("mime") or "").strip()
            if mime:
                entry["mime_type"] = mime
            found.append(entry)
            return
        for key in ("url", "image_url", "imageUrl", "file_url"):
            url = value.get(key)
            if isinstance(url, str) and url.strip().startswith(("http://", "https://")):
                found.append({"url": url.strip()})
                return
        for key in ("images", "image", "data", "output", "result", "results", "content"):
            if key in value:
                collect(value.get(key))

    collect(payload)
    if not found:
        for key in ("data", "images", "output", "result"):
            if key in payload:
                collect(payload.get(key))
    # 去重（同一个 b64/url 只留一条）
    unique: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in found:
        marker = str(item.get("b64_json") or item.get("url") or "")
        if not marker or marker in seen:
            continue
        seen.add(marker)
        unique.append(item)
    return unique


def _detect_extension(data: bytes, mime: str = "") -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    lowered = str(mime or "").lower()
    if "jpeg" in lowered or "jpg" in lowered:
        return ".jpg"
    if "webp" in lowered:
        return ".webp"
    if "gif" in lowered:
        return ".gif"
    return ".png"


def _is_same_host(url: str, base_url: str) -> bool:
    try:
        return urlparse(url).netloc.lower() == urlparse(base_url).netloc.lower()
    except Exception:
        return False


def _fetch_image_bytes(
    item: dict[str, Any],
    params: dict[str, Any],
) -> tuple[bytes, str]:
    """把一条图片条目变成 (字节, mime)。"""
    b64 = item.get("b64_json")
    if b64:
        text = re.sub(r"\s+", "", str(b64))
        try:
            return base64.b64decode(text, validate=False), str(item.get("mime_type") or "")
        except Exception as exc:
            raise RuntimeError(f"PLUGIN_ERROR:::图片数据解码失败: {exc}") from exc

    url = str(item.get("url") or "").strip()
    if not url:
        raise RuntimeError("PLUGIN_ERROR:::上游返回的图片条目为空")

    upstream_url = _normalize_upstream_url(params.get("upstream_url")) or _normalize_base_url(
        params.get("base_url")
    )
    # 只有图片地址和上游同域时才带密钥，避免把密钥发给第三方存储
    headers = _headers(str(params.get("api_key") or "")) if _is_same_host(url, upstream_url) else {}
    try:
        retry_count = max(0, int(params.get("download_retry_count") or 3))
    except (TypeError, ValueError):
        retry_count = 3
    try:
        retry_interval = max(1, int(params.get("retry_interval") or 2))
    except (TypeError, ValueError):
        retry_interval = 2
    # 图片字节多是外链：单次超时收短到 60 秒，失败按 download_retry_count 重试，
    # 避免连接被重置时一路挂到 300 秒才报错。
    download_timeout = min(int(params.get("timeout") or 300), 60)
    last_error = ""
    for attempt in range(retry_count + 1):
        # 每次尝试都用全新连接：远端掐掉空闲 keep-alive 连接时，urllib3 会在
        # 复用连接的 TLS 校验（_validate_conn）阶段抛 ProtocolError
        # （Connection aborted / ConnectionResetError），让整张图下载失败。
        session = requests.Session()
        try:
            response = session.get(
                url,
                headers={**headers, "Connection": "close"},
                timeout=(10, download_timeout),
            )
        except requests.RequestException as exc:
            last_error = str(exc)
            _write_request_log(
                params,
                {
                    "action": "download_image",
                    "attempt": attempt + 1,
                    "of": retry_count + 1,
                    "host": urlparse(url).netloc,
                    "error": last_error[:300],
                },
            )
        else:
            if 200 <= response.status_code < 300:
                return response.content, str(response.headers.get("Content-Type") or "")
            last_error = f"HTTP {response.status_code} - {_response_error(response)}"
            if not _is_retryable_status(response.status_code):
                raise RuntimeError(f"PLUGIN_ERROR:::下载图片失败: {last_error}")
        finally:
            session.close()
        if attempt < retry_count:
            time.sleep(_retry_delay(retry_interval, attempt))
    raise RuntimeError(
        f"PLUGIN_ERROR:::下载图片失败（已重试 {retry_count} 次）: {last_error}"
    )


def _save_atomically(data: bytes, final_path: str) -> str:
    tmp_path = final_path + ".part"
    with open(tmp_path, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp_path, final_path)
    return final_path


def _output_paths(context: dict[str, Any], extension: str = ".png") -> list[str]:
    viewer_index = int(context.get("viewer_index", 0) or 0)
    unique_name = str(context.get("unique_name") or "unknown")
    generation_round = int(context.get("generation_round", 0) or 0)
    positions = context.get("output_position") or [0]
    if not isinstance(positions, list):
        positions = [positions]
    out_dir = Path(str(context.get("project_path") or context.get("output_dir") or ".")).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    results: list[str] = []
    for position in positions:
        filename = (
            f"{viewer_index:04d}_{unique_name}_{generation_round}_{position}{extension}"
        )
        results.append(str(out_dir / filename))
    return results


# ---------------------------------------------------------------------------
# 本地日志 + 站点记录上报
# ---------------------------------------------------------------------------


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
        if not _LOG_DIR.exists():
            return
        for path in _LOG_DIR.glob("requests-*.jsonl"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                continue
    except Exception:
        pass


def _write_request_log(params: dict[str, Any], entry: dict[str, Any]) -> None:
    if not _log_requests_enabled(params):
        return
    try:
        _LOG_DIR.mkdir(parents=True, exist_ok=True)
        day = datetime.now().strftime("%Y%m%d")
        line = json.dumps(
            {
                "at": datetime.now().astimezone().isoformat(timespec="seconds"),
                **entry,
            },
            ensure_ascii=False,
        )
        with (_LOG_DIR / f"requests-{day}.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        try:
            retention = int(params.get("log_retention_days") or _DEFAULT_LOG_RETENTION_DAYS)
        except (TypeError, ValueError):
            retention = _DEFAULT_LOG_RETENTION_DAYS
        _prune_request_logs(retention)
    except OSError:
        return


def _reference_log_entries(image_inputs: list[str]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for item in image_inputs:
        entries.append({"name": os.path.basename(str(item)), "source": str(item)})
    return entries


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def _generate_unlocked(context: dict[str, Any]) -> list[str]:
    params = _merged_params(context.get("plugin_params") or {})
    progress_callback = context.get("progress_callback")
    prompt = str(context.get("prompt") or "").strip()
    api_key = _resolve_api_key(params)
    base_url = _normalize_base_url(params.get("base_url"))
    model = _normalize_model(params.get("model"))
    entry = (_model_config(base_url).get("models") or {}).get(model)
    profile = _model_profile(model, entry)
    # 尺寸/质量以后台清单为准，清单里没有的档位回落到该模型默认值
    params = {
        **params,
        "size": _normalize_size(
            params.get("size"), profile.get("sizes"), str(profile.get("default_size") or "")
        ),
        "quality": _normalize_quality(
            params.get("quality"), profile.get("qualities"), str(profile.get("default_quality") or "")
        ),
    }
    params["upstream_url"] = _effective_upstream_url(base_url)

    if not api_key:
        raise RuntimeError("PLUGIN_ERROR:::没有可用密钥，请先用账号密码登录")

    reference_limit = int(profile.get("reference_limit") or _DEFAULT_REFERENCE_LIMIT)
    image_inputs = _input_reference_paths(context, min(reference_limit, 20))

    run_id = uuid.uuid4().hex
    started = time.time()
    status = "failed"
    error_text = ""
    error_type = ""
    outputs: list[str] = []
    capture: dict[str, Any] = {}

    # 槽位数决定本次要出几张：多槽位时至少凑齐槽位（不超过模型上限）
    slots = context.get("output_position") or [0]
    if not isinstance(slots, list):
        slots = [slots]
    max_images = int(profile.get("max_images") or _DEFAULT_MAX_IMAGES)
    requested = _normalize_count(params.get("images"), _HARD_MAX_IMAGES)
    count = max(requested, min(len(slots), max_images))
    count = max(1, min(count, max_images))

    request_entry: dict[str, Any] = {
        "run_id": run_id,
        "model": model,
        "size": params.get("size"),
        "quality": params.get("quality"),
        "images": count,
        "slots": len(slots),
        "prompt": prompt[:_MAX_PROMPT_CHARS],
        "prompt_length": len(prompt),
        "reference_count": len(image_inputs),
        "reference_images": _reference_log_entries(image_inputs),
        "upstream_url": params.get("upstream_url"),
    }

    # 图片插件的令牌属于上游站点，本站记录接口用不了，只写本机日志
    try:
        if progress_callback:
            progress_callback("生成中", 0)

        items = _submit_image_task(params, prompt, image_inputs, count, capture)
        if progress_callback:
            progress_callback("生成中", 60)

        images: list[tuple[bytes, str]] = []
        for item in items:
            images.append(_fetch_image_bytes(item, params))
        if not images:
            raise RuntimeError("PLUGIN_ERROR:::上游没有返回图片")

        extension = _detect_extension(images[0][0], images[0][1])
        outputs = _output_paths(context, extension)
        if not outputs:
            raise RuntimeError("PLUGIN_ERROR:::没有可用输出位置")

        if progress_callback:
            progress_callback("写入中", 85)
        for index, output_path in enumerate(outputs):
            data, mime = images[index % len(images)]
            _save_atomically(data, output_path)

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
            "duration_ms": int((time.time() - started) * 1000),
            "outputs": [os.path.basename(str(path)) for path in outputs],
            "image_urls": capture.get("image_urls", []),
            "request_body": capture.get("request_body", {}),
            "error_type": error_type,
            "error": error_text[:1000],
        }
        _write_request_log(params, finish_entry)


def generate(context: dict[str, Any]) -> list[str]:
    if not _GENERATE_LOCK.acquire(blocking=False):
        raise RuntimeError("PLUGIN_ERROR:::当前任务正在生成中，请等待完成后再点生成")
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
    upstream_url = _effective_upstream_url(base_url)

    try:
        status_response = requests.get(_api_url(upstream_url, "/api/status"), timeout=15)
        if status_response.status_code < 200 or status_response.status_code >= 300:
            return {
                "ok": False,
                "error": f"上游状态检查失败: HTTP {status_response.status_code}",
            }
    except requests.RequestException as exc:
        return {"ok": False, "error": f"上游状态检查网络失败: {exc}"}

    try:
        models_response = requests.get(
            _api_url(upstream_url, "/v1/models"),
            headers=_headers(api_key),
            timeout=20,
        )
    except requests.RequestException as exc:
        return {"ok": False, "error": f"上游模型列表请求网络失败: {exc}"}
    if models_response.status_code in {401, 403}:
        return {"ok": False, "error": f"{upstream_url} 不认这把密钥"}

    return {
        "ok": True,
        "message": "连接正常。",
        "site_url": base_url,
        "upstream_url": upstream_url,
    }


# ---------------------------------------------------------------------------
# 更新检查与安装
# ---------------------------------------------------------------------------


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
            entry_id = str(manifest.get("plugin_id") or "").strip()
            if not entry_id or entry_id == _PLUGIN_ID:
                return manifest
            return None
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
        return {"ok": False, "error": f"更新清单中未找到插件 {_PLUGIN_ID}"}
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
    """老式单插件包：根目录就是插件目录。"""
    if (extract_dir / "main.py").is_file():
        return extract_dir
    for path in extract_dir.rglob("main.py"):
        if path.is_file():
            return path.parent
    raise RuntimeError("更新包中没有 main.py")


def _plugin_kind(path: Path) -> str:
    try:
        info = json.loads((path / "info.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(info.get("type") or "").strip().lower()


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
            return {"ok": False, "error": f"SHA256 校验失败: {actual_sha256}"}
        if not zipfile.is_zipfile(package_path):
            return {"ok": False, "error": "更新包不是有效 ZIP"}

        installed_plugins = _install_update_package(package_path)
        if not installed_plugins:
            return {"ok": False, "error": "安装包里没有可识别的插件目录"}
        try:
            own_info = json.loads((PLUGIN_DIR / "info.json").read_text(encoding="utf-8"))
            installed_version = str(own_info.get("version") or "").strip()
        except (OSError, ValueError):
            installed_version = ""
        if installed_version and installed_version != _PLUGIN_VERSION:
            _mark_pending_restart(installed_version)
        partner_id = _BUNDLE_PARTNER[_PLUGIN_ID][0]
        message = (
            "插件已更新（含配套插件），请重启字字动画后生效。"
            if partner_id in installed_plugins
            else "插件已更新，请重启字字动画后生效。"
        )
        return {"ok": True, "message": message, "installed": installed_plugins}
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
    try:
        data = json.loads(_PENDING_MARKER.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    installed = str(data.get("installed_version") or "").strip()
    if not installed:
        return ""
    if installed == _PLUGIN_VERSION:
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
            "default_sizes": list(_DEFAULT_SIZES),
            "default_qualities": list(_DEFAULT_QUALITIES),
        }
    if action == "plugin_login":
        return _plugin_login(_merged_params(data))
    if action == "list_user_tokens":
        return _fetch_user_tokens(_merged_params(data))
    if action == "model_options":
        params = _merged_params(data)
        base_url = _normalize_base_url(params.get("base_url"))
        model = _normalize_model(params.get("model"))
        # 默认用 TTL 缓存里的清单；界面点 ↻ 时才带 refresh 强制刷新
        entry = (
            _model_config(base_url, force=bool(params.get("refresh"))).get("models") or {}
        ).get(model)
        return {
            "ok": True,
            "profile": _model_profile(model, entry),
            "upstream_url": _effective_upstream_url(base_url),
        }
    if action == "test_connection":
        return _test_connection(data)
    if action == "check_update":
        return _check_update_available()
    if action == "do_update":
        return _execute_update(data.get("download_url", ""), data.get("sha256", ""))
    return {"ok": False, "error": f"未知动作: {action}"}


def self_test() -> dict[str, Any]:
    params = get_params()
    model_ok = _normalize_model("unsupported-model") == "unsupported-model"
    size_ok = (
        _normalize_size("") == _DEFAULT_SIZE
        and _normalize_size("2048x2048") == "2048x2048"
        and _normalize_size("2048x2048", ["1024x1024"]) == "1024x1024"
    )
    count_ok = _normalize_count(999, _HARD_MAX_IMAGES) == _HARD_MAX_IMAGES
    return {
        "ok": model_ok and size_ok and count_ok,
        "checks": [
            {"id": "model_passthrough", "ok": model_ok, "value": params["model"]},
            {"id": "size_passthrough", "ok": size_ok, "value": params["size"]},
            {"id": "count_clamp", "ok": count_ok, "value": params["images"]},
        ],
    }
