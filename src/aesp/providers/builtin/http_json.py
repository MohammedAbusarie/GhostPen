"""Config-driven HTTP/JSON provider adapter (SPEC-00 §3, §7)."""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Mapping
from typing import Any

import httpx

from aesp.core.errors import AespError, ErrorCode
from aesp.core.ids import new_id
from aesp.core.models import (
    ConfigIssue,
    IntegrityReport,
    ProviderCapabilities,
    ProviderHealth,
    ProviderRecord,
    RefineItemResult,
    RefineRequest,
    RefineResponse,
    SegmentResult,
    SegmentStatus,
    Usage,
    WireFormat,
)
from aesp.providers.base import AdapterContext, BaseProvider, redact_headers

_PATH_TOKEN_RE = re.compile(r"([^[.\]]+)|\[(\d+)\]")
_TEMPLATE_VAR_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")
_MISSING = object()


def resolve_json_path(data: Any, path: str, default: Any = _MISSING) -> Any:
    """Resolve a dotted/bracket JSON path (such as ``choices[0].message.content``).

    Failure modes:
        Raises :class:`AespError` with ``E_PROVIDER_SCHEMA`` when ``default`` is omitted
        and the path does not exist or cannot be traversed.
    """
    if not path:
        return data
    current = data
    for match in _PATH_TOKEN_RE.finditer(path):
        key, idx_str = match.group(1), match.group(2)
        if key is not None:
            if isinstance(current, Mapping) and key in current:
                current = current[key]
            else:
                if default is not _MISSING:
                    return default
                raise AespError(
                    ErrorCode.E_PROVIDER_SCHEMA,
                    f"Missing key {key!r} while resolving path {path!r}",
                    details={"path": path, "missing_key": key},
                )
        elif idx_str is not None:
            idx = int(idx_str)
            if isinstance(current, (list, tuple)) and 0 <= idx < len(current):
                current = current[idx]
            else:
                if default is not _MISSING:
                    return default
                raise AespError(
                    ErrorCode.E_PROVIDER_SCHEMA,
                    f"Index {idx} out of range while resolving path {path!r}",
                    details={"path": path, "missing_index": idx},
                )
    return current


def render_template(template: Any, variables: Mapping[str, Any]) -> Any:
    """Recursively substitute ``{{var}}`` placeholders in a config template structure.

    Failure modes:
        Pure transformation; unresolved variables are replaced with empty string.
    """
    if isinstance(template, str):
        full_match = _TEMPLATE_VAR_RE.fullmatch(template)
        if full_match:
            var_name = full_match.group(1)
            val = variables.get(var_name)
            return "" if val is None else val

        def _repl(m: re.Match[str]) -> str:
            val = variables.get(m.group(1), "")
            return "" if val is None else str(val)

        return _TEMPLATE_VAR_RE.sub(_repl, template)
    if isinstance(template, Mapping):
        return {k: render_template(v, variables) for k, v in template.items()}
    if isinstance(template, list):
        return [render_template(item, variables) for item in template]
    return template


def pack_wire_payload(request: RefineRequest, capabilities: ProviderCapabilities) -> str:
    """Pack request items into the configured wire format payload.

    Failure modes:
        Does not raise; defaults to XML-tagged packing when wire format is xml_tags.
    """
    fmt = request.wire.format or capabilities.wire_format
    if fmt is WireFormat.JSON_ARRAY:
        payload = [
            {
                "id": item.id,
                "text": item.text,
                "context_before": item.context_before,
                "context_after": item.context_after,
                "instructions": item.instructions,
                "target_style": item.target_style,
                "segments": item.segments,
            }
            for item in request.items
        ]
        return json.dumps(payload, ensure_ascii=False)

    delim = capabilities.delimiters
    item_open_tpl = request.wire.item_open or delim.item_open
    item_close_tpl = request.wire.item_close or delim.item_close
    batch_open_tpl = request.wire.batch_tag or delim.batch_open
    batch_close_tpl = delim.batch_close

    lines: list[str] = []
    if batch_open_tpl:
        lines.append(
            batch_open_tpl.replace("{id}", request.batch_id).replace("{n}", str(len(request.items)))
        )
    for item in request.items:
        o_tag = item_open_tpl.replace("{id}", item.id)
        c_tag = item_close_tpl.replace("{id}", item.id)
        lines.append(f"{o_tag}{item.text}{c_tag}")
    if batch_close_tpl:
        lines.append(batch_close_tpl.replace("{id}", request.batch_id))
    return "\n".join(lines)


