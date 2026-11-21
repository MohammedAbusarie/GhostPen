"""API contract tests using httpx.ASGITransport against the application factory (SPEC-00 §11)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from aesp.api import create_app
from aesp.core.config import ConfigStore
from aesp.core.context import Context
from aesp.core.db import Database
from aesp.core.ids import new_id
from aesp.pipeline.deps import PipelineDeps

REPO = Path(__file__).resolve().parents[1]
PDF_FIXTURE = REPO / "fixtures" / "paper_a_v5_humanized_opus.pdf"


@pytest.fixture
def test_deps(tmp_path: Path) -> PipelineDeps:
    """Construct an isolated PipelineDeps graph with a temp database and repository config."""
    db = Database.open(tmp_path / "test_api.db")
    config = ConfigStore.load(REPO / "config")
    ctx = Context(db=db, config=config)
    deps = PipelineDeps.from_context(ctx)

    # Seed an active billing account for mock.local
    acc_id = "acc_test_mock"
    now_str = "2026-11-21T09:00:00.000Z"
    db.execute(
        """
        INSERT INTO accounts (id, provider_id, label, credential_id, plan, enabled, limits, created_at, notes)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET enabled = 1
        """,
        (acc_id, "mock.local", "ci-mock-account", None, "free", 1, "{}", now_str, "Test account"),
    )
    return deps


@pytest.fixture
def app(test_deps: PipelineDeps) -> Any:
    """Create FastAPI application wired to test_deps."""
    return create_app(deps=test_deps)


@pytest.fixture
async def client(app: Any) -> httpx.AsyncClient:
    """Async test client using ASGITransport."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


@pytest.mark.asyncio
async def test_envelope_shape_success_and_error(client: httpx.AsyncClient) -> None:
    """Verify success envelope, E_NOT_FOUND, and E_VALIDATION shape."""
    # 1. Success envelope on GET /v1/health
    res = await client.get("/v1/health")
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert "data" in body
    assert body["data"]["ok"] is True
    assert "uptime_s" in body["data"]
    assert "meta" in body
    assert body["meta"]["request_id"].startswith("req_")
    assert "revision" in body["meta"]
    assert res.headers["X-Request-Id"] == body["meta"]["request_id"]
    assert "X-Config-Revision" in res.headers

    # 2. E_NOT_FOUND envelope
    res_nf = await client.get("/v1/documents/doc_01JB8KNONEXISTENT00000000000")
    assert res_nf.status_code == 404
    body_nf = res_nf.json()
    assert body_nf["ok"] is False
    assert body_nf["error"]["code"] == "E_NOT_FOUND"
    assert "document" in body_nf["error"]["message"]
    assert body_nf["error"]["retryable"] is False
    assert body_nf["error"]["request_id"].startswith("req_")

    # 3. E_VALIDATION envelope on invalid payload
    res_val = await client.post("/v1/documents/ingest", json={"invalid_field": 123})
    assert res_val.status_code == 422
    body_val = res_val.json()
    assert body_val["ok"] is False
    assert body_val["error"]["code"] == "E_VALIDATION"
    assert "issues" in body_val["error"]["details"]
    assert len(body_val["error"]["details"]["issues"]) > 0


