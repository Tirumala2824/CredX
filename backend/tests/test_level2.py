"""Level 2 smoke tests on sample_data_v3: trends, correlation, prioritisation,
event reclassification, intervention approval and the portfolio dashboard."""

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

DATA = Path(__file__).resolve().parents[1] / "sample_data_v3"
API = "/api/v1/ews"


def _register_and_login(
    client: TestClient, email: str, full_name: str = "EWS Analyst"
) -> tuple[dict, dict[str, str]]:
    acct = {
        "email": email,
        "full_name": full_name,
        "password": "Long unique passphrase 42!",
    }
    reg = client.post("/api/v1/auth/register", json=acct)
    assert reg.status_code == 201
    tok = client.post("/api/v1/auth/login", json={"email": acct["email"], "password": acct["password"]})
    assert tok.status_code == 200
    return reg.json(), {"Authorization": f"Bearer {tok.json()['access_token']}"}


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    mp = pytest.MonkeyPatch()
    mp.setenv("JWT_SECRET", "test-only-secret-" * 4)
    mp.setenv("CORS_ORIGINS", "[]")
    mp.setenv("DATABASE_URL", f"sqlite:///{tmp_path_factory.mktemp('l2') / 'test.db'}")
    from app.main import create_app

    with TestClient(create_app()) as c:
        _, auth_headers = _register_and_login(c, "l2-setup@example.com", "L2 Setup Analyst")
        for t in ("customers", "loans", "repayments", "exposure", "cashflow"):
            with open(DATA / f"{t}.csv", "rb") as f:
                res = c.post(
                    f"{API}/upload?data_type={t}",
                    files={"file": (f"{t}.csv", f)},
                    headers=auth_headers,
                )
                assert res.status_code == 200
                assert res.json()["status"] == "success"
        assess = c.post(f"{API}/assess", headers=auth_headers)
        assert assess.status_code == 200
        assert assess.json()["history"]["snapshots"] > 300
        yield c
    mp.undo()


def _row(client, cid):
    items = client.get(f"{API}/monitoring/priority").json()["items"]
    return next(i for i in items if i["customer_id"] == cid)


def test_trend_correlation_and_priority(client):
    t7 = _row(client, "T3-007")
    assert t7["trend"] == "deteriorating" and t7["delinquency"]["bucket"] in ("SMA-1", "SMA-2", "NPA")
    assert t7["tier"] == "P1" and t7["probability_of_deterioration"] > 0
    # Same warning pattern, larger exposure -> higher expected loss -> higher priority.
    assert _row(client, "T3-003")["expected_loss"] > _row(client, "T3-004")["expected_loss"]
    corr = client.get(f"{API}/monitoring/customer/T3-003/trend").json()["correlation"]
    assert corr["families"] and corr["interactions"]  # SHAP family effects + learned combined effects


def test_processing_error_reclassification_recalculates(client):
    ws = client.get(f"{API}/workspace/T3-006").json()
    event = next(r for r in ws["repayments"] if r["dpd"] == 31)
    res = client.post(f"{API}/repayments/{event['id']}/classification",
                      json={"classification": "processing_error", "reason": "Auto-debit mandate failure", "actor": "qa"})
    assert res.status_code == 200
    body = res.json()
    assert body["excluded_from_scoring"] and body["score_after"] < body["score_before"]


def test_customer_impacting_intervention_needs_second_approver(client):
    users = []
    for i in (1, 2):
        acct = {"email": f"analyst{i}@example.com", "full_name": f"Analyst {i}", "password": "Long unique passphrase 42!"}
        client.post("/api/v1/auth/register", json=acct)
        tok = client.post("/api/v1/auth/login", json={"email": acct["email"], "password": acct["password"]}).json()
        users.append({"Authorization": f"Bearer {tok['access_token']}"})

    iv = client.post(f"{API}/interventions", headers=users[0],
                     json={"customer_id": "T3-007", "scenario": "sustained_high_risk"}).json()
    assert iv["status"] == "pending_approval" and iv["customer_impacting"]
    assert iv["contributing_indicators"]
    assert client.patch(f"{API}/interventions/{iv['id']}", json={"status": "initiated"}).status_code == 409
    approve = {"approve": True, "comment": "Agreed"}
    assert client.post(f"{API}/interventions/{iv['id']}/approve", json=approve).status_code == 401
    assert client.post(f"{API}/interventions/{iv['id']}/approve", json=approve, headers=users[0]).status_code == 403
    assert client.post(f"{API}/interventions/{iv['id']}/approve", json=approve, headers=users[1]).json()["status"] == "approved"
    assert client.patch(f"{API}/interventions/{iv['id']}", json={"status": "initiated"}).status_code == 200
    assert client.patch(f"{API}/interventions/{iv['id']}", json={"status": "completed"}).status_code == 422
    done = client.patch(f"{API}/interventions/{iv['id']}", json={"status": "completed", "outcome": "Handed to collections"})
    assert done.json()["status"] == "completed"


def test_dashboard_filters_and_delinquency_split(client):
    d = client.get(f"{API}/monitoring/dashboard").json()
    k = d["kpis"]
    assert k["delinquent_customers"] > 0 and k["early_warning_customers"] > 0
    assert d["trend_series"] and d["by_level"]
    sme = client.get(f"{API}/monitoring/dashboard", params={"portfolio": "sme_finance"}).json()
    assert 0 < sme["customers"] < d["customers"]
    assert all(g["name"] == "sme_finance" for g in sme["breakdown"]["portfolio"])


