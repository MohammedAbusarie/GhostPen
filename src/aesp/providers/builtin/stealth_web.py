"""Web-session provider adapter (reverse-engineered client contract, config-driven).

This adapter speaks to a humanizer service the way its own browser client does:

* every JSON body is wrapped in the vendor's XOR+base64 envelope (``{"d","s"}``), keys and field
  names come from config, and drift is reported instead of crashing;
* the response carries a **per-sentence score**, which is what the UI paints green/red — here it
  becomes :class:`SegmentStatus` (``score <= pass_below`` → passed, ``>= flag_above`` → flagged);
* identity is a *session* (cookies) leased from the account bank, not an API key, because the
  service authenticates a browser session;
* usage counters returned by the service are handed to the bank so a trial is never over-spent.

Nothing in this module names a vendor: the row's ``config`` carries the host, the endpoints, the
envelope key, the thresholds and the header set.

Failure modes
-------------
* ``E_DELIMITER_INTEGRITY`` — not applicable (one item per call in ``per_item`` mode).
* ``E_PROVIDER_SCHEMA`` — the envelope or the response keys changed (carries ``drift``).
* ``E_AUTH`` / ``E_FORBIDDEN`` — session expired or the account is not entitled.
* ``E_RATE_LIMITED`` — the service reports a daily/device limit or answers 429.
* ``E_PROVIDER_UNAVAILABLE`` — transport failure or 5xx.
* ``E_QUOTA_EXCEEDED`` — the leased account has no words/tries left.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Mapping
from typing import Any

import httpx

from aesp.core.errors import (
    AespError,
    ErrorCode,
    NotFoundError,
    QuotaExceededError,
    UnsupportedCapabilityError,
)
from aesp.core.models import (
    ConfigIssue,
    ProviderCapabilities,
    ProviderHealth,
    RefineItem,
    RefineItemResult,
    RefineRequest,
    RefineResponse,
    SegmentResult,
    SegmentStatus,
    Usage,
)
from aesp.providers.accounts import AccountBank, bank_from_context
from aesp.providers.base import BaseProvider
from aesp.providers.wire_envelope import EnvelopeCodec, EnvelopeError


class StealthWebProvider(BaseProvider):
    """Session-based humanizer adapter (browser contract, not a documented API)."""

    #: kinds this adapter answers to; adding an alias is a one-line config change
    default_headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Content-Type": "application/json",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
    }

    def __init__(self, record: Any, context: Any = None) -> None:
        super().__init__(record, context)
        cfg = self.config
        self.base_url = str(cfg.get("base_url", "")).rstrip("/")
        self.endpoints: dict[str, str] = dict(cfg.get("endpoints") or {})
        self.headers: dict[str, str] = {**self.default_headers, **dict(cfg.get("headers") or {})}
        self.timeout_s = float(cfg.get("timeout_s", 90))
        envelope = cfg.get("envelope") or {}
        self.codec = EnvelopeCodec(
            key_prefix=str(envelope.get("key_prefix", EnvelopeCodec.key_prefix)),
            data_field=str(envelope.get("data_field", "d")),
            nonce_field=str(envelope.get("nonce_field", "s")),
        )
        self.envelope_enabled = bool(envelope.get("enabled", True))
        self.per_item = str(cfg.get("mode", "per_item")) == "per_item"
        response = cfg.get("response") or {}
        self.sentences_path = str(response.get("sentences_path", "sentences"))
        self.sentence_text_field = str(response.get("sentence_text_field", "sentence"))
        self.sentence_score_field = str(response.get("sentence_score_field", "score"))
        self.text_path = response.get("text_path")
        self.usage_paths: dict[str, str] = dict(response.get("usage_paths") or {})
        self.request_fields: dict[str, Any] = dict(cfg.get("request") or {})
        thresholds = cfg.get("thresholds") or {}
        self.pass_below = float(thresholds.get("pass_below", 0.35))
        self.flag_above = float(thresholds.get("flag_above", 0.6))
        self._bank: AccountBank | None = None
        self._bank_error: str | None = None

    # -- account bank ------------------------------------------------------------
    @property
    def bank(self) -> AccountBank:
        if self._bank is None:
            try:
                self._bank = bank_from_context(self.context)
            except UnsupportedCapabilityError as exc:  # pragma: no cover - wiring error
                self._bank_error = str(exc)
                raise
        return self._bank

    # -- config validation -------------------------------------------------------
    def validate_config(self, cfg: Mapping[str, Any]) -> list[ConfigIssue]:
        issues: list[ConfigIssue] = []
        if not str(cfg.get("base_url", "")).startswith(("http://", "https://")):
            issues.append(ConfigIssue(field="base_url", message="must be an absolute http(s) URL"))
        endpoints = cfg.get("endpoints") or {}
        for required in ("humanize", "usage", "scan"):
            if required not in endpoints:
                issues.append(
                    ConfigIssue(
                        field=f"endpoints.{required}",
                        level="warning",
                        message="endpoint missing; that operation will raise E_UNSUPPORTED_CAPABILITY",
                    )
                )
        envelope = cfg.get("envelope") or {}
        if envelope.get("enabled", True) and not envelope.get("key_prefix"):
            issues.append(ConfigIssue(field="envelope.key_prefix", message="required when envelope.enabled"))
        return issues

    # -- helpers -----------------------------------------------------------------
    def _url(self, name: str) -> str:
        path = self.endpoints.get(name)
        if not path:
            raise UnsupportedCapabilityError(
                f"provider {self.id!r} has no {name!r} endpoint configured",
                provider_id=self.id,
                endpoint=name,
            )
        if path.startswith("http"):
            return path
        return f"{self.base_url}{path}"

    def _session_headers(self, cookies: Mapping[str, str] | None) -> dict[str, str]:
        headers = dict(self.headers)
        if cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
        return headers

    def _payload(self, body: Mapping[str, Any]) -> dict[str, Any]:
        if not self.envelope_enabled:
            return dict(body)
        return self.codec.encode(body)

    def _decode(self, raw: Any) -> Any:
        if isinstance(raw, Mapping) and self.codec.data_field in raw:
            try:
                return self.codec.decode(raw)
            except EnvelopeError as exc:
                raise AespError(
                    ErrorCode.E_PROVIDER_SCHEMA,
                    "response envelope could not be decoded (key or nonce contract changed)",
                    details={"drift": self.codec.detect(raw), "detail": str(exc)},
                ) from exc
        return raw

    @staticmethod
    def _dig(obj: Any, dotted: str | None) -> Any:
        if not dotted:
            return None
        node = obj
        for part in dotted.split("."):
            if isinstance(node, Mapping) and part in node:
                node = node[part]
            elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
                node = node[int(part)]
            else:
                return None
        return node

    def _classify(self, score: float | None) -> SegmentStatus:
        if score is None:
            return SegmentStatus.PENDING
        if score <= self.pass_below:
            return SegmentStatus.PASSED
        if score >= self.flag_above:
            return SegmentStatus.FLAGGED
        return SegmentStatus.PENDING

    # -- estimate ----------------------------------------------------------------
    def estimate(self, request: RefineRequest) -> Any:
        est = super().estimate(request)
        # One call per item: the service bills *words per input*, and the free tier caps a single
        # input, so the estimate is the sum of item words.
        est.basis = f"session provider, mode={'per_item' if self.per_item else 'batch'}"
        return est

    # -- refine ------------------------------------------------------------------
    async def refine(self, request: RefineRequest) -> RefineResponse:
        words = sum(len(item.text.split()) for item in request.items)
        account = self.bank.lease(request.provider_id, words)
        credential = self._credential(account.credential_id)
        cookies = credential.get("cookies") or credential.get("session") or {}
        headers = self._session_headers(cookies)

        results: list[RefineItemResult] = []
        total_in = total_out = 0
        latest_tries_remaining: int | None = credential.get("tries_remaining")
        for item in request.items:
            result, usage = await self._refine_item(headers, item)
            results.append(result)
            total_in += usage.words_in
            total_out += usage.words_out
            u_obj = result.metadata.get("humanize_usage") or result.metadata.get("scan_usage")
            if isinstance(u_obj, Mapping):
                hum = u_obj.get("humanize")
                if isinstance(hum, Mapping) and isinstance(hum.get("limit"), int) and isinstance(hum.get("used"), int):
                    latest_tries_remaining = max(0, hum["limit"] - hum["used"])

        self.bank.report_success(
            account.account_id,
            words_used=total_in,
            words_remaining=credential.get("words_remaining"),
            tries_remaining=latest_tries_remaining,
        )
        return RefineResponse(
            batch_id=request.batch_id,
            provider_id=request.provider_id,
            request_id=f"req_{self.context.clock.now().strftime('%Y%m%d%H%M%S')}",
            items=results,
            usage=Usage(words_in=total_in, words_out=total_out),
        )

    async def _refine_item(
        self,
        headers: Mapping[str, str],
        item: RefineItem,
    ) -> tuple[RefineItemResult, Usage]:
        """One item, walked over the egress plan until an endpoint answers or nothing is left.

        A per-IP cap (``429`` + ``IP_LIMIT``) parks the endpoint it was seen on and retries on the
        next one; a per-account cap, an auth failure or a schema drift is fatal for this item.
        """
        router = getattr(self.context, "egress", None)
        if router is None:
            async with self.context.http_client_factory() as client:
                return await self._humanize_item(client, headers, item)

        plan = router.attempts(provider_id=self.id)
        trail: list[dict[str, Any]] = []
        last_exc: AespError | None = None
        for attempt, endpoint in enumerate(plan, start=1):
            started = time.monotonic()
            client = httpx.AsyncClient(**router.client_kwargs(endpoint))
            try:
                async with client:
                    result, usage = await self._humanize_item(client, headers, item)
            except AespError as exc:
                outcome = router.report(endpoint, exc=exc)
                trail.append(router.trace(endpoint, attempt=attempt, outcome=outcome, exc=exc))
                last_exc = exc
                if router.classify(exc) == "fatal":
                    self._note_egress(None, trail)
                    raise
                continue
            router.report(endpoint)
            latency_ms = (time.monotonic() - started) * 1000.0
            if endpoint is not None and endpoint.latency_ms is None:
                endpoint.latency_ms = round(latency_ms, 1)
            trail.append(router.trace(endpoint, attempt=attempt, outcome="ok"))
            self._note_egress(result, trail)
            return result, usage

        if last_exc is None:  # pragma: no cover - plan is never empty
            raise AespError(
                ErrorCode.E_PROVIDER_UNAVAILABLE,
                "no egress route was available for this item",
                details={"provider_id": self.id},
            )
        self._note_egress(None, trail)
        last_exc.details.setdefault("egress_attempts", trail)
        if router.classify(last_exc) == "ip_limit":
            last_exc.details["egress_exhausted"] = True
            last_exc.details["pool"] = router.pool.stats(router.now())
        raise last_exc

    @staticmethod
    def _note_egress(result: RefineItemResult | None, trail: list[dict[str, Any]]) -> None:
        """Persist the egress trail next to the payload (never cookies, never proxy credentials)."""
        if result is not None:
            bucket = result.metadata.setdefault("egress", {})
            bucket["attempts"] = trail
            bucket["attempts_used"] = len(trail)
            last = trail[-1] if trail else {}
            bucket["endpoint_id"] = last.get("endpoint_id")
            bucket["exit_ip"] = last.get("exit_ip")

    async def _humanize_item(
        self,
        client: httpx.AsyncClient,
        headers: Mapping[str, str],
        item: RefineItem,
    ) -> tuple[RefineItemResult, Usage]:
        body: dict[str, Any] = {
            "text": item.text,
            "level": int(self.request_fields.get("level", 8)),
            "model": str(self.request_fields.get("model", "ghost-5.2-mini")),
            "num_alternatives": int(self.request_fields.get("num_alternatives", 3)),
            "is_rehumanize": bool(self.request_fields.get("is_rehumanize", False)),
            "fp": str(self.request_fields.get("fp") or uuid.uuid4().hex),
            "requestId": str(uuid.uuid4()),
        }
        payload = self._payload(body)
        try:
            resp = await client.post(self._url("humanize"), json=payload, headers=dict(headers), timeout=self.timeout_s)
        except httpx.HTTPError as exc:
            raise AespError(
                ErrorCode.E_PROVIDER_UNAVAILABLE,
                f"transport failure talking to {self.id}: {exc}",
                details={"provider_id": self.id},
            ) from exc

        if resp.status_code in (401, 403):
            raise AespError(
                ErrorCode.E_AUTH,
                "session rejected (expired cookies or account not entitled)",
                details={"provider_id": self.id, "status": resp.status_code},
            )
        if resp.status_code == 429:
            raise AespError(
                ErrorCode.E_RATE_LIMITED,
                "provider reported a rate/usage limit",
                details=self._limit_details(resp),
            )
        if resp.status_code >= 500:
            raise AespError(
                ErrorCode.E_PROVIDER_UNAVAILABLE,
                f"provider returned {resp.status_code}",
                details={"provider_id": self.id},
            )
        if resp.status_code >= 400:
            raise AespError(
                ErrorCode.E_PROVIDER_UPSTREAM,
                f"provider rejected the request ({resp.status_code})",
                details={"provider_id": self.id, "body": resp.text[:400]},
            )

        try:
            raw = resp.json()
        except ValueError as exc:
            raise AespError(
                ErrorCode.E_PROVIDER_SCHEMA,
                "response was not JSON",
                details={"provider_id": self.id, "preview": resp.text[:200]},
            ) from exc

        decoded = self._decode(raw)
        if not isinstance(decoded, Mapping):
            raise AespError(
                ErrorCode.E_PROVIDER_SCHEMA,
                "decoded payload is not an object",
                details={"drift": self.codec.detect(raw)},
            )

        sentences = self._dig(decoded, self.sentences_path)
        if sentences is None and not (self.text_path and self._dig(decoded, self.text_path)):
            raise AespError(
                ErrorCode.E_PROVIDER_SCHEMA,
                "neither sentences nor text present in the response",
                details={
                    "provider_id": self.id,
                    "drift": self.codec.detect(raw),
                    "keys": sorted(map(str, decoded))[:10],
                    "expected": {"sentences": self.sentences_path, "text": self.text_path},
                },
            )

        refined_text, segment_results, metadata = self._shape_with_metadata(decoded, sentences, item)
        if not segment_results and self.endpoints.get("scan") and refined_text.strip():
            scan_segs, scan_meta = await self._scan_text(client, headers, refined_text, str(body["fp"]))
            if scan_segs:
                segment_results = scan_segs
            metadata.update(scan_meta)

        usage = Usage(
            words_in=len(item.text.split()),
            words_out=len(refined_text.split()),
        )
        usage_words = self._dig(decoded, self.usage_paths.get("words"))
        if isinstance(usage_words, (int, float)):
            usage.units_billed = float(usage_words)
        return (
            RefineItemResult(id=item.id, refined_text=refined_text, segments=segment_results, metadata=metadata),
            usage,
        )

    @staticmethod
    def _limit_details(resp: httpx.Response) -> dict[str, Any]:
        """Classify a 429: per-IP cap (rotatable) vs per-account/day cap (not rotatable).

        The vendor answers ``{"error": "...", "code": "IP_LIMIT", "used": 20, "limit": 20,
        "usageDate": "..."}`` when the *source address* is out of quota, so the body — not just the
        status code — decides whether a different egress endpoint can help.
        """
        details: dict[str, Any] = {"retry_after": resp.headers.get("retry-after")}
        try:
            body = resp.json()
        except ValueError:
            body = None
        if isinstance(body, Mapping):
            for key in ("code", "message", "error", "used", "limit", "usageDate"):
                if key in body:
                    details[key] = body[key]
            code = str(body.get("code") or "").upper()
            message = str(body.get("message") or body.get("error") or "").lower()
            details["ip_limit"] = code == "IP_LIMIT" or "ip limit" in message or "from this ip" in message
        else:
            details["body"] = resp.text[:200]
            details["ip_limit"] = "ip_limit" in resp.text.lower()
        return details

    async def _scan_text(
        self,
        client: httpx.AsyncClient,
        headers: Mapping[str, str],
        text: str,
        fp: str,
    ) -> tuple[list[SegmentResult], dict[str, Any]]:
        """Best-effort POST /api/scan on refined text to capture green/red AI scores."""
        try:
            payload = self._payload({"text": text, "fp": fp, "requestId": str(uuid.uuid4())})
            resp = await client.post(self._url("scan"), json=payload, headers=dict(headers), timeout=self.timeout_s)
            if resp.status_code != 200:
                return [], {"scan_error": f"status={resp.status_code}", "scan_error_body": resp.text[:300]}
            raw = resp.json()
            decoded = self._decode(raw)
            if not isinstance(decoded, Mapping):
                return [], {"scan_error": "decoded scan payload is not an object"}
            sentences = self._dig(decoded, self.sentences_path)
            seg_results: list[SegmentResult] = []
            sentence_scores: list[dict[str, Any]] = []
            if isinstance(sentences, list):
                score_field = str((self.config.get("response") or {}).get("sentence_score_field", "score"))
                for row in sentences:
                    if not isinstance(row, Mapping):
                        continue
                    s_text = str(row.get(self.sentence_text_field) or row.get("text") or "").strip()
                    raw_score = row.get(score_field)
                    score_val = float(raw_score) if isinstance(raw_score, (int, float)) else None
                    status = self._classify(score_val)
                    color = "green" if status == SegmentStatus.PASSED else ("red" if status == SegmentStatus.FLAGGED else "yellow")
                    seg_id = str(row.get("id", len(seg_results)))
                    seg_results.append(
                        SegmentResult(
                            id=seg_id,
                            status=status,
                            score=score_val,
                            reasons=[f"provider_score={score_val}", f"color={color}"],
                        )
                    )
                    sentence_scores.append({"id": seg_id, "sentence": s_text, "score": score_val, "status": status.value, "color": color})
            return seg_results, {
                "normal_score": decoded.get("normal_score"),
                "sentence_scores": sentence_scores,
                "scan_usage": decoded.get("usage"),
                "scan_raw": dict(decoded),
            }
        except Exception as exc:
            return [], {"scan_error": str(exc)[:300]}

    def _shape_with_metadata(
        self,
        decoded: Mapping[str, Any],
        sentences: Any,
        item: RefineItem,
    ) -> tuple[str, list[SegmentResult], dict[str, Any]]:
        """Like _shape(), plus full raw payload, all sentence alternatives, ranks, and usage."""
        refined, segs = self._shape(decoded, sentences, item)
        metadata: dict[str, Any] = {
            "humanize_raw": dict(decoded),
            "humanize_usage": decoded.get("usage"),
            "request_id": decoded.get("requestId"),
            "request_status": decoded.get("requestStatus"),
            "parent_request_id": decoded.get("parentRequestId"),
        }
        if isinstance(sentences, list) and sentences:
            alternatives_field = str((self.config.get("response") or {}).get("alternatives_field", "alternatives"))
            original_field = str((self.config.get("response") or {}).get("original_field", "original"))
            alt_text_field = str((self.config.get("response") or {}).get("alternative_text_field", "sentence"))
            alt_rows: list[dict[str, Any]] = []
            for idx, row in enumerate(sentences):
                if not isinstance(row, Mapping) or alternatives_field not in row:
                    continue
                alts = row.get(alternatives_field) or []
                chosen = None
                if isinstance(alts, list) and alts and isinstance(alts[0], Mapping):
                    chosen = alts[0].get(alt_text_field) or alts[0].get("text")
                alt_rows.append(
                    {
                        "index": idx,
                        "id": row.get("id", idx),
                        "original": row.get(original_field) or row.get("sentence"),
                        "chosen": chosen,
                        "alternatives": alts,
                    }
                )
            if alt_rows:
                metadata["alternatives"] = alt_rows
        return refined, segs, metadata

    def _shape(
        self,
        decoded: Mapping[str, Any],
        sentences: Any,
        item: RefineItem,
    ) -> tuple[str, list[SegmentResult]]:
        """Turn the provider's sentence list into refined text + per-segment verdicts.

        Two response families exist behind the same endpoint name:

        * **humanize** — ``sentences[].alternatives[{sentence, rank}]`` (+ ``original``). There is no
          per-sentence quality score; the client composes the output by choosing one alternative.
        * **scan** — ``sentences[].sentence`` + ``sentences[].score``, where the score is the
          AI-likelihood that drives the green/red UI.

        The adapter detects which family it received instead of trusting the request, because a
        provider may answer a scan with humanize-shaped data after an upstream change.
        """
        if isinstance(sentences, list) and sentences:
            first = next((row for row in sentences if isinstance(row, Mapping)), None)
            alternatives_field = str((self.config.get("response") or {}).get("alternatives_field", "alternatives"))
            alt_text_field = str((self.config.get("response") or {}).get("alternative_text_field", "sentence"))
            original_field = str((self.config.get("response") or {}).get("original_field", "original"))
            score_field = str((self.config.get("response") or {}).get("sentence_score_field", "score"))

            if first is not None and alternatives_field in first:
                parts: list[str] = []
                for row in sentences:
                    if not isinstance(row, Mapping):
                        continue
                    alts = row.get(alternatives_field) or []
                    chosen = None
                    if isinstance(alts, list) and alts:
                        pick = alts[0] if isinstance(alts[0], Mapping) else None
                        if pick is not None:
                            chosen = pick.get(alt_text_field) or pick.get("text")
                    if not chosen:
                        chosen = row.get(original_field) or row.get("sentence")
                    if isinstance(chosen, str) and chosen.strip():
                        parts.append(chosen.strip())
                refined = " ".join(parts) if parts else item.text
                return refined, []

            results: list[SegmentResult] = []
            parts = []
            for row in sentences:
                if not isinstance(row, Mapping):
                    continue
                text = str(row.get(self.sentence_text_field) or row.get("text") or "").strip()
                if not text:
                    continue
                parts.append(text)
                raw_score = row.get(score_field)
                score_value = float(raw_score) if isinstance(raw_score, (int, float)) else None
                results.append(
                    SegmentResult(
                        id=str(row.get("id", len(results))),
                        status=self._classify(score_value),
                        score=score_value,
                        reasons=[f"provider_score={score_value}"],
                    )
                )
            refined = " ".join(parts) if parts else item.text
            return refined, results

        text = self._dig(decoded, self.text_path) if self.text_path else None
        if isinstance(text, str) and text.strip():
            return text.strip(), []
        return item.text, []

    # -- usage / health ----------------------------------------------------------
    async def fetch_usage(self, credential: Mapping[str, Any]) -> dict[str, Any]:
        """GET the account's remaining allowances (endpoint is config-driven)."""
        cookies = credential.get("cookies") or credential.get("session") or {}
        headers = self._session_headers(cookies)
        async with self.context.http_client_factory() as client:
            try:
                resp = await client.get(self._url("usage"), headers=headers, timeout=self.timeout_s)
            except httpx.HTTPError as exc:
                raise AespError(
                    ErrorCode.E_PROVIDER_UNAVAILABLE, f"usage probe failed: {exc}"
                ) from exc
            if resp.status_code != 200:
                raise AespError(
                    ErrorCode.E_PROVIDER_UPSTREAM,
                    f"usage probe returned {resp.status_code}",
                    details={"provider_id": self.id},
                )
            raw = resp.json()
        decoded = self._decode(raw)
        return dict(decoded) if isinstance(decoded, Mapping) else {"raw": decoded}

    async def health(self) -> ProviderHealth:
        started = self.context.clock.now()
        try:
            async with self.context.http_client_factory() as client:
                resp = await client.get(self.base_url or "about:blank", timeout=15)
            ok = resp.status_code < 500
            detail = f"http {resp.status_code}"
        except Exception as exc:  # noqa: BLE001 - health must never raise
            ok, detail = False, type(exc).__name__
        latency = (self.context.clock.now() - started).total_seconds() * 1000
        return ProviderHealth(ok=ok, latency_ms=round(latency, 1), detail=detail)

    # -- credential --------------------------------------------------------------
    def _credential(self, credential_id: str | None) -> dict[str, Any]:
        if not credential_id:
            raise QuotaExceededError(
                "account_bank",
                "leased account has no credential attached",
                provider_id=self.id,
            )
        try:
            secret = self.context.credential_resolver(credential_id)
        except NotFoundError as exc:
            raise AespError(
                ErrorCode.E_AUTH,
                "credential for the leased account is missing from the vault",
                details={"credential_id": credential_id},
            ) from exc
        return dict(secret or {})

    def capabilities(self) -> ProviderCapabilities:
        caps = super().capabilities()
        if self.per_item:
            caps = caps.model_copy(update={"max_items_per_request": 1})
        return caps