@pytest.mark.asyncio
async def test_ingest_job_dispatch_approval_export_happy_path(
    client: httpx.AsyncClient, tmp_path: Path
) -> None:
    """Full end-to-end happy path: ingest -> job -> dispatch -> approval -> export."""
    assert PDF_FIXTURE.exists(), f"PDF fixture missing at {PDF_FIXTURE}"

    # Step 1: Ingest document
    res_ing = await client.post(
        "/v1/documents/ingest",
        json={"path": str(PDF_FIXTURE), "profile": "turnitin_ai", "kind": "ai_writing"},
    )
    assert res_ing.status_code == 202
    ing_data = res_ing.json()["data"]
    doc_id = ing_data["doc_id"]
    assert doc_id.startswith("doc_")
    assert ing_data["passages"] > 0
    assert ing_data["words"] > 0

    # Step 2: Verify GET /v1/documents/{doc_id}
    res_doc = await client.get(f"/v1/documents/{doc_id}")
    assert res_doc.status_code == 200
    assert res_doc.json()["data"]["id"] == doc_id

    # Step 3: Create job
    res_job = await client.post(
        "/v1/jobs",
        json={
            "doc_id": doc_id,
            "provider_id": "mock.local",
            "account_id": "acc_test_mock",
            "options": {"target_style": "academic_ieee"},
        },
    )
    assert res_job.status_code == 202
    job_data = res_job.json()["data"]
    job_id = job_data["id"]
    assert job_id.startswith("job_")
    assert job_data["state"] == "dispatching"
    assert job_data["batches_planned"] >= 1

    # Step 4: List batches
    res_bat = await client.get(f"/v1/batches?job_id={job_id}")
    assert res_bat.status_code == 200
    batches = res_bat.json()["data"]["items"]
    assert len(batches) >= 1
    batch_id = batches[0]["id"]

    # Step 5: Dispatch batch
    res_disp = await client.post(
        f"/v1/batches/{batch_id}/dispatch",
        headers={"Idempotency-Key": f"idem-dispatch-{new_id('request')}"},
    )
    assert res_disp.status_code == 200
    disp_data = res_disp.json()["data"]
    assert disp_data["state"] == "completed"
    assert disp_data["integrity"]["order_ok"] is True

    # Step 6: List passages
    res_pas = await client.get(f"/v1/documents/{doc_id}/passages")
    assert res_pas.status_code == 200
    passages = res_pas.json()["data"]["items"]
    assert len(passages) > 0

    # Step 7: Inspect and decide approval for all passages
    for pas in passages:
        pas_id = pas["id"]
        res_apr = await client.get(f"/v1/passages/{pas_id}/approval")
        assert res_apr.status_code == 200
        apr_payload = res_apr.json()["data"]
        rev = apr_payload["revision"]

        # Decide approve
        res_dec = await client.post(
            f"/v1/passages/{pas_id}/approval/decide",
            headers={"If-Match": f'"{rev}"'},
            json={"decision": "approved"},
        )
        assert res_dec.status_code == 200
        assert res_dec.json()["data"]["state"] == "approved"

    # Step 8: Export job
    export_out = tmp_path / "test_out.json"
    res_exp = await client.post(
        f"/v1/jobs/{job_id}/export",
        json={"format": "json", "out_path": str(export_out)},
    )
    assert res_exp.status_code == 200
    exp_data = res_exp.json()["data"]
    assert exp_data["state"] == "completed"
    assert exp_data["passages_exported"] == len(passages)


@pytest.mark.asyncio
async def test_idempotent_replay_and_conflict(client: httpx.AsyncClient) -> None:
    """Test 24-hour idempotent replay and 409 E_IDEMPOTENCY on body mismatch."""
    # First ingest a document to get a valid doc_id
    res_ing = await client.post(
        "/v1/documents/ingest",
        json={"path": str(PDF_FIXTURE), "profile": "turnitin_ai"},
    )
    doc_id = res_ing.json()["data"]["doc_id"]

    idem_key = "idem-key-job-creation-001"
    payload1 = {
        "doc_id": doc_id,
        "provider_id": "mock.local",
        "account_id": "acc_test_mock",
        "options": {"style": "v1"},
    }

    # First request: creates job
    r1 = await client.post("/v1/jobs", headers={"Idempotency-Key": idem_key}, json=payload1)
    assert r1.status_code == 202
    job_id_1 = r1.json()["data"]["id"]

    # Replay with same key and same body: returns exact same job_id and body
    r2 = await client.post("/v1/jobs", headers={"Idempotency-Key": idem_key}, json=payload1)
    assert r2.status_code == 202
    assert r2.headers.get("Idempotent-Replayed") == "true"
    assert r2.json()["data"]["id"] == job_id_1

    # Same key with different body: returns 409 E_IDEMPOTENCY
    payload2 = {
        "doc_id": doc_id,
        "provider_id": "mock.local",
        "account_id": "acc_test_mock",
        "options": {"style": "different_payload"},
    }
    r3 = await client.post("/v1/jobs", headers={"Idempotency-Key": idem_key}, json=payload2)
    assert r3.status_code == 409
    body3 = r3.json()
    assert body3["ok"] is False
    assert body3["error"]["code"] == "E_IDEMPOTENCY"


