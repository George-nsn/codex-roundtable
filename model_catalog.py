from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any


def read_codex_models(settings: dict[str, Any]) -> dict[str, Any]:
    home = Path(settings.get("codex_home") or (Path.home() / ".codex")).expanduser()
    config_path = home / "config.toml"
    config: dict[str, Any] = {}
    if config_path.exists():
        try:
            config = tomllib.loads(config_path.read_text(encoding="utf-8"))
        except Exception:
            config = {}

    catalog_path = config.get("model_catalog_json")
    catalog: dict[str, Any] = {}
    resolved_catalog = ""
    if catalog_path:
        path = Path(str(catalog_path)).expanduser()
        if not path.is_absolute():
            path = home / path
        resolved_catalog = str(path)
        if path.exists():
            try:
                catalog = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                catalog = {}

    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in catalog.get("models", []):
        slug = str(item.get("slug") or item.get("id") or "").strip()
        if not slug or slug in seen:
            continue
        seen.add(slug)
        levels = []
        for level in item.get("supported_reasoning_levels", []) or []:
            effort = str(level.get("effort") or "").strip()
            if effort:
                levels.append({"effort": effort, "description": level.get("description") or ""})
        models.append(
            {
                "id": slug,
                "name": item.get("display_name") or item.get("description") or slug,
                "description": item.get("description") or "",
                "context_window": item.get("context_window") or item.get("max_context_window"),
                "max_context_window": item.get("max_context_window") or item.get("context_window"),
                "default_reasoning_effort": item.get("default_reasoning_level") or "",
                "reasoning_levels": levels,
                "provider": item.get("model_provider") or item.get("provider") or "",
                "visibility": item.get("visibility") or "list",
                "priority": item.get("priority") or 999,
            }
        )
    models.sort(key=lambda item: (item.get("priority", 999), item.get("name", "")))

    default_model = str(config.get("model") or "").strip()
    if not default_model and models:
        default_model = models[0]["id"]
    default_model_item = next((item for item in models if item["id"] == default_model), None)
    default_effort = str(config.get("model_reasoning_effort") or "").strip()
    if not default_effort and default_model_item:
        default_effort = default_model_item.get("default_reasoning_effort") or ""

    providers = [{"id": str(key), "name": str(value.get("name") or key)} for key, value in (config.get("model_providers") or {}).items()]
    default_provider = str(config.get("model_provider") or "").strip()

    return {
        "default_model": default_model,
        "default_provider": default_provider,
        "default_reasoning_effort": default_effort,
        "models": models,
        "providers": providers,
        "catalog_path": resolved_catalog,
    }