def unpack_wire_text(
    raw_text: str,
    request: RefineRequest,
    capabilities: ProviderCapabilities,
) -> tuple[list[RefineItemResult], IntegrityReport]:
    """Unpack wire text returned by an HTTP provider into :class:`RefineItemResult` objects.

    Failure modes:
        Does not raise directly; records missing/duplicated/unexpected items in
        :class:`IntegrityReport` or parses single-item plain text fallback.
    """
    expected_ids = [item.id for item in request.items]
    delim = capabilities.delimiters
    item_open_tpl = request.wire.item_open or delim.item_open
    item_close_tpl = request.wire.item_close or delim.item_close

    # JSON array format support
    stripped = raw_text.strip()
    if (request.wire.format is WireFormat.JSON_ARRAY or capabilities.wire_format is WireFormat.JSON_ARRAY) or (
        stripped.startswith("[") and stripped.endswith("]")
    ):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, list) and all(isinstance(el, Mapping) and "id" in el for el in parsed):
                return _results_from_records(parsed, expected_ids, raw_text)
        except json.JSONDecodeError:
            pass

    # Build regex from item_open_tpl / item_close_tpl
    open_parts = item_open_tpl.split("{id}")
    close_parts = item_close_tpl.split("{id}")
    if len(open_parts) == 2:
        open_pattern = re.escape(open_parts[0]) + r"(?P<id>[^\"'>\s\]]+)" + re.escape(open_parts[1])
    else:
        open_pattern = re.escape(item_open_tpl)
    if len(close_parts) == 2:
        close_pattern = re.escape(close_parts[0]) + r"(?P=id)" + re.escape(close_parts[1])
    else:
        close_pattern = re.escape(item_close_tpl)

    item_re = re.compile(f"{open_pattern}(?P<body>.*?){close_pattern}", re.DOTALL)
    matches = list(item_re.finditer(raw_text))

    if matches:
        results: list[RefineItemResult] = []
        seen: list[str] = []
        duplicated: list[str] = []
        unexpected: list[str] = []
        expected_set = set(expected_ids)

        for m in matches:
            item_id = m.group("id") if "id" in m.groupdict() else expected_ids[0]
            body = m.group("body")
            if item_id in seen and item_id not in duplicated:
                duplicated.append(item_id)
            seen.append(item_id)
            if item_id not in expected_set and item_id not in unexpected:
                unexpected.append(item_id)
            results.append(
                RefineItemResult(
                    id=item_id,
                    refined_text=body,
                    raw_span=(m.start("body"), m.end("body")),
                )
            )
        missing = [eid for eid in expected_ids if eid not in seen]
        order_ok = seen == expected_ids
        report = IntegrityReport(
            expected=len(expected_ids),
            recovered=len(results),
            missing=missing,
            duplicated=duplicated,
            unexpected=unexpected,
            order_ok=order_ok,
            checksum_ok=not missing and not duplicated and not unexpected,
            strategy="delimiter_regex",
        )
        return results, report

    # Single-item plain text fallback when response has no tags and request has 1 item
    if len(expected_ids) == 1 and raw_text:
        item = request.items[0]
        segs = [SegmentResult(id=s, status=SegmentStatus.REFINED) for s in item.segments]
        res = RefineItemResult(
            id=item.id,
            refined_text=raw_text,
            segments=segs,
            raw_span=(0, len(raw_text)),
        )
        report = IntegrityReport(
            expected=1,
            recovered=1,
            order_ok=True,
            checksum_ok=True,
            strategy="single_item_plain",
        )
        return [res], report

    report = IntegrityReport(
        expected=len(expected_ids),
        recovered=0,
        missing=list(expected_ids),
        order_ok=False,
        checksum_ok=False,
        strategy="delimiter_regex",
    )
    return [], report


