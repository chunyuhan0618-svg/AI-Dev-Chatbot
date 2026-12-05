# -*- coding: utf-8 -*-
"""
路径与配置管理。

目录约定（固定，便于迁移和备份）：
    <程序目录>/data/settings.json   运行配置（模式、模型、Key）
    <程序目录>/data/kb/             知识库（统一存放转换后的 Markdown）
    <程序目录>/data/uploads/        原始上传文件（Word/PDF/Excel 等）
    <程序目录>/data/.cache/         检索索引缓存

可用环境变量 LOCALKB_DATA 指定其它数据目录（例如放到 D 盘）。
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict

if getattr(sys, "frozen", False):
    # 打包成 exe 后，程序目录是 exe 所在目录，数据也放它旁边（便携式）
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))


def _resolve_data_dir() -> str:
    env = os.environ.get("LOCALKB_DATA")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return os.path.join(APP_DIR, "data")


DATA_DIR = _resolve_data_dir()
KB_DIR = os.path.join(APP_DIR, "kb")     # 知识库就在仓库里，跟着 GitHub 走
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
CACHE_DIR = os.path.join(DATA_DIR, ".cache")
SETTINGS_PATH = os.path.join(DATA_DIR, "settings.json")

KB_EXTS = {".md", ".markdown"}

DEFAULT_GITHUB_URL = "https://github.com/chunyuhan0618-svg/AI-Dev-Chatbot"

DEFAULT_SETTINGS: Dict[str, Any] = {
    "mode": "mock",
    "github": {
        "repo_url": DEFAULT_GITHUB_URL,
        "branch": "main",
        "token": "",
        "auto_sync": True,
    },
    "anthropic": {
        "api_key": "",
        "base_url": "https://api.anthropic.com",
        "model": "claude-sonnet-4-5",
        "max_tokens": 900,
        "temperature": 0.2,
    },
    "openai": {
        "api_key": "",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "max_tokens": 900,
        "temperature": 0.2,
    },
    "retrieval": {"top_k": 4},
}


def ensure_dirs() -> None:
    for path in (DATA_DIR, KB_DIR, UPLOAD_DIR, CACHE_DIR):
        os.makedirs(path, exist_ok=True)


def _deep_merge(base: Dict[str, Any], extra: Dict[str, Any]) -> Dict[str, Any]:
    result = dict(base)
    for key, value in (extra or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def load_settings() -> Dict[str, Any]:
    ensure_dirs()
    settings = json.loads(json.dumps(DEFAULT_SETTINGS))  # 深拷贝
    if os.path.exists(SETTINGS_PATH):
        try:
            with open(SETTINGS_PATH, "r", encoding="utf-8-sig") as f:
                settings = _deep_merge(settings, json.load(f))
        except (OSError, json.JSONDecodeError):
            pass
    # 环境变量兜底（.env 里配置的 Key 也能用）
    if not settings["anthropic"].get("api_key"):
        settings["anthropic"]["api_key"] = os.environ.get("ANTHROPIC_API_KEY", "")
    if not settings["openai"].get("api_key"):
        settings["openai"]["api_key"] = os.environ.get("OPENAI_API_KEY") or os.environ.get("DEEPSEEK_API_KEY", "")
    settings["openai"]["base_url"] = os.environ.get("OPENAI_BASE_URL", settings["openai"].get("base_url", ""))
    return settings


def save_settings(settings: Dict[str, Any]) -> None:
    ensure_dirs()
    tmp = SETTINGS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(settings, f, ensure_ascii=False, indent=2)
    os.replace(tmp, SETTINGS_PATH)


def mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 10:
        return key[:2] + "****"
    return key[:6] + "****" + key[-4:]


def public_settings(settings: Dict[str, Any]) -> Dict[str, Any]:
    """给前端用的配置：Key 打码，只回是否已配置。"""
    out = {
        "mode": settings.get("mode", "mock"),
        "retrieval": settings.get("retrieval", {}),
    }
    gh = dict(settings.get("github", {}))
    tok = gh.pop("token", "")
    gh["has_token"] = bool(tok)
    gh["token_hint"] = mask_key(tok)
    out["github"] = gh
    for name in ("anthropic", "openai"):
        cfg = dict(settings.get(name, {}))
        raw = cfg.pop("api_key", "")
        cfg["has_key"] = bool(raw)
        cfg["key_hint"] = mask_key(raw)
        out[name] = cfg
    return out
