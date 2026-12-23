"""Global pytest fixtures to keep test runs isolated from the user's real ~/.codelet."""
from __future__ import annotations

from pathlib import Path
import pytest


@pytest.fixture(autouse=True)
def _isolate_global_user_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Redirect default SessionStore, settings, usage logs, and workspace_states away from ~/.codelet."""
    monkeypatch.setattr("codelet.persistence.session.SESSION_DIR", tmp_path / "_test_sessions")
    monkeypatch.setattr("codelet.persistence.plans.PLANS_DIR", tmp_path / "_test_plans")
    try:
        import codelet.web.server  # noqa: F401
        monkeypatch.setattr(
            "codelet.web.server._workspace_states_file",
            lambda: tmp_path / "_test_workspace_states.json",
        )
        monkeypatch.setattr(
            "codelet.web.server._user_settings_file",
            lambda: tmp_path / "_test_settings.json",
        )
    except Exception:
        pass
    # Never append test telemetry/errors/cache into the user's real ~/.codelet logs.
    monkeypatch.setattr("codelet.plugins.builtin.cockpit.default_usage_path", lambda: tmp_path / "_test_cockpit_usage.jsonl")
    monkeypatch.setattr("codelet.trajectory.TOOL_ERRORS_LOG", tmp_path / "_test_tool_errors.jsonl")
    monkeypatch.setattr("codelet.session_audit.DEFAULT_USAGE_LOG", tmp_path / "_test_cockpit_usage.jsonl")
    monkeypatch.setattr("codelet.llm.models.default_cache_path", lambda: tmp_path / "_test_models_cache.json")
    # App-scope plugins, user plugins, user settings, and managed sessions keep state in ~/.codelet;
    # tests must never load or start the user's real installed plugins (e.g. codelet-remote).
    monkeypatch.setattr("codelet.plugins.app._registry_path", lambda: tmp_path / "_test_app_plugins.json")
    monkeypatch.setattr("codelet.plugins.loader._user_plugins_dir", lambda: tmp_path / "_test_user_plugins")
    monkeypatch.setattr("codelet.settings._default_user_settings_path", lambda: tmp_path / "_test_settings.json")
    monkeypatch.setattr("codelet.web.managed._registry_path", lambda: tmp_path / "_test_managed_sessions.json")
    # ...nor read or write the user's real secret vault or autonomy state.
    from codelet import secret_store
    monkeypatch.setattr(secret_store, "_default_store", secret_store.SecretStore(tmp_path / "_test_vault"))
    monkeypatch.setattr("codelet.autonomy.supervisor._approval_memory_path", lambda: tmp_path / "_test_approval_memory.json")
    monkeypatch.setattr("codelet.autonomy.checkpoint._checkpoints_path", lambda: tmp_path / "_test_checkpoints.json")
    monkeypatch.setattr("codelet.autonomy.goals._goals_path", lambda: tmp_path / "_test_goals.json")
