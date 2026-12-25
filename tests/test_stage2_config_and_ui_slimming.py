"""Stage 2 regression tests: config slimming, defaults, UI structure, and WCAG contrast."""

from __future__ import annotations

import re
from pathlib import Path

from fastapi.testclient import TestClient

from codelet.config import AutonomyConfig
from codelet.input_prediction import normalize_input_prediction_config
from codelet.plugins.loader import AppliedPlugins, BUILTIN_SETTINGS_SCHEMAS, list_available_plugins
from codelet.web.server import create_app


ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT / "codelet" / "web" / "static"


def _hex_lum(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    vals = [int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]
    lin = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in vals]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast_ratio(fg: str, bg: str) -> float:
    l1, l2 = _hex_lum(fg), _hex_lum(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def test_stage2_defaults_and_plugin_schema_slimming(tmp_path):
    assert AutonomyConfig().stuck_detector_enabled is True
    norm_ip = normalize_input_prediction_config({})
    assert norm_ip["enabled"] is True
    assert norm_ip["inline_ai_enabled"] is False

    cockpit_keys = {f["key"] for f in BUILTIN_SETTINGS_SCHEMAS["cockpit"]}
    assert "balance_ttl_seconds" not in cockpit_keys
    rag_keys = {f["key"] for f in BUILTIN_SETTINGS_SCHEMAS["rag"]}
    assert "chunk_lines" not in rag_keys
    assert "max_files" not in rag_keys

    # Legacy Docker sandbox plugin hidden from UI list when not explicitly enabled
    avail = list_available_plugins(plugin_dirs=[tmp_path])
    names = {p["name"] for p in avail}
    assert "sandbox" not in names

    # Still surfaced when explicitly enabled (backward compatibility)
    avail_with_sbx = list_available_plugins(
        applied=AppliedPlugins(names=["sandbox"]),
        plugin_dirs=[tmp_path],
    )
    names_with_sbx = {p["name"] for p in avail_with_sbx}
    assert "sandbox" in names_with_sbx


def test_stage2_general_api_toggles_proactive_suggestions(tmp_path, monkeypatch):
    fake_settings = tmp_path / "settings.json"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: fake_settings)
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: tmp_path / "workspace_states.json")

    app = create_app(auto_refresh=False)
    client = TestClient(app)
    res = client.post(
        "/api/settings/general",
        json={
            "proactive_suggestions_enabled": True,
            "input_prediction": {"enabled": False, "mode": "aux", "inline_ai_enabled": False},
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["autonomy"]["proactive_suggestions_enabled"] is True
    assert body["general"]["input_prediction"]["enabled"] is False
    assert body["general"]["input_prediction"]["inline_ai_enabled"] is False


def test_stage2_index_html_slimming_and_tab_layout():
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")

    # Sidebar slimmed to conversations + bottom extensions quick entry
    assert 'id="nav-plugins"' not in html
    assert 'id="nav-tools"' not in html
    assert 'id="nav-skills"' not in html
    assert 'id="open-extensions"' in html
    assert 'id="ext-cnt"' in html

    # Topbar and Cockpit deduplicated
    assert 'id="theme-toggle"' not in html
    assert 'id="ckModeSeg"' not in html
    assert 'id="ckEffortSeg"' not in html

    # Dedicated Security & Network settings tab with unified sticky save
    assert 'data-st-tab="security"' in html
    assert 'data-st-pane="security"' in html
    assert 'id="st-sec-save"' in html
    assert 'id="st-sbx-save"' not in html
    assert 'id="st-ws-save"' not in html
    assert 'id="st-wsp-save"' not in html

    # Unified follow-up selector & Models routing card
    assert 'id="st-gen-followup-mode"' in html
    assert 'id="st-route-save"' in html

    # Removed low-level noise inputs from General / Models / Autonomy
    for removed_id in (
        "st-gen-max-tokens",
        "st-gen-ctx-win",
        "st-gen-compact-ratio",
        "st-gen-keep-recent",
        "st-gen-cache-ttl",
        "st-gen-sub-turns",
        "st-jev-protocol",
        "st-jev-threshold",
        "st-sbx-mem",
        "st-ws-timeout",
        "st-auto-sv-conf",
        "st-auto-sug-on",
        "st-auto-stuck-on",
        "st-auto-audit-on",
    ):
        assert f'id="{removed_id}"' not in html, f"{removed_id} should have been removed"

    # Settings modal form control count is slimmed well below original ~110
    modal_match = re.search(r'id="settings-modal"[\s\S]+?id="discover-modal"', html)
    assert modal_match is not None
    settings_html = modal_match.group(0)
    controls = re.findall(r"<(?:input|select|textarea)\b", settings_html)
    assert len(controls) <= 75, f"Too many settings controls left: {len(controls)}"
    gen_match = re.search(r'data-st-pane="general"[\s\S]+?</section>', settings_html)
    assert gen_match is not None
    assert len(re.findall(r"<(?:input|select|textarea)\b", gen_match.group(0))) <= 16


def test_stage2_app_js_and_desktop_contracts():
    app_js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert "let availableSkills = [];" in app_js
    assert '$("open-extensions")?.addEventListener("click"' in app_js
    assert 'openSettingsModal("security")' in app_js
    assert '$("st-sec-save")?.addEventListener("click"' in app_js
    assert '$("st-route-save")?.addEventListener("click"' in app_js
    # Removed redundant chips -> ghost mirroring
    assert "setGhostSuggestion(ghostFallback" not in app_js
    # Guarded theme toggle works via command palette without #theme-toggle DOM node
    assert "function toggleLightDarkTheme()" in app_js

    # Zero unguarded $("missing-id"). dereferences in app.js
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    html_ids = set(re.findall(r'\bid="([^"]+)"', html))
    js_created_ids = set(re.findall(r'\.id\s*=\s*["\']([^"\']+)["\']', app_js))
    known_ids = html_ids | js_created_ids
    unguarded: list[str] = []
    for lineno, line in enumerate(app_js.splitlines(), 1):
        for m in re.finditer(r'\$\("([^"]+)"\)\s*\.', line):
            dom_id = m.group(1)
            if dom_id in known_ids:
                continue
            prefix = line[: m.start()]
            # Allow guarded patterns on the same line like `if ($("id")) $("id").x` or `$("id") ? $("id").x : ...`
            if f'$("{dom_id}")' in prefix:
                continue
            unguarded.append(f"L{lineno}: {dom_id}")
    assert not unguarded, f"Unguarded missing DOM ID dereferences in app.js: {unguarded}"

    main_js = (ROOT / "desktop" / "main.js").read_text(encoding="utf-8")
    assert "minWidth: 640" in main_js
    assert "minHeight: 540" in main_js

    splash_html = (ROOT / "desktop" / "splash.html").read_text(encoding="utf-8")
    assert "#38bdf8" not in splash_html
    assert "var(--accent)" in splash_html


def test_stage2_style_css_wcag_contrast_and_dead_css_cleanup():
    css = (STATIC_DIR / "style.css").read_text(encoding="utf-8")

    # Desktop workspace chip & duplicate context % hidden
    assert ":root.is-desktop #ws-chip { display: none; }" in css
    assert "#composer-telemetry #ct-ctx { display: none; }" in css

    # Semantic variables for badges (no hardcoded hex on .pa-badge)
    assert "background: var(--err-solid); color: var(--err-fg);" in css
    pa_approved = re.search(r"\.pa-badge\.is-approved\s*\{[^}]+\}", css)
    pa_revise = re.search(r"\.pa-badge\.is-revise\s*\{[^}]+\}", css)
    assert pa_approved and "var(--ok)" in pa_approved.group(0) and "#16a34a" not in pa_approved.group(0)
    assert pa_revise and "var(--warn)" in pa_revise.group(0) and "#d97706" not in pa_revise.group(0)

    # Dead selectors & duplicate @keyframes removed
    assert len(re.findall(r"@keyframes\s+spin\b", css)) == 1
    for dead in ("#btw-quick", "#model-refresh", "#effort-label", ".bal-hero", ".thinking-box", ".vault-badge", ".st-presets"):
        assert dead not in css, f"Dead CSS selector still present: {dead}"

    # Verify WCAG AA >= 4.5:1 across all theme blocks in style.css
    # Extract every block defining --bg, --panel-2, --faint, --accent-solid, --accent-fg, --err-solid, --err-fg
    blocks = re.findall(r":root[^{]*\{([^}]+)\}", css)
    checked = 0
    for blk in blocks:
        vars_map = dict(re.findall(r"--([\w-]+)\s*:\s*(#[0-9a-fA-F]{6})\b", blk))
        if not {"bg", "panel-2", "faint", "accent-solid", "accent-fg", "err-solid", "err-fg"}.issubset(vars_map):
            continue
        checked += 1
        assert _contrast_ratio(vars_map["faint"], vars_map["bg"]) >= 4.5
        assert _contrast_ratio(vars_map["faint"], vars_map["panel-2"]) >= 4.5
        assert _contrast_ratio(vars_map["accent-solid"], vars_map["accent-fg"]) >= 4.5
        assert _contrast_ratio(vars_map["err-solid"], vars_map["err-fg"]) >= 4.5
    assert checked >= 8, f"Expected >= 8 theme blocks checked, got {checked}"