def _results_from_records(
    records: list[Mapping[str, Any]],
    expected_ids: list[str],
    raw_text: str,
) -> tuple[list[RefineItemResult], IntegrityReport]:
    results: list[RefineItemResult] = []
    seen: list[str] = []
    duplicated: list[str] = []
    unexpected: list[str] = []
    expected_set = set(expected_ids)

    for rec in records:
        item_id = str(rec.get("id", ""))
        text_val = rec.get("refined_text", rec.get("text", ""))
        if not isinstance(text_val, str):
            raise AespError(
                ErrorCode.E_PROVIDER_SCHEMA,
                "Item refined_text must be a string",
                details={"item_id": item_id},
            )
        if item_id in seen and item_id not in duplicated:
            duplicated.append(item_id)
        seen.append(item_id)
        if item_id not in expected_set and item_id not in unexpected:
            unexpected.append(item_id)
        seg_list: list[SegmentResult] = []
        raw_segs = rec.get("segments")
        if isinstance(raw_segs, list):
            for s in raw_segs:
                if isinstance(s, Mapping) and "id" in s:
                    raw_status = str(s.get("status", "passed"))
                    try:
                        status = SegmentStatus(raw_status)
                    except ValueError:
                        status = SegmentStatus.PASSED
                    seg_list.append(
                        SegmentResult(
                            id=str(s["id"]),
                            status=status,
                            score=float(s["score"]) if s.get("score") is not None else None,
                            reasons=[str(r) for r in (s.get("reasons") or [])],
                        )
                    )
        results.append(RefineItemResult(id=item_id, refined_text=text_val, segments=seg_list))

    missing = [eid for eid in expected_ids if eid not in seen]
    report = IntegrityReport(
        expected=len(expected_ids),
        recovered=len(results),
        missing=missing,
        duplicated=duplicated,
        unexpected=unexpected,
        order_ok=seen == expected_ids,
        checksum_ok=not missing and not duplicated and not unexpected,
        strategy="json_items",
    )
    return results, report


