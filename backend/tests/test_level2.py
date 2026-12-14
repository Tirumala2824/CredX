"""Level 2 smoke tests on sample_data_v3: trends, correlation, prioritisation,
event reclassification, intervention approval and the portfolio dashboard."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

DATA = Path(__file__).resolve().parents[1] / "sample_data_v3"
API = "/api/v1/ews"


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    mp = pytest.MonkeyPatch()
    mp.setenv("JWT_SECRET", "test-only-secret-" * 4)
    mp.setenv("CORS_ORIGINS", "[]")
    mp.setenv("DATABASE_URL", f"sqlite:///{tmp_path_factory.mktemp('l2') / 'test.db'}")
    from app.main import create_app

    with TestClient(create_app()) as c:
        for t in ("customers", "loans", "repayments", "exposure", "cashflow"):
            with open(DATA / f"{t}.csv", "rb") as f:
                assert c.post(f"{API}/upload?data_type={t}", files={"file": (f"{t}.csv", f)}).json()["status"] == "success"
        assert c.post(f"{API}/assess").json()["history"]["snapshots"] > 300
        yield c
    mp.undo()


@pytest.fixture(scope="module")
def auth_headers(client):
    acct = {
        "email": "lead.analyst@example.com",
        "full_name": "Lead Analyst",
        "password": "Long unique passphrase 99!",
    }
    res = client.post("/api/v1/auth/register", json=acct)
    assert res.status_code == 201
    tok = client.post(
        "/api/v1/auth/login", json={"email": acct["email"], "password": acct["password"]}
    ).json()
    return {"Authorization": f"Bearer {tok['access_token']}"}


def _row(client, headers, cid):
    items = client.get(f"{API}/monitoring/priority", headers=headers).json()["items"]
    return next(i for i in items if i["customer_id"] == cid)


def test_trend_correlation_and_priority(client, auth_headers):
    t7 = _row(client, auth_headers, "T3-007")
    assert t7["trend"] == "deteriorating" and t7["delinquency"]["bucket"] in ("SMA-1", "SMA-2", "NPA")
    assert t7["tier"] == "P1" and t7["probability_of_deterioration"] > 0
    # Same warning pattern, larger exposure -> higher expected loss -> higher priority.
    assert _row(client, auth_headers, "T3-003")["expected_loss"] > _row(client, auth_headers, "T3-004")["expected_loss"]
    corr = client.get(f"{API}/monitoring/customer/T3-003/trend", headers=auth_headers).json()["correlation"]
    assert corr["families"] and corr["interactions"]  # SHAP family effects + learned combined effects


def test_processing_error_reclassification_recalculates(client, auth_headers):
    ws = client.get(f"{API}/workspace/T3-006", headers=auth_headers).json()
    event = next(r for r in ws["repayments"] if r["dpd"] == 31)
    # Client-supplied actor is rejected.
    rejected = client.post(
        f"{API}/repayments/{event['id']}/classification",
        headers=auth_headers,
        json={"classification": "processing_error", "reason": "Auto-debit mandate failure", "actor": "qa"},
    )
    assert rejected.status_code == 422
    res = client.post(
        f"{API}/repayments/{event['id']}/classification",
        headers=auth_headers,
        json={"classification": "processing_error", "reason": "Auto-debit mandate failure"},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["excluded_from_scoring"] and body["score_after"] < body["score_before"]
    ws_after = client.get(f"{API}/workspace/T3-006", headers=auth_headers).json()
    classified = next(r for r in ws_after["repayments"] if r["id"] == event["id"])
    assert classified["classification"]["actor"] == "Lead Analyst"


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
    assert iv["created_by"] == "Analyst 1"
    assert iv["contributing_indicators"]
    assert client.patch(f"{API}/interventions/{iv['id']}", headers=users[0], json={"status": "initiated"}).status_code == 409
    approve = {"approve": True, "comment": "Agreed"}
    assert client.post(f"{API}/interventions/{iv['id']}/approve", json=approve).status_code == 401
    assert client.post(f"{API}/interventions/{iv['id']}/approve", json=approve, headers=users[0]).status_code == 403
    assert client.post(f"{API}/interventions/{iv['id']}/approve", json=approve, headers=users[1]).json()["status"] == "approved"
    assert client.patch(f"{API}/interventions/{iv['id']}", headers=users[0], json={"status": "initiated"}).status_code == 200
    assert client.patch(f"{API}/interventions/{iv['id']}", headers=users[0], json={"status": "completed"}).status_code == 422
    done = client.patch(f"{API}/interventions/{iv['id']}", headers=users[0], json={"status": "completed", "outcome": "Handed to collections"})
    assert done.json()["status"] == "completed"


def test_dashboard_filters_and_delinquency_split(client, auth_headers):
    d = client.get(f"{API}/monitoring/dashboard", headers=auth_headers).json()
    k = d["kpis"]
    assert k["delinquent_customers"] > 0 and k["early_warning_customers"] > 0
    assert d["trend_series"] and d["by_level"]
    sme = client.get(f"{API}/monitoring/dashboard", headers=auth_headers, params={"portfolio": "sme_finance"}).json()
    assert 0 < sme["customers"] < d["customers"]
    assert all(g["name"] == "sme_finance" for g in sme["breakdown"]["portfolio"])


MONITORING_ENDPOINTS = [
    ("POST", f"{API}/monitoring/history/rebuild", None),
    ("GET", f"{API}/monitoring/customer/T3-003/trend", None),
    ("GET", f"{API}/monitoring/priority", None),
    ("GET", f"{API}/monitoring/dashboard", None),
    ("GET", f"{API}/workspace/T3-003", None),
    ("POST", f"{API}/workspace/T3-003/briefing", None),
    ("POST", f"{API}/cases", {"customer_id": "T3-003", "summary": "unauth"}),
    ("GET", f"{API}/cases", None),
    ("PATCH", f"{API}/cases/fake-id", {"note": "unauth"}),
    ("POST", f"{API}/cases/fake-id/notes", {"body": "unauth"}),
    ("POST", f"{API}/cases/fake-id/info-requests", {"items": ["bank statement"]}),
    ("PATCH", f"{API}/info-requests/fake-id", {"status": "fulfilled", "response": "ok"}),
    ("POST", f"{API}/cases/fake-id/classification", {"corrected_category": "High", "reason": "test"}),
    ("POST", f"{API}/repayments/fake-id/classification", {"classification": "processing_error", "reason": "test"}),
    ("DELETE", f"{API}/repayments/fake-id/classification", None),
    ("POST", f"{API}/interventions", {"customer_id": "T3-003", "scenario": "temporary_missed_instalment"}),
    ("GET", f"{API}/interventions", None),
    ("PATCH", f"{API}/interventions/fake-id", {"notes": "unauth"}),
    ("POST", f"{API}/interventions/fake-id/approve", {"approve": True, "comment": "unauth"}),
]


@pytest.mark.parametrize("method,path,payload", MONITORING_ENDPOINTS)
@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer invalid-token-value"}])
def test_monitoring_endpoints_require_valid_bearer_token(client, method, path, payload, headers):
    res = client.request(method, path, json=payload, headers=headers)
    assert res.status_code == 401


def test_actor_derived_from_authenticated_user_and_client_actor_rejected(client, auth_headers):
    # Client-supplied actor is rejected on case and intervention creation.
    bad_case = client.post(
        f"{API}/cases",
        headers=auth_headers,
        json={"customer_id": "T3-003", "actor": "spoofed-analyst", "summary": "check"},
    )
    assert bad_case.status_code == 422

    bad_iv = client.post(
        f"{API}/interventions",
        headers=auth_headers,
        json={"customer_id": "T3-003", "scenario": "temporary_missed_instalment", "actor": "spoofed-analyst"},
    )
    assert bad_iv.status_code == 422

    # Valid authenticated case creation records authenticated user identity.
    case_res = client.post(
        f"{API}/cases",
        headers=auth_headers,
        json={"customer_id": "T3-003", "summary": "Authenticated investigation"},
    )
    assert case_res.status_code == 201
    case = case_res.json()
    assert case["created_by"] == "Lead Analyst"

    # Valid authenticated intervention records authenticated user identity.
    iv_res = client.post(
        f"{API}/interventions",
        headers=auth_headers,
        json={"customer_id": "T3-003", "case_id": case["id"], "scenario": "temporary_missed_instalment"},
    )
    assert iv_res.status_code == 201
    assert iv_res.json()["created_by"] == "Lead Analyst"

    # Workspace activity trail records the authenticated user, never a spoofed actor.
    ws = client.get(f"{API}/workspace/T3-003", headers=auth_headers).json()
    assert ws["activities"]
    assert all(a["actor"] == "Lead Analyst" for a in ws["activities"])

    # DELETE /repayments/{id}/classification ignores any query param actor and logs authenticated user.
    ws_t6 = client.get(f"{API}/workspace/T3-006", headers=auth_headers).json()
    classified_event = next(r for r in ws_t6["repayments"] if r["classification"] is not None)
    del_res = client.delete(
        f"{API}/repayments/{classified_event['id']}/classification",
        headers=auth_headers,
        params={"actor": "spoofed-actor"},
    )
    assert del_res.status_code == 200
    ws_t6_after = client.get(f"{API}/workspace/T3-006", headers=auth_headers).json()
    assert ws_t6_after["activities"][0]["actor"] == "Lead Analyst"