@pytest.mark.asyncio
async def test_if_match_precondition_check(client: httpx.AsyncClient) -> None:
    """Verify If-Match revision mismatch raises 412 E_PRECONDITION."""
    # Ingest document
    res_ing = await client.post(
        "/v1/documents/ingest",
        json={"path": str(PDF_FIXTURE), "profile": "turnitin_ai"},
    )
    doc_id = res_ing.json()["data"]["doc_id"]

    # Get first passage
    res_pas = await client.get(f"/v1/documents/{doc_id}/passages?limit=1")
    passage_id = res_pas.json()["data"]["items"][0]["id"]

    # Deliberate revision mismatch: expected is 1, header passes 99
    res_mismatch = await client.post(
        f"/v1/passages/{passage_id}/approval/decide",
        headers={"If-Match": '"99"'},
        json={"decision": "approved"},
    )
    assert res_mismatch.status_code == 412
    err_body = res_mismatch.json()
    assert err_body["ok"] is False
    assert err_body["error"]["code"] == "E_PRECONDITION"
    assert err_body["error"]["details"]["actual_revision"] == 99


@pytest.mark.asyncio
async def test_cursor_pagination(client: httpx.AsyncClient) -> None:
    """Verify cursor pagination with limit and order_after."""
    res_ing = await client.post(
        "/v1/documents/ingest",
        json={"path": str(PDF_FIXTURE), "profile": "turnitin_ai"},
    )
    doc_id = res_ing.json()["data"]["doc_id"]

    # Fetch page 1 (limit 2)
    r1 = await client.get(f"/v1/documents/{doc_id}/passages?limit=2")
    assert r1.status_code == 200
    page1 = r1.json()["data"]
    assert len(page1["items"]) == 2
    cursor = page1["next_order_after"]
    assert cursor is not None

    # Fetch page 2 with order_after
    r2 = await client.get(f"/v1/documents/{doc_id}/passages?limit=2&order_after={cursor}")
    assert r2.status_code == 200
    page2 = r2.json()["data"]
    assert len(page2["items"]) == 2
    # Ensure items in page 2 are different from page 1
    p1_ids = {p["id"] for p in page1["items"]}
    p2_ids = {p["id"] for p in page2["items"]}
    assert p1_ids.isdisjoint(p2_ids)


@pytest.mark.asyncio
async def test_sse_events_stream(client: httpx.AsyncClient) -> None:
    """Verify GET /v1/jobs/{job_id}/events emits SSE frames with job.created."""
    res_ing = await client.post(
        "/v1/documents/ingest",
        json={"path": str(PDF_FIXTURE), "profile": "turnitin_ai"},
    )
    doc_id = res_ing.json()["data"]["doc_id"]

    res_job = await client.post(
        "/v1/jobs",
        json={"doc_id": doc_id, "provider_id": "mock.local", "account_id": "acc_test_mock"},
    )
    job_id = res_job.json()["data"]["id"]

    # Connect to SSE endpoint and read initial chunk
    async with client.stream("GET", f"/v1/jobs/{job_id}/events?since=0") as stream:
        assert stream.status_code == 200
        assert "text/event-stream" in stream.headers.get("content-type", "")

        events_text = ""
        async for chunk in stream.aiter_text():
            events_text += chunk
            if "job.created" in events_text:
                break

        assert "event: job.created" in events_text
        assert "data: {" in events_text


@pytest.mark.asyncio
async def test_agent_tools_listing_and_call(client: httpx.AsyncClient) -> None:
    """Verify tool definitions listing and dynamic tool invocation round-trip."""
    # List tools
    res_tools = await client.get("/v1/agent/tools")
    assert res_tools.status_code == 200
    tools = res_tools.json()["data"]["tools"]
    assert len(tools) == 12
    tool_names = {t["name"] for t in tools}
    assert "create_job" in tool_names
    assert "ingest_document" in tool_names
    assert "quota_usage" in tool_names

    # Ingest document via tool call
    res_call = await client.post(
        "/v1/agent/tools/ingest_document/call",
        json={"arguments": {"path": str(PDF_FIXTURE), "profile": "turnitin_ai", "kind": "ai_writing"}},
    )
    assert res_call.status_code == 200
    call_body = res_call.json()
    assert call_body["ok"] is True
    assert call_body["data"]["doc_id"].startswith("doc_")