@pytest.fixture
def ews_auth_client(tmp_path, monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "test-only-secret-" * 4)
    monkeypatch.setenv("CORS_ORIGINS", "[]")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'ews_auth.db'}")
    from app.main import create_app

    with TestClient(create_app()) as c:
        yield c


def _call_all_ews_endpoints(
    c: TestClient,
    headers: dict[str, str] | None = None,
    customer_id: str = "AUTH-CUST-001",
    assessment_id: str = "assess-1",
) -> dict[str, int]:
    csv_bytes = b"customer_id,customer_type\nAUTH-CUST-001,individual\n"
    kw = {"headers": headers} if headers else {}
    return {
        "upload": c.post(
            f"{API}/upload?data_type=customers",
            files={"file": ("customers.csv", csv_bytes, "text/csv")},
            **kw,
        ).status_code,
        "assess": c.post(f"{API}/assess", **kw).status_code,
        "watchlist": c.get(f"{API}/watchlist", **kw).status_code,
        "customer": c.get(f"{API}/customer/{customer_id}", **kw).status_code,
        "alert": c.post(
            f"{API}/alert/{assessment_id}",
            json={
                "decision": "Continue Monitoring",
                "reason": "Routine review",
                "analyst_id": "spoofed",
            },
            **kw,
        ).status_code,
        "explain": c.post(f"{API}/explain/{customer_id}", **kw).status_code,
        "portfolio": c.get(f"{API}/portfolio", **kw).status_code,
    }


def test_ews_endpoints_reject_missing_and_malformed_tokens(ews_auth_client):
    assert ews_auth_client.get("/health").status_code == 200

    missing = _call_all_ews_endpoints(ews_auth_client)
    assert all(code == 401 for code in missing.values()), missing

    malformed = _call_all_ews_endpoints(
        ews_auth_client,
        headers={"Authorization": "Bearer not-a-valid-jwt"},
    )
    assert all(code == 401 for code in malformed.values()), malformed


def test_ews_endpoints_reject_expired_and_revoked_tokens(ews_auth_client):
    from app.core.security import encode_token

    user, auth_headers = _register_and_login(ews_auth_client, "ews-expire@example.com")
    expired_token = encode_token(
        ews_auth_client.app.state.settings,
        user["id"],
        "expired-session-id",
        "access",
        int(time.time()) - 60,
    )
    expired = _call_all_ews_endpoints(
        ews_auth_client,
        headers={"Authorization": f"Bearer {expired_token}"},
    )
    assert all(code == 401 for code in expired.values()), expired

    logout_res = ews_auth_client.post("/api/v1/auth/logout", headers=auth_headers)
    assert logout_res.status_code == 204

    revoked = _call_all_ews_endpoints(ews_auth_client, headers=auth_headers)
    assert all(code == 401 for code in revoked.values()), revoked


def test_ews_endpoints_succeed_for_authenticated_user_and_record_analyst_id(ews_auth_client):
    user, auth_headers = _register_and_login(
        ews_auth_client, "ews-analyst@example.com", "Verified Analyst"
    )

    customers_csv = (
        b"customer_id,customer_type,employment_category,portfolio_segment\n"
        b"AUTH-001,individual,salaried,retail\n"
    )
    loans_csv = (
        b"customer_id,loan_id,product_type,sanctioned_amount,"
        b"outstanding_balance,tenure_months,instalment_amount\n"
        b"AUTH-001,LN-AUTH-1,personal_loan,100000,80000,24,5000\n"
    )
    repayments_csv = (
        b"customer_id,loan_id,due_date,payment_date,amount_due,amount_paid,dpd,repayment_status\n"
        b"AUTH-001,LN-AUTH-1,2026-01-01,2026-01-01,5000,5000,0,on_time\n"
    )

    for data_type, filename, payload in (
        ("customers", "customers.csv", customers_csv),
        ("loans", "loans.csv", loans_csv),
        ("repayments", "repayments.csv", repayments_csv),
    ):
        res = ews_auth_client.post(
            f"{API}/upload?data_type={data_type}",
            files={"file": (filename, payload, "text/csv")},
            headers=auth_headers,
        )
        assert res.status_code == 200
        assert res.json()["status"] == "success"

    assess = ews_auth_client.post(f"{API}/assess", headers=auth_headers)
    assert assess.status_code == 200
    assert assess.json()["total_assessed"] == 1

    watchlist = ews_auth_client.get(f"{API}/watchlist", headers=auth_headers)
    assert watchlist.status_code == 200
    assert watchlist.json()["total"] == 1

    detail = ews_auth_client.get(f"{API}/customer/AUTH-001", headers=auth_headers)
    assert detail.status_code == 200
    assessment_id = detail.json()["assessments"][0]["id"]

    alert = ews_auth_client.post(
        f"{API}/alert/{assessment_id}",
        headers=auth_headers,
        json={
            "decision": "Requires Investigation",
            "reason": "Verified by authenticated analyst",
            "analyst_id": "spoofed-client-id",
        },
    )
    assert alert.status_code == 200
    assert alert.json()["analyst_id"] == user["id"]

    explain = ews_auth_client.post(f"{API}/explain/AUTH-001", headers=auth_headers)
    assert explain.status_code == 200
    assert explain.json()["customer_id"] == "AUTH-001"

    portfolio = ews_auth_client.get(f"{API}/portfolio", headers=auth_headers)
    assert portfolio.status_code == 200
    assert portfolio.json()["total_customers"] == 1

