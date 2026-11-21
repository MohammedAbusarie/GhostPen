"""OpenAI-compatible HTTP adapter wrapping :class:`HttpJsonProvider` (SPEC-00 §3)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from aesp.core.models import ConfigIssue, ProviderRecord
from aesp.providers.base import AdapterContext
from aesp.providers.builtin.http_json import HttpJsonProvider


def _normalize_openai_compatible_config(raw_cfg: Mapping[str, Any], max_tokens: int) -> dict[str, Any]:
    cfg = dict(raw_cfg)
    base_url = str(cfg.get("base_url", "http://127.0.0.1:11434/v1")).rstrip("/")
    path = str(cfg.get("chat_completions_path", "/chat/completions"))
    if not path.startswith("/"):
        path = "/" + path
    cfg.setdefault("endpoint", f"{base_url}{path}")
    cfg.setdefault("method", "POST")

    model = str(cfg.get("model", "[LOCAL_MODEL_ID]"))
    api_key_env = cfg.get("api_key_env", "AESP_LOCAL_KEY")

    if "auth" not in cfg:
        cfg["auth"] = {
            "type": "bearer",
            "api_key_env": api_key_env,
            "header_name": "Authorization",
            "prefix": "Bearer ",
        }

    req_cfg = dict(cfg.get("request") or {})
    req_cfg.setdefault(
        "template",
        {
            "model": model,
            "temperature": cfg.get("temperature", 0.4),
            "max_tokens": cfg.get("max_tokens", max_tokens),
            "messages": [
                {"role": "system", "content": "{{instructions}}"},
                {"role": "user", "content": "{{wire_payload}}"},
            ],
        },
    )
    req_cfg.setdefault(
        "json_paths",
        {
            "text": "choices[0].message.content",
            "usage_prompt": "usage.prompt_tokens",
            "usage_completion": "usage.completion_tokens",
            "finish_reason": "choices[0].finish_reason",
        },
    )
    cfg["request"] = req_cfg

    resp_cfg = dict(cfg.get("response") or {})
    resp_cfg.setdefault("error_paths", ["error.code", "error.message"])
    resp_cfg.setdefault("success_status", [200])
    cfg["response"] = resp_cfg
    return cfg


class OpenAICompatibleProvider(HttpJsonProvider):
    """Thin subclass of :class:`HttpJsonProvider` with ``base_url``, ``model``, and ``api_key_env`` defaults.

    Offline-capable via the same :class:`AdapterContext` ``http_client_factory`` / ``MockTransport`` hook.

    Failure modes:
        Inherits all error mappings from :class:`HttpJsonProvider`:
        429 → ``E_RATE_LIMITED``, 401 → ``E_AUTH``, 403 → ``E_FORBIDDEN``,
        5xx/transport → ``E_PROVIDER_UNAVAILABLE``, schema mismatch → ``E_PROVIDER_SCHEMA``,
        other statuses → ``E_PROVIDER_UPSTREAM``.
    """

    def __init__(
        self,
        record: ProviderRecord,
        context: AdapterContext | None = None,
    ) -> None:
        normalized_cfg = _normalize_openai_compatible_config(
            record.config,
            record.capabilities.max_tokens_per_request,
        )
        normalized_record = record.model_copy(update={"config": normalized_cfg})
        super().__init__(normalized_record, context)

    def validate_config(self, cfg: Mapping[str, Any]) -> list[ConfigIssue]:
        """Validate ``openai_compatible`` configuration dictionary.

        Failure modes:
            Never raises; returns a list of :class:`ConfigIssue` items.
        """
        issues: list[ConfigIssue] = []
        if not cfg.get("base_url") and not cfg.get("endpoint"):
            issues.append(
                ConfigIssue(
                    level="error",
                    field="base_url",
                    message="base_url or endpoint must be configured",
                )
            )
        if not cfg.get("model") and not (
            isinstance(cfg.get("request"), Mapping)
            and isinstance(cfg["request"].get("template"), Mapping)
            and cfg["request"]["template"].get("model")
        ):
            issues.append(
                ConfigIssue(
                    level="error",
                    field="model",
                    message="model must be configured",
                )
            )
        return issues
