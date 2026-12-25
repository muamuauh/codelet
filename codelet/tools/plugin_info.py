"""`plugin_info`: read-only introspection of the plugin runtime.

The desktop build ships no Python source, so without this a model writing a
plugin probes the runtime by creating throwaway "probe" plugins, reading what they
dump, deleting and recreating them. One call here answers the usual questions:
which API version / capabilities this codelet has, how settings are loaded, where
plugins and secrets live, and the live state of a given plugin.
"""
from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any

from .base import Tool, ToolResult

CONFIG_LOADING = (
    "ctx.config = settings_schema defaults, overlaid with the values the user saved in "
    "Settings > Plugins (settings.json plugins.config.<name>). Fields of type \"secret\" are "
    "never in ctx.config: read them with ctx.secret(key) / ctx.secret_env({...}). Saving a "
    "plugin's settings re-runs its setup() with the new config."
)


class PluginInfoTool(Tool):
    read_only = True
    deferred = True

    def __init__(self, host: Any) -> None:
        self._host = host

    @property
    def name(self) -> str:
        return "plugin_info"

    @property
    def description(self) -> str:
        return (
            "Inspect codelet's plugin runtime instead of writing probe plugins. No args: codelet "
            "version, plugin API version and capabilities, settings field types, how ctx.config is "
            "loaded, secret storage, plugin directories and all plugins with their status. With "
            "`name`: that plugin's schema, effective config, secret state (masked), registered "
            "tools/commands/panels, skip reason and source file."
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Plugin name for details (optional)."}},
        }

    def execute(self, params: dict[str, Any]) -> ToolResult:
        from .. import __version__
        from ..plugins.loader import resolve_plugin, secret_fields
        from ..plugins.runtime import CAPABILITIES, PLUGIN_API_VERSION
        from ..secret_store import default_store

        host = self._host
        rows = host.plugins_state() if host is not None else []
        name = str(params.get("name") or "").strip()

        if not name:
            store = default_store()
            out = {
                "codelet_version": __version__,
                "plugin_api_version": PLUGIN_API_VERSION,
                "capabilities": sorted(CAPABILITIES),
                "settings_field_types": ["boolean", "string", "number", "select", "json", "secret"],
                "config_loading": CONFIG_LOADING,
                "secret_storage": {"backend": store.storage, "path": str(store.path)},
                "plugin_dirs": [str(Path.cwd() / ".codelet" / "plugins"),
                                str(Path.home() / ".codelet" / "plugins")],
                "plugins": [{
                    "name": r["name"], "enabled": r["enabled"], "builtin": r["builtin"],
                    **({"skipped_reason": r["skipped_reason"]} if r.get("skipped_reason") else {}),
                } for r in rows],
                "docs": "Load the `plugin-creator` skill for the full API reference.",
            }
            return ToolResult(output=json.dumps(out, ensure_ascii=False, indent=2))

        row = next((r for r in rows if r["name"] == name), None)
        if row is None:
            known = ", ".join(r["name"] for r in rows) or "(none)"
            return ToolResult(output=f"Unknown plugin '{name}'. Known: {known}", is_error=True)

        plugin = resolve_plugin(name)
        schema = row.get("settings_schema") or []
        saved = ((host.config.plugins.get("config") or {}).get(name) or {}) if host is not None else {}
        hidden = set(secret_fields(schema))
        effective = {f["key"]: f["default"] for f in schema
                     if f.get("type") != "secret" and f.get("default") is not None}
        effective.update({k: v for k, v in saved.items() if k not in hidden})
        source = None
        if plugin is not None:
            target = getattr(plugin, "_inner", None) or plugin
            try:
                source = inspect.getsourcefile(type(target))
            except (TypeError, OSError):
                source = None
        out = {
            "name": name,
            "description": row.get("description", ""),
            "enabled": row["enabled"],
            "builtin": row["builtin"],
            "skipped_reason": row.get("skipped_reason") or None,
            "min_api_version": getattr(plugin, "min_api_version", None) if plugin is not None else None,
            "requires": row.get("requires") or [],
            "source_file": source,
            "settings_schema": schema,
            "effective_config": effective,
            "secrets": row.get("secrets") or {},
            "registered": {
                "tools": row.get("tools") or [],
                "commands": row.get("commands") or [],
                "panels": row.get("panels") or [],
                "skills": row.get("skills") or [],
                "turn_policy": row.get("has_turn_policy", False),
                "middleware": row.get("has_middleware", False),
                "ui_overrides": row.get("contributes_ui", False),
                "background_tasks_running": row.get("background_tasks", 0),
            },
            "config_loading": CONFIG_LOADING,
        }
        return ToolResult(output=json.dumps(out, ensure_ascii=False, indent=2, default=str))
