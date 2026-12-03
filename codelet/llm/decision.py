"""System-1 fast decision model client (TypeSafe Jev & compatible relays).

Supports two wire protocols so users can call Jev either directly via
TypeSafe's native System One endpoint (`POST /v1/systemone`) or through
OpenAI-compatible aggregator relays (e.g. ZenMux serving `typesafe/jev-1.14`
over `/api/v1/chat/completions`), with automatic protocol detection and
graceful fallback (never raises into the main agent loop).
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
import re
import time
from typing import Any
from urllib.parse import urlparse

import httpx


DEFAULT_DECISION_FEATURES: dict[str, bool] = {
    "intent_router": True,
    "dynamic_effort": True,
    "safe_readonly_bash": True,
    "auto_continue_guard": False,
    "memory_filter": False,
}

DEFAULT_DECISION_CONFIG: dict[str, Any] = {
    "enabled": False,
    "source": "profile",           # "profile" | "custom"
    "profile_name": "",            # provider profile name when source == "profile"
    "base_url": "",                # custom base_url when source == "custom"
    "api_key": "",                 # custom api_key when source == "custom"
    "model": "typesafe/jev-1.14",
    "protocol": "auto",            # "auto" | "systemone" | "openai_chat"
    "timeout_s": 4.0,
    "confidence_threshold": 0.80,
    "features": dict(DEFAULT_DECISION_FEATURES),
}


def normalize_decision_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Return a clean, fully-populated decision_model config dict."""
    src = raw if isinstance(raw, dict) else {}
    out = dict(DEFAULT_DECISION_CONFIG)
    out["enabled"] = bool(src.get("enabled", False))
    source = str(src.get("source") or "profile").strip().lower()
    out["source"] = source if source in ("profile", "custom") else "profile"
    out["profile_name"] = str(src.get("profile_name") or "").strip()
    out["base_url"] = str(src.get("base_url") or "").strip()
    out["api_key"] = str(src.get("api_key") or "").strip()
    model = str(src.get("model") or DEFAULT_DECISION_CONFIG["model"]).strip()
    out["model"] = model or DEFAULT_DECISION_CONFIG["model"]
    proto = str(src.get("protocol") or "auto").strip().lower()
    out["protocol"] = proto if proto in ("auto", "systemone", "openai_chat") else "auto"
    try:
        out["timeout_s"] = max(0.5, min(30.0, float(src.get("timeout_s", 4.0))))
    except (TypeError, ValueError):
        out["timeout_s"] = 4.0
    try:
        out["confidence_threshold"] = max(0.5, min(0.99, float(src.get("confidence_threshold", 0.80))))
    except (TypeError, ValueError):
        out["confidence_threshold"] = 0.80
    raw_feat = src.get("features") if isinstance(src.get("features"), dict) else {}
    feats = dict(DEFAULT_DECISION_FEATURES)
    for k in feats:
        if k in raw_feat:
            feats[k] = bool(raw_feat[k])
    out["features"] = feats
    return out


