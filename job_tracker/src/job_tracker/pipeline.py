"""End-to-end 6-hour job-tracking pipeline orchestrator."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from job_tracker.alerts import AlertDispatcher, StructuredLogger
from job_tracker.approval import ApprovalGuard, build_approval_gated_digest
from job_tracker.config import RuntimeConfig, require_valid_search_criteria
from job_tracker.dedup import deduplicate_and_consolidate, normalize_company_role_key
from job_tracker.discovery import CaptchaBlockedError, DiscoveryError, JobDiscoveryClient
from job_tracker.google_workspace import (
    DriveArchiveClient,
    GoogleDriveArchiveClient,
    GoogleSheetsTrackerClient,
    LocalDriveArchiveClient,
    LocalSheetsTrackerClient,
    SecretManagerProvider,
    SheetsTrackerClient,
    build_schema_preserving_row,
)
from job_tracker.ledger import GCSLedgerStore, LedgerStore, LocalFileLedgerStore
from job_tracker.models import (
    ApprovalGatedDigest,
    ArchiveRecord,
    JobPosting,
    RunCheckpoint,
)
from job_tracker.scoring import assess_fit, rank_assessments


@dataclass
class PipelineRunResult:
    checkpoint: RunCheckpoint
    digest: ApprovalGatedDigest
    archive_records: list[ArchiveRecord]
    alerts_emitted: list[dict]


def run_job_tracking_cycle(
    config: RuntimeConfig,
    *,
    now: datetime | None = None,
    run_id: str | None = None,
    discovery_client: JobDiscoveryClient | None = None,
    ledger_store: LedgerStore | None = None,
    sheets_client: SheetsTrackerClient | None = None,
    drive_client: DriveArchiveClient | None = None,
    alert_dispatcher: AlertDispatcher | None = None,
    approval_guard: ApprovalGuard | None = None,
) -> PipelineRunResult:
    """Execute one complete, atomic 6-hour job-tracking cycle."""
    started_at = now or datetime.now(UTC)
    effective_run_id = (
        run_id or f"run-{started_at.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
    )

    logger = StructuredLogger(effective_run_id)
    alerts = alert_dispatcher or AlertDispatcher(logger, webhook_url=config.alert_webhook_url)
    guard = approval_guard or ApprovalGuard()

    # Step 1: Validate all search criteria in a single batch before any discovery or I/O.
    require_valid_search_criteria(config.criteria)
    logger.emit(
        severity="INFO",
        event="criteria_validated",
        message="All startup search criteria validated.",
        metadata={
            "target_locations": config.criteria.target_locations,
            "seniority_levels": config.criteria.seniority_levels,
            "last_working_day_feb10_year": config.criteria.last_working_day_feb10_year,
            "recency_hours": config.criteria.recency_hours,
        },
    )

    # Wire default infrastructure clients if not injected (for production Cloud Run Job).
    state_root = Path(config.local_state_dir)
    if ledger_store is None:
        if config.ledger_backend == "gcs":
            ledger_store = GCSLedgerStore(config.gcs_bucket, prefix=config.gcs_prefix)
        else:
            ledger_store = LocalFileLedgerStore(state_root / "ledger")

    if sheets_client is None:
        if config.spreadsheet_id and not config.dry_run:
            sheets_client = GoogleSheetsTrackerClient(
                spreadsheet_id=config.spreadsheet_id,
                sheet_tab_name=config.sheet_tab_name,
            )
        else:
            sheets_client = LocalSheetsTrackerClient(
                state_root / f"{config.tracker_sheet_name}.json"
            )

    if drive_client is None:
        if config.drive_archive_folder_id and not config.dry_run:
            drive_client = GoogleDriveArchiveClient(config.drive_archive_folder_id)
        else:
            drive_client = LocalDriveArchiveClient(state_root / "drive_archive")

    if discovery_client is None:
        secret_provider = SecretManagerProvider(config.gcp_project_id)
        discovery_client = JobDiscoveryClient(
            secret_resolver=secret_provider.get_secret,
            max_retries=config.max_retries,
            retry_base_delay_seconds=config.retry_base_delay_seconds,
        )

    # Step 2: Load existing state from BOTH persistent ledger and AI_GenAI_Job_Tracker_2026_Updated.
    ledger_hashes = ledger_store.load_known_url_hashes()
    ledger_role_keys = ledger_store.load_known_company_role_keys()
    sheet_headers, sheet_hashes, sheet_role_keys = sheets_client.read_existing_state()

    existing_url_hashes = ledger_hashes | sheet_hashes
    existing_role_keys = ledger_role_keys | sheet_role_keys

    logger.emit(
        severity="INFO",
        event="state_loaded",
        message="Loaded deduplication state from persistent ledger and tracker Sheet.",
        metadata={
            "ledger_hashes": len(ledger_hashes),
            "sheet_hashes": len(sheet_hashes),
            "sheet_columns": len(sheet_headers),
        },
    )

    # Step 3: Query authorized sources with exponential backoff retries.
    discovered: list[JobPosting] = []
    failed_sources: list[str] = []

    for source in config.sources:
        if not source.enabled:
            continue
        try:
            source_postings = discovery_client.fetch_source(
                source,
                now=started_at,
                recency_hours=config.criteria.recency_hours,
            )
            discovered.extend(source_postings)
            logger.emit(
                severity="INFO",
                event="source_queried",
                message=f"Fetched {len(source_postings)} recent postings from '{source.name}'.",
                metadata={
                    "source": source.name,
                    "kind": source.kind.value,
                    "count": len(source_postings),
                },
            )
        except (DiscoveryError, CaptchaBlockedError) as exc:
            failed_sources.append(source.name)
            alerts.send_failure_alert(
                title=f"Discovery source failure: {source.name}",
                details=str(exc),
                failed_sources=[source.name],
                metadata={"source_kind": source.kind.value},
            )

    # If all enabled sources failed, abort cleanly without modifying the Sheet.
    enabled_sources = [s for s in config.sources if s.enabled]
    if enabled_sources and len(failed_sources) == len(enabled_sources):
        completed_at = datetime.now(UTC)
        failed_checkpoint = RunCheckpoint(
            run_id=effective_run_id,
            started_at=started_at,
            completed_at=completed_at,
            status="failed",
            discovered_count=0,
            deduplicated_count=0,
            new_rows_logged=0,
            archived_count=0,
            failed_sources=failed_sources,
        )
        ledger_store.commit_run(failed_checkpoint, logger.entries)
        raise DiscoveryError(
            f"All {len(enabled_sources)} enabled discovery sources failed: {', '.join(failed_sources)}"
        )

    # Step 4: Deduplicate against Sheet + ledger and consolidate multi-city postings.
    consolidated, skipped_dups = deduplicate_and_consolidate(
        discovered,
        existing_url_hashes=existing_url_hashes,
        existing_company_role_keys=existing_role_keys,
    )

    # Step 5: Score fit & rank High -> Medium -> Low.
    assessments = [assess_fit(posting, config.criteria) for posting in consolidated]
    ranked = rank_assessments(assessments)

    # Step 6: Archive verbatim job descriptions & prepare schema-preserving Sheet rows.
    archive_records: list[ArchiveRecord] = []
    staged_rows: list[list[str]] = []
    new_hashes: list[str] = []
    new_role_keys: list[str] = []

    try:
        for item in ranked:
            archive_rec = drive_client.archive_verbatim_jd(
                item,
                matched_resume_name=config.criteria.matched_resume_name,
                overwrite_resume=False,
                approval_guard=guard,
            )
            archive_records.append(archive_rec)
            staged_rows.append(
                build_schema_preserving_row(
                    sheet_headers,
                    item,
                    archive_record=archive_rec,
                    matched_resume_name=config.criteria.matched_resume_name,
                    logged_at=started_at,
                )
            )
            new_hashes.append(item.posting.canonical_url_hash)
            new_role_keys.append(
                normalize_company_role_key(item.posting.company, item.posting.title)
            )

        # Step 7: Atomic batch append to AI_GenAI_Job_Tracker_2026_Updated (never leaves partial rows).
        rows_logged = sheets_client.append_rows_atomically(sheet_headers, staged_rows)
    except Exception as exc:
        alerts.send_failure_alert(
            title="Workspace sync failure",
            details=str(exc),
            failed_sources=failed_sources,
            metadata={"staged_rows": len(staged_rows)},
        )
        failed_checkpoint = RunCheckpoint(
            run_id=effective_run_id,
            started_at=started_at,
            completed_at=datetime.now(UTC),
            status="failed",
            discovered_count=len(discovered),
            deduplicated_count=skipped_dups,
            new_rows_logged=0,
            archived_count=len(archive_records),
            failed_sources=failed_sources,
        )
        ledger_store.commit_run(failed_checkpoint, logger.entries)
        raise

    # Step 8: Emit approval-gated digest and commit durable checkpoint + audit logs.
    digest = build_approval_gated_digest(
        run_id=effective_run_id,
        ranked_assessments=ranked,
    )

    completed_at = datetime.now(UTC)
    status = "partial_success" if failed_sources else "success"
    checkpoint = RunCheckpoint(
        run_id=effective_run_id,
        started_at=started_at,
        completed_at=completed_at,
        status=status,
        discovered_count=len(discovered),
        deduplicated_count=skipped_dups,
        new_rows_logged=rows_logged,
        archived_count=len(archive_records),
        failed_sources=failed_sources,
        canonical_url_hashes=new_hashes,
        company_role_keys=new_role_keys,
    )

    logger.emit(
        severity="INFO",
        event="job_tracker_run_completed",
        message=f"Run '{effective_run_id}' completed with status '{status}'.",
        metadata={
            "discovered": len(discovered),
            "deduplicated": skipped_dups,
            "new_rows_logged": rows_logged,
            "archived_count": len(archive_records),
            "approval_required": digest.approval_required,
            "external_actions_taken": digest.external_actions_taken,
        },
    )
    ledger_store.commit_run(checkpoint, logger.entries)

    return PipelineRunResult(
        checkpoint=checkpoint,
        digest=digest,
        archive_records=archive_records,
        alerts_emitted=alerts.sent_alerts,
    )
