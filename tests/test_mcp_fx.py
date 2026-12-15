"""MCP exposure must use the engine FX adapter for every GL entry."""

import json

import pytest
from closegate_engine.mcp_server.server import build_app
from closegate_engine.store import db
from closegate_policy.fx import FixedRateAdapter
from mcp.server.fastmcp.exceptions import ResourceError


@pytest.fixture
def fx_app(settings, spec, monkeypatch):
    monkeypatch.setenv("CLOSEGATE_ACTOR_ID", "engine:test")
    cx = db.connect(settings.db_path)
    try:
        db.apply_schema(cx)
        cx.executemany(
            """INSERT INTO entries
               (entry_id, side, account_code, account_name, amount, currency, ts)
               VALUES (?, ?, '1030', 'Cash', ?, ?, '2026-01-05T12:00:00+00:00')""",
            [
                ("a", "GL", "10.50", "USD"),
                ("b", "GL", "1000", "JPY"),
                ("c", "SL", "30", "GBP"),
                ("d", "SL", "1000", "JPY"),
            ],
        )
    finally:
        cx.close()
    return build_app(settings=settings, spec=spec)


async def test_mcp_exposure_converts_only_gl_entries(fx_app):
    app, service = fx_app
    service.fx = FixedRateAdapter.from_pair_strings({"JPY:USD": "0.0067"})
    status = await app.read_resource("recon://status")
    assert json.loads(status[0].content)["gl_total_exposure_usd"] == "17.20"
    _, summary = await app.call_tool("generate_close_summary", {})
    assert summary["kpis"]["UNMATCHED"] == {"count": 4, "exposure_usd": "17.20"}
    _, report = await app.call_tool("run_recon_pass", {})
    assert "fx_errors" not in report


async def test_mcp_missing_rate_returns_no_partial_exposure(fx_app):
    app, service = fx_app
    service.fx = FixedRateAdapter()
    with pytest.raises(ResourceError, match="JPY.*USD"):
        await app.read_resource("recon://status")
    result = await app.call_tool("generate_close_summary", {})
    assert result.isError
    error = result.structuredContent
    assert error["error_code"] == "fx_rate_unavailable"
    assert "JPY" in error["error"] and "USD" in error["error"]
    assert "kpis" not in error


async def test_mcp_manual_proposal_missing_rate(fx_app, monkeypatch):
    monkeypatch.setenv("CLOSEGATE_ACTOR_ID", "human:test")
    app, service = fx_app
    service.fx = FixedRateAdapter()
    result = await app.call_tool(
        "propose_match",
        {"gl_entry_id": "b", "sl_entry_ids": ["d"], "match_type": "exact_match"},
    )
    assert result.isError
    assert result.structuredContent["error_code"] == "fx_rate_unavailable"


async def test_mcp_missing_rate_requires_review(fx_app):
    app, service = fx_app
    service.fx = FixedRateAdapter()
    _, report = await app.call_tool("run_recon_pass", {})
    assert "JPY" in report["fx_errors"]["b"]
    assert "human review" in report["summary"]
    assert report["matches_proposed"] == 0
