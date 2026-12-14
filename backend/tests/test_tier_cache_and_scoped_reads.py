"""Tests for cached portfolio tier boundaries and scoped single-customer reads."""

from __future__ import annotations

import io
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.models.ews import Customer
from app.services.portfolio_view import (
    _TIER_SUMMARY_CACHE,
    _cache_key,
    customer_row,
    invalidate_tier_summary,
    portfolio_rows,
)
from app.services.recommendations import _cashflow_base_rate

DATA = Path(__file__).resolve().parents[1] / "sample_data_v3"
API = "/api/v1/ews"


@pytest.fixture
def env(tmp_path):
    """Fresh SQLite database populated with sample_data_v3 and assessed."""
    mp = pytest.MonkeyPatch()
    mp.setenv("JWT_SECRET", "test-only-secret-" * 4)
    mp.setenv("CORS_ORIGINS", "[]")
    db_path = tmp_path / "tier_cache_test.db"
    mp.setenv("DATABASE_URL", f"sqlite:///{db_path}")
    from app.main import create_app

    app = create_app()
    with TestClient(app) as client:
        for t in ("customers", "loans", "repayments", "exposure", "cashflow"):
            with open(DATA / f"{t}.csv", "rb") as f:
                res = client.post(f"{API}/upload?data_type={t}", files={"file": (f"{t}.csv", f)})
                assert res.json()["status"] == "success"
        assert client.post(f"{API}/assess").json()["history"]["snapshots"] > 300
        yield app, client
    invalidate_tier_summary()
    mp.undo()


def test_customer_row_equivalence_across_all_sample_customers(env):
    """customer_row matches portfolio_rows on every customer in sample_data_v3."""
    app, _ = env
    with app.state.session_factory() as db:
        invalidate_tier_summary(db)
        full_rows = {r["customer_id"]: r for r in portfolio_rows(db)}
        assert len(full_rows) == 30

        # Force cold cache miss via get_tier_summary rather than portfolio_rows warming
        invalidate_tier_summary(db)
        customers = db.execute(select(Customer)).scalars().all()
        assert len(customers) == 30

        for cust in customers:
            scoped = customer_row(db, cust)
            expected = full_rows[cust.customer_id]
            assert scoped is not None
            assert scoped["priority"] == expected["priority"], (
                f"priority mismatch for {cust.customer_id}"
            )
            assert scoped["priority"]["tier"] == expected["priority"]["tier"]
            assert scoped["priority"]["priority_score"] == expected["priority"]["priority_score"]
            assert scoped["priority"]["quadrant"] == expected["priority"]["quadrant"]
            assert scoped["priority"]["components"] == expected["priority"]["components"]
            assert scoped["recommendations"] == expected["recommendations"]
            assert scoped["trend"] == expected["trend"]
            assert scoped["correlation"] == expected["correlation"]
            assert scoped["products"] == expected["products"]
            assert scoped["case"] == expected["case"]
            assert scoped["open_interventions"] == expected["open_interventions"]
            assert scoped["overdue_interventions"] == expected["overdue_interventions"]


def test_cache_invalidation_on_assess_upload_and_reclassification(env):
    """Write endpoints invalidate the tier summary cache and refresh boundaries on next read."""
    app, client = env

    with app.state.session_factory() as db:
        key = _cache_key(db)

    # 1. Warm the cache via workspace
    ws1 = client.get(f"{API}/workspace/T3-007")
    assert ws1.status_code == 200
    assert key in _TIER_SUMMARY_CACHE

    # 2. POST /assess clears the cache
    res_assess = client.post(f"{API}/assess", params={"customer_id": "T3-007"})
    assert res_assess.status_code == 200
    assert key not in _TIER_SUMMARY_CACHE

    # Re-warm
    ws2 = client.get(f"{API}/workspace/T3-007")
    assert ws2.status_code == 200
    assert key in _TIER_SUMMARY_CACHE
    median_before = ws2.json()["analysis"]["priority"]["components"]["median_ead"]

    # 3. POST /upload clears the cache and changes exposure/EAD -> refreshed summary on next read
    # Upload massive exposure for 20 customers to shift portfolio median_ead upward
    header = (
        "customer_id,facility_type,sanctioned_amount,credit_limit,current_utilisation,"
        "outstanding_balance,instalment_amount,disbursement_date,snapshot_date"
    )
    lines = [header]
    for i in range(1, 21):
        lines.append(
            f"T3-{i:03d},term_loan,90000000,0,1.0,90000000,500000,2024-01-01,2026-11-30"
        )
    csv_bytes = "\n".join(lines).encode("utf-8")
    res_up = client.post(
        f"{API}/upload?data_type=exposure",
        files={"file": ("exposure_update.csv", io.BytesIO(csv_bytes), "text/csv")},
    )
    assert res_up.status_code == 200
    assert res_up.json()["status"] == "success"
    assert key not in _TIER_SUMMARY_CACHE

    ws3 = client.get(f"{API}/workspace/T3-007")
    assert ws3.status_code == 200
    assert key in _TIER_SUMMARY_CACHE
    median_after = ws3.json()["analysis"]["priority"]["components"]["median_ead"]
    assert median_after > median_before

    # 4. POST and DELETE repayment classification clear the cache
    ws_t6 = client.get(f"{API}/workspace/T3-006").json()
    event_row = next(r for r in ws_t6["repayments"] if r["dpd"] == 31)
    assert key in _TIER_SUMMARY_CACHE

    res_cls = client.post(
        f"{API}/repayments/{event_row['id']}/classification",
        json={"classification": "processing_error", "reason": "Bank error", "actor": "qa"},
    )
    assert res_cls.status_code == 200
    assert key not in _TIER_SUMMARY_CACHE

    # Re-warm and test DELETE
    assert client.get(f"{API}/workspace/T3-006").status_code == 200
    assert key in _TIER_SUMMARY_CACHE

    res_del = client.delete(f"{API}/repayments/{event_row['id']}/classification")
    assert res_del.status_code == 200
    assert key not in _TIER_SUMMARY_CACHE


