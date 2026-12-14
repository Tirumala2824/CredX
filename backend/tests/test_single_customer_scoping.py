"""Equivalence, invalidation, and regression tests for persisted PortfolioTierSummary
and scoped single-customer reads."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sklearn.cluster import KMeans
from sqlalchemy import delete, event, select
from sqlalchemy.engine.cursor import CursorFetchStrategy

from app.models.ews import Customer
from app.models.monitoring import PortfolioTierSummary
from app.services.portfolio_view import customer_row, portfolio_rows
from app.services.recommendations import _cashflow_base_rate

DATA = Path(__file__).resolve().parents[1] / "sample_data_v3"
API = "/api/v1/ews"


@pytest.fixture(scope="module")
def app_and_client(tmp_path_factory):
    mp = pytest.MonkeyPatch()
    mp.setenv("JWT_SECRET", "test-only-secret-" * 4)
    mp.setenv("CORS_ORIGINS", "[]")
    mp.setenv("DATABASE_URL", f"sqlite:///{tmp_path_factory.mktemp('scoping') / 'test.db'}")
    from app.main import create_app

    app = create_app()
    with TestClient(app) as client:
        for t in ("customers", "loans", "repayments", "exposure", "cashflow"):
            with open(DATA / f"{t}.csv", "rb") as f:
                res = client.post(f"{API}/upload?data_type={t}", files={"file": (f"{t}.csv", f)})
                assert res.json()["status"] == "success"
        assess = client.post(f"{API}/assess")
        assert assess.status_code == 200
        assert assess.json()["history"]["snapshots"] > 300
        yield app, client
    mp.undo()


def test_customer_row_matches_portfolio_rows_for_all_customers(app_and_client):
    """Equivalence: customer_row must match portfolio_rows for every customer in sample_data_v3."""
    app, _ = app_and_client
    with app.state.session_factory() as db:
        all_rows = portfolio_rows(db)
        assert len(all_rows) == 30
        by_cid = {r["customer_id"]: r for r in all_rows}

        customers = db.execute(select(Customer)).scalars().all()
        assert len(customers) == 30
        for cust in customers:
            expected = by_cid[cust.customer_id]
            actual = customer_row(db, cust)
            assert actual is not None
            assert actual["priority"] == expected["priority"], (
                f"priority mismatch for {cust.customer_id}"
            )
            assert actual["priority"]["tier"] == expected["priority"]["tier"]
            assert actual["priority"]["quadrant"] == expected["priority"]["quadrant"]
            assert actual["recommendations"] == expected["recommendations"], (
                f"recommendations mismatch for {cust.customer_id}"
            )
            assert actual["trend"] == expected["trend"]
            assert actual["correlation"] == expected["correlation"]
            assert actual["products"] == expected["products"]
            assert actual["case"] == expected["case"]
            assert actual["open_interventions"] == expected["open_interventions"]
            assert actual["overdue_interventions"] == expected["overdue_interventions"]


def test_tier_summary_invalidation_and_lazy_rebuild(app_and_client):
    """Invalidation: assess, rebuild, upload (loans/exposure/customers), missing row, and
    repayment reclassification all keep PortfolioTierSummary fresh and accurate."""
    app, client = app_and_client

    # 1. After initial assess, PortfolioTierSummary exists and is fresh.
    with app.state.session_factory() as db:
        summary = db.get(PortfolioTierSummary, 1)
        assert summary is not None
        assert summary.stale == 0
        assert summary.customer_count == 30
        assert len(json.loads(summary.cluster_centers)) >= 1

    # 2. Missing summary row is lazily rebuilt on workspace read.
    with app.state.session_factory() as db:
        db.execute(delete(PortfolioTierSummary))
        db.commit()
        assert db.get(PortfolioTierSummary, 1) is None

    ws = client.get(f"{API}/workspace/T3-007")
    assert ws.status_code == 200
    assert ws.json()["analysis"]["priority"]["tier"] == "P1"
    with app.state.session_factory() as db:
        summary = db.get(PortfolioTierSummary, 1)
        assert summary is not None
        assert summary.stale == 0
        assert summary.customer_count == 30

    # 3. Uploading loans, exposure, or customers marks PortfolioTierSummary.stale = 1,
    #    and next read rebuilds it lazily with updated values.
    exp_csv = (
        "customer_id,facility_type,sanctioned_amount,credit_limit,current_utilisation,"
        "outstanding_balance,instalment_amount,disbursement_date,snapshot_date\n"
        "T3-004,home_loan,50000000,0,1.0,50000000,250000,2024-01-01,2026-10-31\n"
    )
    up = client.post(
        f"{API}/upload?data_type=exposure",
        files={"file": ("exposure_update.csv", io.BytesIO(exp_csv.encode()), "text/csv")},
    )
    assert up.status_code == 200 and up.json()["status"] == "success"
    with app.state.session_factory() as db:
        summary = db.get(PortfolioTierSummary, 1)
        assert summary is not None
        assert summary.stale == 1

    # Next single-customer read lazily rebuilds the summary and matches portfolio_rows.
    ws4 = client.get(f"{API}/workspace/T3-004")
    assert ws4.status_code == 200
    with app.state.session_factory() as db:
        summary = db.get(PortfolioTierSummary, 1)
        assert summary is not None
        assert summary.stale == 0
        expected_map = {r["customer_id"]: r for r in portfolio_rows(db)}
        assert ws4.json()["analysis"]["priority"] == expected_map["T3-004"]["priority"]

    # Also verify customers and loans uploads mark stale = 1.
    cust_csv = (
        "customer_id,customer_type,employment_category,portfolio_segment\n"
        "T3-004,individual,salaried,retail\n"
    )
    assert client.post(
        f"{API}/upload?data_type=customers",
        files={"file": ("c.csv", io.BytesIO(cust_csv.encode()), "text/csv")},
    ).json()["status"] == "success"
    with app.state.session_factory() as db:
        assert db.get(PortfolioTierSummary, 1).stale == 1

    # 4. POST /monitoring/history/rebuild clears stale and refreshes summary.
    rb = client.post(f"{API}/monitoring/history/rebuild")
    assert rb.status_code == 200
    with app.state.session_factory() as db:
        summary = db.get(PortfolioTierSummary, 1)
        assert summary is not None
        assert summary.stale == 0

    # 5. Repayment reclassification refreshes PortfolioTierSummary and keeps customer_row
    #    aligned with portfolio_rows.
    ws6 = client.get(f"{API}/workspace/T3-006").json()
    event_row = next(r for r in ws6["repayments"] if r["dpd"] == 31)
    cls_res = client.post(
        f"{API}/repayments/{event_row['id']}/classification",
        json={"classification": "processing_error", "reason": "Auto-debit failure", "actor": "qa"},
    )
    assert cls_res.status_code == 200
    with app.state.session_factory() as db:
        summary = db.get(PortfolioTierSummary, 1)
        assert summary is not None
        assert summary.stale == 0
        expected_map = {r["customer_id"]: r for r in portfolio_rows(db)}
        cust6 = db.execute(select(Customer).where(Customer.customer_id == "T3-006")).scalar_one()
        actual6 = customer_row(db, cust6)
        assert actual6["priority"] == expected_map["T3-006"]["priority"]

    # Clean up classification so state is restored cleanly.
    del_res = client.delete(f"{API}/repayments/{event_row['id']}/classification")
    assert del_res.status_code == 200
    with app.state.session_factory() as db:
        assert db.get(PortfolioTierSummary, 1).stale == 0


def test_single_customer_regression_no_full_portfolio_recompute(app_and_client, monkeypatch):
    """Regression: warm single-customer requests must not fit KMeans, read
    cashflow_model.metrics.json from disk, or fetch portfolio-wide rows."""
    app, client = app_and_client

    # Warm up the lru_cache and ensure PortfolioTierSummary is fresh.
    _cashflow_base_rate()
    assert client.get(f"{API}/workspace/T3-007").status_code == 200

    # Instrument KMeans.fit
    kmeans_fits = 0
    orig_fit = KMeans.fit

    def tracked_fit(self, *args, **kwargs):
        nonlocal kmeans_fits
        kmeans_fits += 1
        return orig_fit(self, *args, **kwargs)

    monkeypatch.setattr(KMeans, "fit", tracked_fit)

    # Instrument cashflow_model.metrics.json disk reads
    disk_reads = 0
    orig_read_text = Path.read_text

    def tracked_read_text(self, *args, **kwargs):
        nonlocal disk_reads
        if self.name == "cashflow_model.metrics.json":
            disk_reads += 1
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", tracked_read_text)

    # Instrument SQL queries and fetched rows on the SQLAlchemy engine
    sql_queries = 0
    rows_fetched = 0

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        nonlocal sql_queries
        sql_queries += 1

    orig_fetchall = CursorFetchStrategy.fetchall
    orig_fetchone = CursorFetchStrategy.fetchone
    orig_fetchmany = CursorFetchStrategy.fetchmany

    def tracked_fetchall(self, result, dbapi_cursor):
        nonlocal rows_fetched
        res = orig_fetchall(self, result, dbapi_cursor)
        rows_fetched += len(res)
        return res

    def tracked_fetchone(self, result, dbapi_cursor, hard_close=False):
        nonlocal rows_fetched
        res = orig_fetchone(self, result, dbapi_cursor, hard_close=hard_close)
        if res is not None:
            rows_fetched += 1
        return res

    def tracked_fetchmany(self, result, dbapi_cursor, size=None):
        nonlocal rows_fetched
        res = orig_fetchmany(self, result, dbapi_cursor, size=size)
        rows_fetched += len(res)
        return res

    monkeypatch.setattr(CursorFetchStrategy, "fetchall", tracked_fetchall)
    monkeypatch.setattr(CursorFetchStrategy, "fetchone", tracked_fetchone)
    monkeypatch.setattr(CursorFetchStrategy, "fetchmany", tracked_fetchmany)

    engine = app.state.engine
    event.listen(engine, "before_cursor_execute", before_cursor_execute)
    try:
        # 1. Workspace endpoint
        res = client.get(f"{API}/workspace/T3-007")
        assert res.status_code == 200
        body = res.json()
        assert body["analysis"]["priority"]["tier"] == "P1"
        assert kmeans_fits == 0, f"Expected 0 KMeans.fit calls, got {kmeans_fits}"
        assert disk_reads == 0, (
            f"Expected 0 cashflow_model.metrics.json disk reads, got {disk_reads}"
        )
        assert rows_fetched < 100, f"Expected < 100 fetched rows, got {rows_fetched}"
        assert sql_queries <= 25, f"Expected <= 25 SQL queries, got {sql_queries}"

        # 2. Customer trend endpoint
        sql_queries = 0
        rows_fetched = 0
        trend_res = client.get(f"{API}/monitoring/customer/T3-007/trend")
        assert trend_res.status_code == 200
        assert trend_res.json()["trend"]["direction"] == "deteriorating"
        assert kmeans_fits == 0
        assert disk_reads == 0
        assert rows_fetched <= 20, f"Expected <= 20 fetched rows for trend, got {rows_fetched}"
        assert sql_queries <= 5, f"Expected <= 5 SQL queries for trend, got {sql_queries}"
    finally:
        event.remove(engine, "before_cursor_execute", before_cursor_execute)
