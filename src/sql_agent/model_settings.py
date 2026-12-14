"""Local, per-request model settings for the web workbench.

Stored credentials are never included in the public representation. CLI users
continue using their environment configuration; web settings override it only
for DataLens. No environment mutation is needed when switching models.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from urllib.parse import urlsplit, urlunsplit

DEFAULT_OPENAI_URL = "https://api.openai.com/v1"
DEFAULT_ANTHROPIC_URL = "https://api.anthropic.com"
DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-4-6"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def should_trust_env(base_url: str) -> bool:
    """Use system proxy settings for remote APIs, but never proxy loopback gateways."""
    try:
        hostname = urlsplit(base_url).hostname
    except ValueError:
        hostname = None
    return (hostname or "").lower() not in LOCAL_HOSTS


class SettingsError(ValueError):
    """A safe, user-facing configuration error."""


def normalize_url(value: str) -> str:
    value = value.strip()
    try:
        url = urlsplit(value)
        port = url.port  # validate malformed ports
        if (url.scheme not in {"http", "https"} or not url.hostname
                or url.username is not None or url.password is not None
                or url.query or url.fragment or any(c.isspace() or ord(c) < 32 for c in value)
                or "\\" in value):
            raise ValueError()
    except ValueError:
        raise SettingsError("请输入有效的 HTTP 或 HTTPS API Base URL，不要包含密钥、参数或片段。") from None
    path = url.path.rstrip("/")
    if path.endswith("/chat/completions") or path.endswith("/messages"):
        raise SettingsError("请填写 API Base URL，而不是完整的 chat/completions 或 messages 接口地址。")
    hostname = url.hostname.lower()
    netloc = f"[{hostname}]" if ":" in hostname else hostname
    if port is not None and (url.scheme, port) not in {("https", 443), ("http", 80)}:
        netloc += f":{port}"
    return urlunsplit((url.scheme, netloc, path, "", ""))


@dataclass(frozen=True)
class ModelSettings:
    provider: str
    base_url: str
    model: str
    api_key: str = field(default="", repr=False)
    context_window: int | None = None

    @classmethod
    def from_environment(cls):
        provider = os.getenv("LLM_PROVIDER", "anthropic").strip().lower()
        if provider == "openai":
            return cls(provider, os.getenv("OPENAI_BASE_URL", DEFAULT_OPENAI_URL).strip(),
                       os.getenv("OPENAI_MODEL", "").strip(), os.getenv("OPENAI_API_KEY", "").strip())
        return cls("anthropic", os.getenv("ANTHROPIC_BASE_URL", DEFAULT_ANTHROPIC_URL).strip(),
                   os.getenv("ANTHROPIC_MODEL", DEFAULT_ANTHROPIC_MODEL).strip(),
                   os.getenv("ANTHROPIC_API_KEY", "").strip())

    def validated(self):
        if not all(isinstance(value, str) for value in (self.provider, self.base_url, self.model, self.api_key)):
            raise SettingsError("模型配置格式不正确。")
        if self.provider not in {"openai", "anthropic"}:
            raise SettingsError("请选择支持的接口协议。")
        if len(self.base_url) > 2048:
            raise SettingsError("API 地址过长。")
        base_url = normalize_url(self.base_url)
        model, key = self.model.strip(), self.api_key.strip()
        if not model or len(model) > 256 or any(ord(c) < 32 for c in model):
            raise SettingsError("请输入有效的模型名称（服务端的 Model ID）。")
        if len(key) > 8192 or any(ord(c) < 32 or ord(c) > 126 for c in key):
            raise SettingsError("API Key 格式不正确。")
        if not key and (self.provider == "anthropic" or urlsplit(base_url).hostname not in LOCAL_HOSTS):
            raise SettingsError("此接口需要 API Key；仅本机 OpenAI 兼容接口允许空密钥。")
        if self.context_window is not None and (type(self.context_window) is not int or self.context_window < 1024):
            raise SettingsError("模型上下文容量不正确。")
        return ModelSettings(self.provider, base_url, model, key, self.context_window)

    def public(self, source: str):
        try:
            self.validated()
            configured = True
        except SettingsError:
            configured = False
        # Do not expose credentials accidentally embedded in a legacy .env URL.
        try:
            base_url = normalize_url(self.base_url)
        except SettingsError:
            base_url = ""
        return {"provider": self.provider, "base_url": base_url, "model": self.model,
                "has_api_key": bool(self.api_key), "configured": configured, "source": source}


class ModelSettingsStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.lock = RLock()

    def current(self):
        with self.lock:
            if not self.path.exists():
                return ModelSettings.from_environment(), "environment"
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                return ModelSettings(**data).validated(), "local"
            except (OSError, ValueError, TypeError):
                raise SettingsError("本地模型配置无法读取，请恢复 .env 配置后重新设置。") from None

    def resolve(self, provider, base_url, model, api_key=None, keep_api_key=False):
        normalized = normalize_url(base_url)
        if keep_api_key:
            if api_key:
                raise SettingsError("填写新密钥时不能同时选择沿用旧密钥。")
            previous, _ = self.current()
            if provider != previous.provider or normalized != normalize_url(previous.base_url):
                raise SettingsError("更换接口地址或协议后，请重新填写 API Key，不会自动沿用旧密钥。")
            api_key = previous.api_key
        return ModelSettings(provider, normalized, model, api_key or "").validated()

    def save(self, settings: ModelSettings):
        self._write_json(asdict(settings.validated()))

    def _write_json(self, data):
        # Atomic replace. The old config remains valid if writing is interrupted.
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = None
            try:
                with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                        prefix=".model_settings-", suffix=".tmp", delete=False) as temp:
                    temp_path = Path(temp.name)
                    json.dump(data, temp, ensure_ascii=False, indent=2)
                    temp.flush()
                    os.fsync(temp.fileno())
                os.replace(temp_path, self.path)
                temp_path = None
            finally:
                if temp_path is not None:
                    temp_path.unlink(missing_ok=True)

    def reset(self):
        with self.lock:
            self.path.unlink(missing_ok=True)