def resolve_decision_credentials(
    decision_cfg: dict[str, Any],
    settings_data: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Resolve `(base_url, api_key)` for the decision model.

    When `source == "profile"`, looks up `profile_name` (or the active profile
    as fallback) inside `settings_data["profiles"]` and resolves its `base_url`
    and `api_key` / `api_key_env`.
    """
    cfg = normalize_decision_config(decision_cfg)
    if cfg["source"] == "custom":
        base = cfg["base_url"] or "https://api.typesafe.ai/v1"
        key = cfg["api_key"] or os.environ.get("TYPESAFE_API_KEY", "").strip()
        return base, key

    data = settings_data if isinstance(settings_data, dict) else {}
    profiles = data.get("profiles") if isinstance(data.get("profiles"), dict) else {}
    pname = cfg["profile_name"] or str(data.get("profile") or "").strip()
    prof = profiles.get(pname) if isinstance(profiles.get(pname), dict) else None
    if prof is None and profiles:
        # Fallback to first configured profile with a base_url/key.
        for entry in profiles.values():
            if isinstance(entry, dict) and (entry.get("api_key") or entry.get("api_key_env")):
                prof = entry
                break
    if not prof:
        return cfg["base_url"], cfg["api_key"]

    base = str(prof.get("base_url") or "").strip()
    key = str(prof.get("api_key") or "").strip()
    if not key:
        env_name = str(prof.get("api_key_env") or "").strip()
        if env_name:
            key = os.environ.get(env_name, "").strip()
    return base, key


@dataclass
class DecisionResult:
    value: Any
    confidence: float = 0.0
    probs: dict[str, float] = field(default_factory=dict)
    protocol: str = ""
    latency_ms: float = 0.0
    raw: Any = None


def _systemone_url(base_url: str) -> str:
    b = (base_url or "https://api.typesafe.ai/v1").strip().rstrip("/")
    low = b.lower()
    if low.endswith("/systemone") or low.endswith("/decisions"):
        return b
    if low.endswith("/chat/completions"):
        return b[: -len("/chat/completions")] + "/systemone"
    if low.endswith("/v1") or low.endswith("/api/v1"):
        return b + "/systemone"
    return b + "/v1/systemone"


def _openai_chat_url(base_url: str) -> str:
    b = (base_url or "").strip().rstrip("/")
    low = b.lower()
    if low.endswith("/chat/completions"):
        return b
    if low.endswith("/systemone"):
        return b[: -len("/systemone")] + "/chat/completions"
    if low.endswith("/decisions"):
        return b[: -len("/decisions")] + "/chat/completions"
    if low.endswith("/v1") or low.endswith("/api/v1"):
        return b + "/chat/completions"
    return b + "/v1/chat/completions"


class DecisionClient:
    """Fast System-1 decision client with dual-protocol support and safe fallback."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str = "typesafe/jev-1.14",
        protocol: str = "auto",
        timeout_s: float = 4.0,
        confidence_threshold: float = 0.80,
        features: dict[str, bool] | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.base_url = (base_url or "").strip()
        self.api_key = (api_key or "").strip()
        self.model = (model or "typesafe/jev-1.14").strip()
        self.protocol = protocol if protocol in ("auto", "systemone", "openai_chat") else "auto"
        self.timeout_s = max(0.5, float(timeout_s))
        self.confidence_threshold = max(0.5, min(0.99, float(confidence_threshold)))
        self.features = dict(DEFAULT_DECISION_FEATURES)
        if isinstance(features, dict):
            self.features.update({k: bool(v) for k, v in features.items() if k in self.features})
        self._detected_protocol: str | None = None
        self._http = http_client

    @classmethod
    def from_settings(cls, settings_data: dict[str, Any] | None) -> "DecisionClient | None":
        if not isinstance(settings_data, dict):
            return None
        cfg = normalize_decision_config(settings_data.get("decision_model"))
        if not cfg["enabled"]:
            return None
        base_url, api_key = resolve_decision_credentials(cfg, settings_data)
        if not base_url or not api_key:
            return None
        return cls(
            base_url=base_url,
            api_key=api_key,
            model=cfg["model"],
            protocol=cfg["protocol"],
            timeout_s=cfg["timeout_s"],
            confidence_threshold=cfg["confidence_threshold"],
            features=cfg["features"],
        )

    def feature_enabled(self, name: str) -> bool:
        return bool(self.features.get(name, False))

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    def _post_json(self, url: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any], float]:
        t0 = time.perf_counter()
        if self._http is not None:
            resp = self._http.post(url, headers=self._headers(), json=payload, timeout=self.timeout_s)
        else:
            with httpx.Client(timeout=self.timeout_s) as client:
                resp = client.post(url, headers=self._headers(), json=payload)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        try:
            data = resp.json()
        except Exception:
            data = {"_text": resp.text[:400]}
        return resp.status_code, data if isinstance(data, dict) else {}, elapsed_ms

    # ---------- Native TypeSafe System One protocol ----------

    def _eval_systemone(
        self,
        state: str,
        questions: dict[str, dict[str, Any]],
    ) -> tuple[dict[str, DecisionResult], float] | None:
        url = _systemone_url(self.base_url)
        payload = {
            "model": self.model,
            "state": state,
            "questions": questions,
        }
        status, data, elapsed_ms = self._post_json(url, payload)
        if status < 200 or status >= 300:
            return None
        answers = data.get("answers")
        if not isinstance(answers, dict):
            return None
        out: dict[str, DecisionResult] = {}
        for key, qspec in questions.items():
            ans = answers.get(key)
            if not isinstance(ans, dict):
                continue
            qtype = ans.get("type") or qspec.get("type")
            if qtype == "noul":
                prob = float(ans.get("noul", 0.5))
                val = prob >= 0.5
                conf = prob if val else (1.0 - prob)
                out[key] = DecisionResult(
                    value=val,
                    confidence=round(conf, 4),
                    probs={"true": round(prob, 4), "false": round(1.0 - prob, 4)},
                    protocol="systemone",
                    latency_ms=elapsed_ms,
                    raw=ans,
                )
            elif qtype == "choice":
                choice = ans.get("choice")
                raw_probs = ans.get("probabilities") if isinstance(ans.get("probabilities"), dict) else {}
                probs = {str(k): round(float(v), 4) for k, v in raw_probs.items()}
                conf = float(ans.get("confidence", probs.get(str(choice), 0.0)))
                out[key] = DecisionResult(
                    value=choice,
                    confidence=round(conf, 4),
                    probs=probs,
                    protocol="systemone",
                    latency_ms=elapsed_ms,
                    raw=ans,
                )
            elif qtype == "score":
                score = float(ans.get("score", 0.0))
                raw_probs = ans.get("probabilities") if isinstance(ans.get("probabilities"), dict) else {}
                probs = {str(k): round(float(v), 4) for k, v in raw_probs.items()}
                conf = float(ans.get("confidence", 0.0))
                out[key] = DecisionResult(
                    value=score,
                    confidence=round(conf, 4),
                    probs=probs,
                    protocol="systemone",
                    latency_ms=elapsed_ms,
                    raw=ans,
                )
        return (out, elapsed_ms) if out else None

    # ---------- OpenAI Chat Completions relay protocol ----------

    def _eval_openai_chat(
        self,
        state: str,
        questions: dict[str, dict[str, Any]],
    ) -> tuple[dict[str, DecisionResult], float] | None:
        url = _openai_chat_url(self.base_url)
        schema_lines: list[str] = []
        for key, q in questions.items():
            qtype = q.get("type")
            inst = q.get("instructions", "")
            if qtype == "noul":
                schema_lines.append(
                    f'- "{key}": {{"value": true|false, "confidence": 0.0..1.0}}  # {inst}'
                )
            elif qtype == "choice":
                crit = q.get("criteria") or {}
                opts = ", ".join(f'{k} ({v})' for k, v in crit.items())
                schema_lines.append(
                    f'- "{key}": {{"value": one of [{", ".join(crit.keys())}], "confidence": 0.0..1.0}}  # {inst} Options: {opts}'
                )
            elif qtype == "score":
                crit = q.get("criteria") or []
                schema_lines.append(
                    f'- "{key}": {{"value": 0..{max(0, len(crit)-1)}, "confidence": 0.0..1.0}}  # {inst} Scale: {crit}'
                )

        prompt = (
            "Return ONLY a compact JSON object mapping each question key to "
            '{"value": ..., "confidence": 0.0..1.0}. No markdown, no prose.\n\n'
            "Questions:\n" + "\n".join(schema_lines) + "\n\n"
            f"State:\n{state[:6000]}"
        )
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 180,
            "temperature": 0,
        }
        status, data, elapsed_ms = self._post_json(url, payload)
        if status < 200 or status >= 300:
            return None
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            return None
        content = ((choices[0].get("message") or {}).get("content") or "").strip()
        parsed = self._parse_chat_json(content, questions)
        if not parsed:
            return None
        out: dict[str, DecisionResult] = {}
        for key, q in questions.items():
            item = parsed.get(key)
            if item is None:
                continue
            val = item.get("value")
            conf = max(0.0, min(1.0, float(item.get("confidence", 0.85))))
            qtype = q.get("type")
            if qtype == "noul":
                if isinstance(val, str):
                    val = val.strip().lower() in ("true", "yes", "1")
                else:
                    val = bool(val)
            elif qtype == "choice":
                valid = list((q.get("criteria") or {}).keys())
                sval = str(val).strip()
                if valid and sval not in valid:
                    matched = next((v for v in valid if v.lower() == sval.lower()), None)
                    if matched is None:
                        continue
                    sval = matched
                val = sval
            elif qtype == "score":
                try:
                    val = float(val)
                except (TypeError, ValueError):
                    continue
            out[key] = DecisionResult(
                value=val,
                confidence=round(conf, 4),
                probs={},
                protocol="openai_chat",
                latency_ms=elapsed_ms,
                raw=content,
            )
        return (out, elapsed_ms) if out else None

    @staticmethod
    def _parse_chat_json(content: str, questions: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        text = content.strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE).strip()
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                out: dict[str, dict[str, Any]] = {}
                for k, v in obj.items():
                    if isinstance(v, dict) and "value" in v:
                        out[k] = v
                    else:
                        out[k] = {"value": v, "confidence": 0.85}
                return out
        except Exception:
            pass
        # Fallback: extract first JSON object substring
        m = re.search(r"\{[\s\S]*\}", text)
        if m:
            try:
                obj = json.loads(m.group(0))
                if isinstance(obj, dict):
                    return {
                        k: (v if isinstance(v, dict) and "value" in v else {"value": v, "confidence": 0.85})
                        for k, v in obj.items()
                    }
            except Exception:
                pass
        # Single-question plain-text fallback (e.g. model replied just "plan" or "true")
        if len(questions) == 1:
            key, q = next(iter(questions.items()))
            low = text.lower()
            if q.get("type") == "noul":
                if "true" in low or "yes" in low:
                    return {key: {"value": True, "confidence": 0.8}}
                if "false" in low or "no" in low:
                    return {key: {"value": False, "confidence": 0.8}}
            elif q.get("type") == "choice":
                for opt in (q.get("criteria") or {}).keys():
                    if re.search(rf"\b{re.escape(opt)}\b", low, re.IGNORECASE):
                        return {key: {"value": opt, "confidence": 0.8}}
        return {}

    # ---------- Public primitives ----------

    def evaluate(
        self,
        state: str,
        questions: dict[str, dict[str, Any]],
    ) -> dict[str, DecisionResult]:
        if not self.base_url or not self.api_key or not questions:
            return {}
        mode = self._detected_protocol or self.protocol
        order = (
            ["systemone"] if mode == "systemone"
            else ["openai_chat"] if mode == "openai_chat"
            else ["systemone", "openai_chat"]
        )
        # Hint: if URL explicitly targets zenmux/openrouter chat/completions, try openai_chat first
        # only when protocol == "auto" and not yet detected.
        if mode == "auto":
            host = (urlparse(self.base_url).hostname or "").lower()
            if "zenmux" in host or "/chat/completions" in self.base_url.lower():
                order = ["openai_chat", "systemone"]

        for proto in order:
            try:
                res = (
                    self._eval_systemone(state, questions)
                    if proto == "systemone"
                    else self._eval_openai_chat(state, questions)
                )
                if res is not None:
                    answers, _ = res
                    if self.protocol == "auto":
                        self._detected_protocol = proto
                    return answers
            except Exception:
                continue
        return {}

    def judge_bool(self, state: str, instructions: str) -> DecisionResult | None:
        res = self.evaluate(state, {"q": {"type": "noul", "instructions": instructions}})
        return res.get("q")

    def choose(
        self,
        state: str,
        instructions: str,
        criteria: dict[str, str],
    ) -> DecisionResult | None:
        res = self.evaluate(
            state,
            {"q": {"type": "choice", "instructions": instructions, "criteria": criteria}},
        )
        return res.get("q")

    def score(
        self,
        state: str,
        instructions: str,
        criteria: list[str],
    ) -> DecisionResult | None:
        res = self.evaluate(
            state,
            {"q": {"type": "score", "instructions": instructions, "criteria": criteria}},
        )
        return res.get("q")

    def test_connection(self) -> dict[str, Any]:
        """Run a tiny probe decision and report detected protocol + latency."""
        if not self.base_url or not self.api_key:
            return {"ok": False, "error": "请先配置有效的 Base URL 与 API Key（或选择已配置密钥的提供商）。"}
        self._detected_protocol = None
        res = self.choose(
            state="User says: 'Explain why foo() raises KeyError, do not edit any files.'",
            instructions="Classify the user's intent.",
            criteria={
                "question": "Asking for explanation or read-only inspection",
                "edit": "Asking to modify code or files",
            },
        )
        if res is None:
            return {
                "ok": False,
                "error": f"调用失败：请检查中转站地址、模型 ID（{self.model}）和协议模式。",
            }
        return {
            "ok": True,
            "protocol": res.protocol,
            "latency_ms": res.latency_ms,
            "value": res.value,
            "confidence": res.confidence,
        }