class HttpJsonProvider(BaseProvider):
    """Config-driven HTTP/JSON adapter for official API provider rows.

    Every endpoint, header, JSON path, model, and limit is read from ``record.config``.
    Never logs raw secrets; headers matching ``key|token|secret|password|authorization``
    are always redacted in diagnostics.

    Failure modes:
        - HTTP 429 → :class:`AespError` (``E_RATE_LIMITED``)
        - HTTP 401 → :class:`AespError` (``E_AUTH``)
        - HTTP 403 → :class:`AespError` (``E_FORBIDDEN``)
        - HTTP 5xx or transport failure → :class:`AespError` (``E_PROVIDER_UNAVAILABLE``)
        - Invalid JSON or missing ``json_paths`` → :class:`AespError` (``E_PROVIDER_SCHEMA``)
        - Other non-success statuses → :class:`AespError` (``E_PROVIDER_UPSTREAM``)
    """

    def __init__(
        self,
        record: ProviderRecord,
        context: AdapterContext | None = None,
    ) -> None:
        super().__init__(record, context)
        self.last_audit_request: dict[str, Any] | None = None

    def validate_config(self, cfg: Mapping[str, Any]) -> list[ConfigIssue]:
        """Validate ``http_json`` configuration structure.

        Failure modes:
            Never raises; returns a list of :class:`ConfigIssue` entries.
        """
        issues: list[ConfigIssue] = []
        endpoint = cfg.get("endpoint")
        if not endpoint or not isinstance(endpoint, str):
            issues.append(
                ConfigIssue(level="error", field="endpoint", message="endpoint URL is required")
            )
        req_cfg = cfg.get("request")
        if not isinstance(req_cfg, Mapping):
            issues.append(
                ConfigIssue(
                    level="error",
                    field="request",
                    message="request mapping with template and json_paths is required",
                )
            )
        else:
            jpaths = req_cfg.get("json_paths")
            if not isinstance(jpaths, Mapping) or (
                "text" not in jpaths and "items" not in jpaths
            ):
                issues.append(
                    ConfigIssue(
                        level="error",
                        field="request.json_paths",
                        message="request.json_paths must define 'text' or 'items'",
                    )
                )
        return issues

    def _resolve_secret(self, auth_cfg: Mapping[str, Any]) -> dict[str, Any]:
        cred_id = auth_cfg.get("credential_id")
        if cred_id:
            resolved = self.context.credential_resolver(str(cred_id))
            if resolved:
                return dict(resolved)
        env_var = auth_cfg.get("api_key_env") or self.config.get("api_key_env")
        if env_var:
            env_map = self.context.env if self.context.env is not None else os.environ
            val = env_map.get(str(env_var))
            if val:
                return {"api_key": val}
        inline_token = auth_cfg.get("token") or auth_cfg.get("api_key")
        if inline_token:
            return {"api_key": str(inline_token)}
        return {}

    def _build_headers_and_params(
        self,
    ) -> tuple[dict[str, str], dict[str, str]]:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        raw_headers = self.config.get("headers")
        if isinstance(raw_headers, Mapping):
            for k, v in raw_headers.items():
                headers[str(k)] = str(v)

        params: dict[str, str] = {}
        auth_cfg = self.config.get("auth")
        if isinstance(auth_cfg, Mapping):
            auth_type = str(auth_cfg.get("type", "none")).lower()
            secret_data = self._resolve_secret(auth_cfg)
            token = (
                secret_data.get("api_key")
                or secret_data.get("token")
                or secret_data.get("secret")
                or secret_data.get("key")
                or (next(iter(secret_data.values())) if secret_data else None)
            )
            if auth_type == "bearer" and token:
                header_name = str(auth_cfg.get("header_name", "Authorization"))
                prefix = str(auth_cfg.get("prefix", "Bearer "))
                headers[header_name] = f"{prefix}{token}"
            elif auth_type == "header" and token:
                header_name = str(auth_cfg.get("header_name", "X-API-Key"))
                prefix = str(auth_cfg.get("prefix", ""))
                headers[header_name] = f"{prefix}{token}"
            elif auth_type == "query" and token:
                param_name = str(auth_cfg.get("param_name", "api_key"))
                params[param_name] = str(token)
        return headers, params

    def _build_request_body(self, request: RefineRequest) -> tuple[dict[str, Any], str]:
        wire_payload = pack_wire_payload(request, self.capabilities())
        req_cfg = self.config.get("request") or {}
        template = req_cfg.get("template")
        model = (
            request.model
            or self.capabilities().default_model
            or (template.get("model") if isinstance(template, Mapping) else None)
            or self.config.get("model")
            or ""
        )
        temperature = (
            request.temperature
            if request.temperature is not None
            else (template.get("temperature", 0.4) if isinstance(template, Mapping) else 0.4)
        )
        max_tokens = (
            request.max_output_tokens
            if request.max_output_tokens is not None
            else (
                template.get("max_tokens", self.capabilities().max_tokens_per_request)
                if isinstance(template, Mapping)
                else self.capabilities().max_tokens_per_request
            )
        )
        variables = {
            "instructions": request.instructions,
            "wire_payload": wire_payload,
            "model": model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "batch_id": request.batch_id,
            "task": request.task,
        }
        if isinstance(template, Mapping):
            body = render_template(template, variables)
            if request.model is not None and "model" in body:
                body["model"] = request.model
            if request.temperature is not None and "temperature" in body:
                body["temperature"] = request.temperature
            if request.max_output_tokens is not None and "max_tokens" in body:
                body["max_tokens"] = request.max_output_tokens
        else:
            body = {
                "model": model,
                "instructions": request.instructions,
                "input": wire_payload,
            }
        return body, wire_payload

    def _extract_error_details(self, response: httpx.Response) -> dict[str, Any]:
        details: dict[str, Any] = {
            "status_code": response.status_code,
            "provider_id": self.id,
        }
        retry_after = response.headers.get("Retry-After") or response.headers.get("retry-after")
        if retry_after is not None:
            details["retry_after"] = retry_after
        resp_cfg = self.config.get("response") or {}
        error_paths = resp_cfg.get("error_paths") if isinstance(resp_cfg, Mapping) else None
        if error_paths:
            try:
                payload = response.json()
                extracted: dict[str, Any] = {}
                for ep in error_paths:
                    val = resolve_json_path(payload, str(ep), default=None)
                    if val is not None:
                        extracted[str(ep)] = val
                if extracted:
                    details["upstream_error"] = extracted
            except Exception:
                pass
        return details

    def _map_http_error(self, response: httpx.Response) -> AespError:
        status = response.status_code
        details = self._extract_error_details(response)
        if status == 429:
            return AespError(
                ErrorCode.E_RATE_LIMITED,
                f"Provider {self.id} rate limited (HTTP 429)",
                retryable=True,
                details=details,
            )
        if status == 401:
            return AespError(
                ErrorCode.E_AUTH,
                f"Provider {self.id} authentication failed (HTTP 401)",
                retryable=False,
                details=details,
            )
        if status == 403:
            return AespError(
                ErrorCode.E_FORBIDDEN,
                f"Provider {self.id} access forbidden (HTTP 403)",
                retryable=False,
                details=details,
            )
        if 500 <= status <= 599:
            return AespError(
                ErrorCode.E_PROVIDER_UNAVAILABLE,
                f"Provider {self.id} unavailable (HTTP {status})",
                retryable=True,
                details=details,
            )
        return AespError(
            ErrorCode.E_PROVIDER_UPSTREAM,
            f"Provider {self.id} returned unexpected HTTP {status}",
            retryable=False,
            details=details,
        )

    async def refine(self, request: RefineRequest) -> RefineResponse:
        """Send a refinement request to the configured HTTP endpoint and parse the JSON response.

        Failure modes:
            Raises :class:`AespError` with ``E_RATE_LIMITED`` (429), ``E_AUTH`` (401),
            ``E_FORBIDDEN`` (403), ``E_PROVIDER_UNAVAILABLE`` (5xx or transport errors),
            ``E_PROVIDER_SCHEMA`` (invalid JSON or missing configured paths), or
            ``E_PROVIDER_UPSTREAM`` (other non-success HTTP status codes).
        """
        endpoint = str(self.config.get("endpoint") or "")
        if not endpoint:
            raise AespError(
                ErrorCode.E_UNSUPPORTED_CAPABILITY,
                f"Provider {self.id} has no endpoint configured",
                details={"provider_id": self.id},
            )
        method = str(self.config.get("method", "POST")).upper()
        timeout_s = float(self.config.get("timeout_s", 60.0) or 60.0)
        headers, params = self._build_headers_and_params()
        body, _ = self._build_request_body(request)

        # Record redacted audit snapshot (never contains raw credentials)
        self.last_audit_request = {
            "method": method,
            "endpoint": endpoint,
            "headers": redact_headers(headers),
            "params": redact_headers(params),
            "body": body,
        }

        resp_cfg = self.config.get("response") or {}
        success_statuses = (
            set(resp_cfg.get("success_status", [200]))
            if isinstance(resp_cfg, Mapping)
            else {200}
        )

        started = time.perf_counter()
        client = self.context.http_client_factory()
        try:
            async with client:
                response = await client.request(
                    method,
                    endpoint,
                    headers=headers,
                    params=params or None,
                    json=body,
                    timeout=timeout_s,
                )
        except httpx.TimeoutException as exc:
            raise AespError(
                ErrorCode.E_PROVIDER_UNAVAILABLE,
                f"Provider {self.id} request timed out",
                retryable=True,
                details={"provider_id": self.id, "reason": "timeout"},
            ) from exc
        except httpx.HTTPError as exc:
            raise AespError(
                ErrorCode.E_PROVIDER_UNAVAILABLE,
                f"Provider {self.id} transport error",
                retryable=True,
                details={"provider_id": self.id, "reason": type(exc).__name__},
            ) from exc

        latency_ms = round((time.perf_counter() - started) * 1000.0, 3)

        if response.status_code not in success_statuses:
            raise self._map_http_error(response)

        try:
            payload = response.json()
        except Exception as exc:
            raise AespError(
                ErrorCode.E_PROVIDER_SCHEMA,
                f"Provider {self.id} returned non-JSON body",
                retryable=False,
                details={"provider_id": self.id},
            ) from exc

        if not isinstance(payload, (Mapping, list)):
            raise AespError(
                ErrorCode.E_PROVIDER_SCHEMA,
                f"Provider {self.id} JSON root must be an object or array",
                retryable=False,
                details={"provider_id": self.id},
            )

        req_cfg = self.config.get("request") or {}
        json_paths = (req_cfg.get("json_paths") if isinstance(req_cfg, Mapping) else None) or {}

        items_path = json_paths.get("items")
        text_path = json_paths.get("text")

        if items_path:
            raw_items = resolve_json_path(payload, str(items_path))
            if not isinstance(raw_items, list):
                raise AespError(
                    ErrorCode.E_PROVIDER_SCHEMA,
                    f"Path {items_path!r} did not resolve to a list",
                    details={"path": items_path},
                )
            raw_wire_text = json.dumps(raw_items, ensure_ascii=False)
            results, integrity = _results_from_records(
                raw_items, [i.id for i in request.items], raw_wire_text
            )
        elif text_path:
            extracted_text = resolve_json_path(payload, str(text_path))
            if not isinstance(extracted_text, str):
                raise AespError(
                    ErrorCode.E_PROVIDER_SCHEMA,
                    f"Path {text_path!r} must resolve to a string, got {type(extracted_text).__name__}",
                    details={"path": text_path},
                )
            raw_wire_text = extracted_text
            results, integrity = unpack_wire_text(extracted_text, request, self.capabilities())
        else:
            raise AespError(
                ErrorCode.E_PROVIDER_SCHEMA,
                f"Provider {self.id} has no json_paths.text or json_paths.items configured",
                details={"provider_id": self.id},
            )

        prompt_tokens_raw = (
            resolve_json_path(payload, str(json_paths["usage_prompt"]), default=0)
            if "usage_prompt" in json_paths
            else 0
        )
        completion_tokens_raw = (
            resolve_json_path(payload, str(json_paths["usage_completion"]), default=0)
            if "usage_completion" in json_paths
            else 0
        )
        try:
            tokens_in = int(prompt_tokens_raw or 0)
            tokens_out = int(completion_tokens_raw or 0)
        except (TypeError, ValueError) as exc:
            raise AespError(
                ErrorCode.E_PROVIDER_SCHEMA,
                "Usage token fields must be numeric",
                details={"provider_id": self.id},
            ) from exc

        words_in = sum(len(item.text.split()) for item in request.items)
        words_out = sum(len(r.refined_text.split()) for r in results)
        if tokens_in == 0 and words_in > 0:
            chars_in = sum(len(item.text) for item in request.items)
            tokens_in = max(words_in, int(round(chars_in / 4.2)))
        if tokens_out == 0 and words_out > 0:
            chars_out = sum(len(r.refined_text) for r in results)
            tokens_out = max(words_out, int(round(chars_out / 4.2)))

        pricing = self.capabilities().pricing
        if pricing.unit == "words":
            units = float(words_in)
        elif pricing.unit == "tokens":
            units = float(tokens_in + tokens_out)
        elif pricing.unit == "characters":
            units = float(sum(len(item.text) for item in request.items))
        else:
            units = 1.0 if request.items else 0.0
        cost = round(max(pricing.min_charge, units * pricing.per_unit) if units > 0 else 0.0, 8)

        usage = Usage(
            words_in=words_in,
            words_out=words_out,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            units_billed=units,
            cost=cost,
            currency=pricing.currency,
            latency_ms=latency_ms,
        )
        return RefineResponse(
            batch_id=request.batch_id,
            provider_id=self.id,
            request_id=new_id("request"),
            items=results,
            usage=usage,
            raw=raw_wire_text,
            integrity=integrity,
        )

    async def health(self) -> ProviderHealth:
        """Probe provider health without leaking secrets.

        Failure modes:
            Does not raise; returns ``ProviderHealth(ok=False)`` if disabled or unconfigured.
        """
        issues = self.validate_config(self.config)
        errors = [i for i in issues if i.level == "error"]
        ok = self.record.enabled and not errors
        detail = "ok" if ok else (errors[0].message if errors else "disabled")
        return ProviderHealth(
            ok=ok,
            latency_ms=0.0,
            checked_at=self.context.clock.now(),
            detail=detail,
        )
