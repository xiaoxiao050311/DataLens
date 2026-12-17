"""Provider-grouped model catalog, with transparent migration from v1 settings."""
from __future__ import annotations

import json
from uuid import uuid4

from .model_settings import ModelSettings, ModelSettingsStore, SettingsError, normalize_url, should_trust_env

MAX_PROVIDERS = 40
MAX_MODELS = 500
# ModelSettings also validates provider connections for discovery; this ID is never saved or selected.
_VALIDATION_MODEL = "catalog-probe"


def model_ids(values):
    if not isinstance(values, list) or len(values) > MAX_MODELS:
        raise SettingsError(f"每个供应商最多保存 {MAX_MODELS} 个模型。")
    normalized = []
    for value in values:
        if not isinstance(value, str):
            raise SettingsError("模型 ID 格式不正确。")
        value = value.strip()
        if not value:
            continue
        if len(value) > 256 or any(ord(c) < 32 for c in value):
            raise SettingsError("模型 ID 过长或含有无效字符。")
        if value not in normalized:
            normalized.append(value)
    return normalized


class ModelCatalogStore(ModelSettingsStore):
    """Only a provider stores credentials; models refer to that provider."""

    def _read(self):
        if not self.path.exists():
            return None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError
            return data
        except (OSError, ValueError, TypeError):
            raise SettingsError("本地模型配置无法读取，请检查配置文件。") from None

    def _legacy(self, raw):
        if raw is None:
            old = ModelSettings.from_environment()
            source, pid, name = "environment", "environment", ".env 配置"
        else:
            try:
                old = ModelSettings(**raw).validated()
            except (ValueError, TypeError):
                raise SettingsError("旧版模型配置无法读取。") from None
            source, pid, name = "local", "legacy", "原有模型配置"
        try:
            old = old.validated()
        except SettingsError:
            return {"version": 2, "providers": [], "active": None}, source
        provider = {"id": pid, "name": name, "protocol": old.provider,
                    "base_url": old.base_url, "api_key": old.api_key, "models": [old.model]}
        return {"version": 2, "providers": [provider],
                "active": {"provider_id": pid, "model": old.model}}, source

    def _load(self):
        raw = self._read()
        if raw is None or raw.get("version") != 2:
            return self._legacy(raw)
        try:
            providers = raw["providers"]
            if not isinstance(providers, list) or len(providers) > MAX_PROVIDERS:
                raise ValueError
            seen = set()
            for p in providers:
                if (not isinstance(p["id"], str) or p["id"] in seen or
                        not isinstance(p["name"], str) or not p["name"].strip() or
                        not isinstance(p["models"], list) or model_ids(p["models"]) != p["models"]):
                    raise ValueError
                seen.add(p["id"])
                first_model = p["models"][0] if p["models"] else _VALIDATION_MODEL
                ModelSettings(p["protocol"], p["base_url"], first_model, p["api_key"]).validated()
            if raw["active"] is not None:
                self._selected(raw, raw["active"]["provider_id"], raw["active"]["model"])
            elif any(p["models"] for p in providers):
                raise ValueError
        except (KeyError, ValueError, TypeError, AttributeError):
            raise SettingsError("本地供应商配置无法读取，请检查配置文件。") from None
        return raw, "local"

    @staticmethod
    def _provider(catalog, pid):
        for provider in catalog["providers"]:
            if provider["id"] == pid:
                return provider
        raise SettingsError("供应商不存在，请刷新模型列表。")

    @classmethod
    def _selected(cls, catalog, pid, model):
        p = cls._provider(catalog, pid)
        if model not in p["models"]:
            raise SettingsError("该模型不存在，请重新选择。")
        return ModelSettings(p["protocol"], p["base_url"], model, p["api_key"]).validated()

    @staticmethod
    def _first_selection(providers):
        return next(({"provider_id": p["id"], "model": p["models"][0]}
                     for p in providers if p["models"]), None)

    @staticmethod
    def _public(catalog, source):
        return {"source": source, "active": catalog["active"], "providers": [
            {"id": p["id"], "name": p["name"], "protocol": p["protocol"],
             "base_url": p["base_url"], "has_api_key": bool(p["api_key"]), "models": p["models"]}
            for p in catalog["providers"]
        ]}

    def public_catalog(self):
        with self.lock:
            catalog, source = self._load()
            return self._public(catalog, source)

    def _write_catalog(self, catalog):
        # Reuse the parent's atomic file write implementation without serializing
        # credentials into any response. The existing ignored file stays in place.
        self._write_json(catalog)

    def current(self):
        with self.lock:
            raw = self._read()
            if raw is None or raw.get("version") != 2:
                return super().current()
            catalog, source = self._load()
            active = catalog["active"]
            if not active:
                raise SettingsError("尚未选择模型，请在聊天框的模型菜单中添加供应商和模型。")
            return self._selected(catalog, active["provider_id"], active["model"]), source

    def for_selection(self, pid, model):
        with self.lock:
            catalog, _ = self._load()
            return self._selected(catalog, pid, model)

    def draft(self, pid, name, protocol, base_url, models, api_key, keep_api_key, require_models=True):
        catalog, _ = self._load()
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80:
            raise SettingsError("请输入有效的供应商名称（最多 80 字）。")
        normalized = normalize_url(base_url)
        ids = model_ids(models)
        if require_models and not ids:
            raise SettingsError("至少添加一个模型 ID。")
        if pid:
            previous = self._provider(catalog, pid)
        else:
            previous = None
        if keep_api_key:
            if api_key or previous is None:
                raise SettingsError("请选择正确的密钥保留方式。")
            if (previous["protocol"], previous["base_url"]) != (protocol, normalized):
                raise SettingsError("更换接口协议或地址后，请重新填写 API Key。")
            api_key = previous["api_key"]
        settings = ModelSettings(protocol, normalized, ids[0] if ids else _VALIDATION_MODEL, api_key or "").validated()
        return catalog, {"id": pid or uuid4().hex, "name": name.strip(), "protocol": protocol,
                         "base_url": settings.base_url, "api_key": settings.api_key, "models": ids}, settings

    def upsert(self, **draft):
        with self.lock:
            catalog, provider, _ = self.draft(**draft, require_models=False)
            providers = catalog["providers"]
            index = next((i for i, p in enumerate(providers) if p["id"] == provider["id"]), None)
            if index is None:
                if len(providers) >= MAX_PROVIDERS:
                    raise SettingsError(f"最多保存 {MAX_PROVIDERS} 个供应商。")
                providers.append(provider)
            else:
                providers[index] = provider
            active = catalog["active"]
            if active is None or (active["provider_id"] == provider["id"] and active["model"] not in provider["models"]):
                catalog["active"] = self._first_selection([provider]) or self._first_selection(providers)
            self._write_catalog(catalog)
            return self._public(catalog, "local")

    def activate(self, pid, model):
        with self.lock:
            catalog, _ = self._load()
            self._selected(catalog, pid, model)
            catalog["active"] = {"provider_id": pid, "model": model}
            self._write_catalog(catalog)
            return self._public(catalog, "local")

    def delete_provider(self, pid):
        with self.lock:
            catalog, _ = self._load()
            self._provider(catalog, pid)
            catalog["providers"] = [p for p in catalog["providers"] if p["id"] != pid]
            if catalog["active"] and catalog["active"]["provider_id"] == pid:
                catalog["active"] = self._first_selection(catalog["providers"])
            self._write_catalog(catalog)
            return self._public(catalog, "local")

    def save(self, settings):
        with self.lock:
            raw = self._read()
            if raw and raw.get("version") == 2:
                raise SettingsError("已启用多供应商配置，请刷新页面后使用新的模型设置。")
            return super().save(settings)

    def reset(self):
        with self.lock:
            try:
                raw = self._read()
            except SettingsError:
                raw = None
            if raw and raw.get("version") == 2:
                raise SettingsError("请在模型管理页面删除指定供应商，避免清除整个模型列表。")
            return super().reset()