def test_warm_workspace_and_trend_zero_kmeans_zero_disk_reads_bounded_rows(env):
    """Warm workspace and trend requests: 0 KMeans.fit, 0 metrics.json reads, <100 rows."""
    _, client = env

    # Warm caches (tier summary + _cashflow_base_rate)
    assert client.get(f"{API}/workspace/T3-007").status_code == 200
    assert _cashflow_base_rate.cache_info().currsize == 1

    # Track disk reads of cashflow_model.metrics.json
    orig_read_text = Path.read_text
    metrics_reads = 0

    def _spy_read_text(self, *args, **kwargs):
        nonlocal metrics_reads
        if self.name == "cashflow_model.metrics.json":
            metrics_reads += 1
        return orig_read_text(self, *args, **kwargs)

    # Track SQL rows fetched via SQLAlchemy CursorResult low-level fetch hooks
    from sklearn.cluster import KMeans
    from sqlalchemy.engine import CursorResult

    orig_fetchall_impl = CursorResult._fetchall_impl
    orig_fetchone_impl = CursorResult._fetchone_impl
    orig_fetchmany_impl = CursorResult._fetchmany_impl
    row_counter = {"rows": 0}

    def _spy_fetchall(self):
        res = orig_fetchall_impl(self)
        row_counter["rows"] += len(res)
        return res

    def _spy_fetchone(self):
        res = orig_fetchone_impl(self)
        if res is not None:
            row_counter["rows"] += 1
        return res

    def _spy_fetchmany(self, size=None):
        res = orig_fetchmany_impl(self, size)
        row_counter["rows"] += len(res)
        return res

    with (
        patch.object(
            KMeans,
            "fit",
            side_effect=AssertionError("KMeans.fit should not run on warm request"),
        ),
        patch.object(Path, "read_text", _spy_read_text),
        patch.object(CursorResult, "_fetchall_impl", _spy_fetchall),
        patch.object(CursorResult, "_fetchone_impl", _spy_fetchone),
        patch.object(CursorResult, "_fetchmany_impl", _spy_fetchmany),
    ):
        ws = client.get(f"{API}/workspace/T3-003")
        assert ws.status_code == 200
        assert ws.json()["analysis"]["priority"]["tier"] in ("P1", "P2", "P3", "P4")
        ws_rows = row_counter["rows"]

        row_counter["rows"] = 0
        tr = client.get(f"{API}/monitoring/customer/T3-003/trend")
        assert tr.status_code == 200
        assert tr.json()["trend"]["direction"] in (
            "deteriorating", "improving", "stable", "insufficient_history", "insufficient_data",
        )
        tr_rows = row_counter["rows"]

    assert metrics_reads == 0
    assert ws_rows < 100, f"Expected <100 rows on warm workspace, got {ws_rows}"
    assert tr_rows < 30, f"Expected <30 rows on customer trend, got {tr_rows}"


def test_all_five_single_customer_endpoints_preserve_contracts(env):
    """Verify workspace, trend, briefing, open_case, and create_intervention all succeed."""
    _, client = env

    ws = client.get(f"{API}/workspace/T3-003")
    assert ws.status_code == 200
    body = ws.json()
    assert body["customer"]["customer_id"] == "T3-003"
    assert body["analysis"]["priority"]["tier"] in ("P1", "P2", "P3", "P4")

    tr = client.get(f"{API}/monitoring/customer/T3-003/trend")
    assert tr.status_code == 200
    assert set(tr.json().keys()) == {"customer_id", "trend", "correlation", "history"}

    br = client.post(f"{API}/workspace/T3-003/briefing")
    assert br.status_code == 200

    cs = client.post(
        f"{API}/cases",
        json={"customer_id": "T3-003", "summary": "Reviewing T3-003", "actor": "qa"},
    )
    assert cs.status_code == 201
    assert cs.json()["priority_tier"] == body["analysis"]["priority"]["tier"]

    iv = client.post(
        f"{API}/interventions",
        json={"customer_id": "T3-003", "scenario": "repeated_repayment_delays", "actor": "qa"},
    )
    assert iv.status_code == 201
    assert iv.json()["customer_id"] == "T3-003"
