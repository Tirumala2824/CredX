"""End-to-end tests for 4 consecutive 6-hour cycles, schema preservation, retries, and archiving."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from job_tracker.approval import ApprovalRequiredError
from job_tracker.config import RuntimeConfig
from job_tracker.discovery import DiscoveryError, JobDiscoveryClient
from job_tracker.google_workspace import LocalDriveArchiveClient, LocalSheetsTrackerClient
from job_tracker.ledger import LocalFileLedgerStore
from job_tracker.models import FitBand, SearchCriteria, SourceConfig, SourceKind
from job_tracker.pipeline import run_job_tracking_cycle


def _valid_criteria() -> SearchCriteria:
    return SearchCriteria(
        target_locations=["Bengaluru", "Hyderabad", "Remote India"],
        seniority_levels=["Mid-level", "Senior"],
        last_working_day_feb10_year=2026,
        matched_resume_name="Pitani_Durga_Prasad_AI_Engineer_2026.pdf",
        recency_hours=24,
    )


def test_four_consecutive_six_hour_runs_zero_duplicates_and_multi_city_consolidation(
    tmp_path: Path,
) -> None:
    base_time = datetime(2026, 5, 1, 0, 0, tzinfo=UTC)

    # Mock authorized job feed returning overlapping postings across 4 six-hour cycles,
    # including a multi-city mass posting, an old (>24h) role, and a closed role.
    cycle_counter = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        idx = cycle_counter["n"]
        run_time = base_time + timedelta(hours=6 * idx)
        jobs = [
            # Same role posted in Bengaluru & Hyderabad -> should consolidate into ONE row on cycle 0,
            # and be deduplicated on cycles 1, 2, 3.
            {
                "title": "Senior AI Engineer - Multi-Agent Systems",
                "company": "Acme AI",
                "location": "Bengaluru",
                "url": "https://careers.acme-ai.example/jobs/101?utm_source=portal#top",
                "description": (
                    "Build enterprise AI, multi-agent orchestration, RAG pipelines, "
                    "LangGraph, Python, and FastAPI backend services."
                ),
                "posted_at": (base_time - timedelta(hours=2)).isoformat(),
                "employment_type": "Full-time",
            },
            {
                "title": "Senior AI Engineer - Multi-Agent Systems",
                "company": "Acme AI",
                "location": "Hyderabad",
                "url": "https://careers.acme-ai.example/jobs/102",
                "description": (
                    "Build enterprise AI, multi-agent orchestration, RAG pipelines, "
                    "LangGraph, Python, and FastAPI backend services."
                ),
                "posted_at": (base_time - timedelta(hours=1)).isoformat(),
                "employment_type": "Full-time",
            },
            # Expired >24h posting -> must be excluded
            {
                "title": "Old GenAI Engineer",
                "company": "Legacy Corp",
                "location": "Bengaluru",
                "url": "https://careers.legacy.example/jobs/old",
                "description": "Python RAG LLM",
                "posted_at": (run_time - timedelta(hours=48)).isoformat(),
            },
            # Closed posting -> must be excluded
            {
                "title": "Closed LLM Engineer",
                "company": "Closed Corp",
                "location": "Bengaluru",
                "url": "https://careers.closed.example/jobs/999",
                "description": "Python RAG LLM",
                "posted_at": (run_time - timedelta(hours=1)).isoformat(),
                "status": "closed",
            },
        ]
        # Introduce one genuinely new role on cycle 2
        if idx >= 2:
            jobs.append(
                {
                    "title": "GenAI Backend Engineer",
                    "company": "NovaCloud",
                    "location": "Remote India",
                    "url": "https://careers.novacloud.example/roles/55",
                    "description": "Python FastAPI RAG Azure OpenAI backend microservices.",
                    "posted_at": (run_time - timedelta(hours=1)).isoformat(),
                }
            )
        return httpx.Response(200, json={"jobs": jobs})

    transport = httpx.MockTransport(handler)
    http_client = httpx.Client(transport=transport)

    # Custom existing Sheet schema with extra & reordered columns to verify schema preservation.
    custom_headers = [
        "Custom Tracker ID",
        "Company",
        "Role Title",
        "Location",
        "Fit",
        "Posting URL",
        "Drive JD Archive",
        "Matched Resume",
        "Employment Type",
        "Application Deadline",
        "Status",
        "Custom User Notes",
    ]
    sheets = LocalSheetsTrackerClient(
        tmp_path / "AI_GenAI_Job_Tracker_2026_Updated.json",
        initial_headers=custom_headers,
    )
    drive = LocalDriveArchiveClient(tmp_path / "drive_archive")
    ledger = LocalFileLedgerStore(tmp_path / "ledger")

    config = RuntimeConfig(
        local_state_dir=str(tmp_path),
        criteria=_valid_criteria(),
        sources=[
            SourceConfig(
                name="authorized-ai-portal",
                kind=SourceKind.JOB_PORTAL,
                endpoint_url="https://jobs.example.com/api/v1/ai-roles",
            )
        ],
    )

    results = []
    for i in range(4):
        cycle_counter["n"] = i
        discovery = JobDiscoveryClient(http_client=http_client, retry_base_delay_seconds=0.0)
        res = run_job_tracking_cycle(
            config,
            now=base_time + timedelta(hours=6 * i),
            run_id=f"cycle-{i}",
            discovery_client=discovery,
            ledger_store=ledger,
            sheets_client=sheets,
            drive_client=drive,
        )
        results.append(res)

    http_client.close()

    # Verify 4 durable checkpoints recorded
    checkpoints = ledger.list_checkpoints()
    assert len(checkpoints) == 4
    assert [cp.new_rows_logged for cp in checkpoints] == [1, 0, 1, 0]

    # Verify Sheet schema preserved identically and zero duplicate rows
    headers, _, _ = sheets.read_existing_state()
    assert headers == custom_headers
    rows = sheets.read_all_rows()
    assert len(rows) == 2

    # First row is consolidated multi-city Acme AI role
    acme_row = rows[0]
    assert acme_row[0] == ""  # Custom Tracker ID untouched
    assert acme_row[1] == "Acme AI"
    assert acme_row[2] == "Senior AI Engineer - Multi-Agent Systems"
    assert "2 cities" in acme_row[3]
    assert "Bengaluru" in acme_row[3] and "Hyderabad" in acme_row[3]
    assert acme_row[4] == FitBand.HIGH.value
    assert (
        acme_row[5] == "https://careers.acme-ai.example/jobs/102"
        or acme_row[5] == "https://careers.acme-ai.example/jobs/101"
    )
    assert acme_row[7] == "Pitani_Durga_Prasad_AI_Engineer_2026.pdf"
    assert acme_row[8] == "Full-time"
    assert acme_row[9] == ""  # No deadline stated -> never guessed
    assert acme_row[10] == "Pending User Approval"

    # Second row is NovaCloud role discovered on cycle 2
    nova_row = rows[1]
    assert nova_row[1] == "NovaCloud"
    assert nova_row[8] == ""  # Employment type not stated -> never inferred

    # Verify verbatim job descriptions archived in Drive folder
    archived_files = list((tmp_path / "drive_archive").glob("*.txt"))
    assert len(archived_files) == 2
    archive_text = archived_files[0].read_text(encoding="utf-8")
    assert "=== BEGIN VERBATIM JOB DESCRIPTION (UNTRUSTED THIRD-PARTY DATA) ===" in archive_text
    assert "Pitani_Durga_Prasad_AI_Engineer_2026.pdf" in archive_text

    # Verify approval gate metadata on digests
    assert all(r.digest.approval_required for r in results)
    assert all(r.digest.external_actions_taken == 0 for r in results)

    # Verify audit log JSONL exists and has structured records
    audit_lines = (
        (tmp_path / "ledger" / "audit_logs.jsonl").read_text(encoding="utf-8").splitlines()
    )
    assert len(audit_lines) >= 8
    parsed = [json.loads(line) for line in audit_lines]
    assert any(entry["event"] == "job_tracker_run_completed" for entry in parsed)


def test_simulated_api_failure_triggers_retries_alert_and_leaves_sheet_uncorrupted(
    tmp_path: Path,
) -> None:
    attempts = {"count": 0}
    sleep_delays: list[float] = []

    def failing_handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        return httpx.Response(503, text="Upstream service unavailable")

    http_client = httpx.Client(transport=httpx.MockTransport(failing_handler))
    sheets = LocalSheetsTrackerClient(tmp_path / "AI_GenAI_Job_Tracker_2026_Updated.json")
    drive = LocalDriveArchiveClient(tmp_path / "drive_archive")
    ledger = LocalFileLedgerStore(tmp_path / "ledger")

    config = RuntimeConfig(
        local_state_dir=str(tmp_path),
        max_retries=3,
        retry_base_delay_seconds=0.5,
        criteria=_valid_criteria(),
        sources=[
            SourceConfig(
                name="flaky-careers-api",
                kind=SourceKind.COMPANY_CAREERS,
                endpoint_url="https://careers.flaky.example/api/jobs",
            )
        ],
    )

    discovery = JobDiscoveryClient(
        http_client=http_client,
        max_retries=3,
        retry_base_delay_seconds=0.5,
        sleep_fn=lambda d: sleep_delays.append(d),
    )

    with pytest.raises(DiscoveryError):
        run_job_tracking_cycle(
            config,
            run_id="failing-run-1",
            discovery_client=discovery,
            ledger_store=ledger,
            sheets_client=sheets,
            drive_client=drive,
        )

    http_client.close()

    # Verify exponential backoff retries occurred (3 attempts -> 2 backoff sleeps: 0.5s, 1.0s)
    assert attempts["count"] == 3
    assert sleep_delays == [0.5, 1.0]

    # Verify Sheet has zero partial or corrupted rows
    assert sheets.read_all_rows() == []

    # Verify failure checkpoint and structured ERROR alert were persisted
    checkpoints = ledger.list_checkpoints()
    assert len(checkpoints) == 1
    assert checkpoints[0].status == "failed"
    assert checkpoints[0].failed_sources == ["flaky-careers-api"]

    audit_lines = (
        (tmp_path / "ledger" / "audit_logs.jsonl").read_text(encoding="utf-8").splitlines()
    )
    events = [json.loads(line) for line in audit_lines]
    assert any(e["severity"] == "ERROR" and e["event"] == "job_tracker_run_failed" for e in events)


def test_drive_archive_blocks_resume_overwrite_without_explicit_approval(tmp_path: Path) -> None:
    drive = LocalDriveArchiveClient(tmp_path / "drive_archive")
    from job_tracker.models import ConsolidatedJobPosting, FitAssessment

    posting = ConsolidatedJobPosting(
        title="AI Engineer",
        company="Acme",
        locations=["Bengaluru"],
        location_display="Bengaluru",
        canonical_url="https://careers.acme.example/1",
        canonical_url_hash="abc1234567890",
        description_verbatim="Verbatim JD",
        description_sanitized="Verbatim JD",
        posted_at=datetime.now(UTC),
    )
    assessment = FitAssessment(posting=posting, fit_band=FitBand.HIGH, score=85)

    with pytest.raises(ApprovalRequiredError):
        drive.archive_verbatim_jd(
            assessment,
            matched_resume_name="resume.pdf",
            overwrite_resume=True,
        )