def discover_models(settings: ModelSettings):
    """Discover model IDs when a compatible provider supports a models endpoint."""
    import httpx
    if settings.provider == "openai":
        headers = {"Authorization": f"Bearer {settings.api_key}"} if settings.api_key else {}
        with httpx.Client(timeout=15, follow_redirects=False,
                          trust_env=should_trust_env(settings.base_url)) as client:
            response = client.get(f"{settings.base_url}/models", headers=headers)
            response.raise_for_status()
            data = response.json().get("data", [])
            values = [entry["id"] for entry in data if isinstance(entry, dict) and isinstance(entry.get("id"), str)]
    else:
        import anthropic
        with anthropic.Anthropic(api_key=settings.api_key, base_url=settings.base_url, timeout=15, max_retries=0,
                                 http_client=httpx.Client(timeout=15, trust_env=should_trust_env(settings.base_url))) as client:
            values = []
            for item in client.models.list(limit=100):
                values.append(item.id)
                if len(values) >= MAX_MODELS:
                    break
    # Filter malformed IDs without disclosing arbitrary upstream payloads.
    result = []
    for value in values:
        try:
            valid = model_ids([value])
        except SettingsError:
            continue
        if valid and valid[0] not in result:
            result.append(valid[0])
        if len(result) >= MAX_MODELS:
            break
    return result
