"""Google Workspace (Sheets + Drive) and Secret Manager integrations with least-privilege IAM."""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from job_tracker.approval import ApprovalGuard, ExternalActionType
from job_tracker.dedup import normalize_company_role_key
from job_tracker.models import ArchiveRecord, FitAssessment
from job_tracker.sanitizer import canonicalize_posting_url, hash_canonical_url

# Least-privilege scopes: only Sheets and Drive file access for shared tracker & archive folder.
GOOGLE_WORKSPACE_SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.file",
]

DEFAULT_TRACKER_HEADERS = [
    "Date Logged",
    "Fit",
    "Score",
    "Company",
    "Role Title",
    "Location",
    "Employment Type",
    "Posted Date",
    "Application Deadline",
    "Posting URL",
    "Drive JD Archive",
    "Matched Resume",
    "Status",
    "Recruiter Search URL",
    "Peer Search URL",
    "Notes",
]

# Maps common existing header aliases in AI_GenAI_Job_Tracker_2026_Updated to canonical row values
# so the existing schema and column order are always preserved.
_HEADER_FIELD_ALIASES: dict[str, str] = {
    "date logged": "date_logged",
    "date": "date_logged",
    "fit": "fit",
    "fit band": "fit",
    "match": "fit",
    "score": "score",
    "fit score": "score",
    "company": "company",
    "company name": "company",
    "role": "title",
    "role title": "title",
    "title": "title",
    "job title": "title",
    "position": "title",
    "location": "location",
    "city": "location",
    "employment type": "employment_type",
    "type": "employment_type",
    "posted": "posted_date",
    "posted date": "posted_date",
    "deadline": "application_deadline",
    "application deadline": "application_deadline",
    "url": "canonical_url",
    "posting url": "canonical_url",
    "job url": "canonical_url",
    "link": "canonical_url",
    "drive jd archive": "drive_archive_ref",
    "jd archive": "drive_archive_ref",
    "archive": "drive_archive_ref",
    "matched resume": "matched_resume",
    "resume": "matched_resume",
    "status": "status",
    "recruiter search url": "recruiter_search_url",
    "peer search url": "peer_search_url",
    "notes": "notes",
    "flags": "notes",
}


class SecretProvider(Protocol):
    def get_secret(self, secret_name: str) -> str: ...


class SecretManagerProvider:
    """Fetches authorized API tokens from Google Cloud Secret Manager via service account IAM."""

    def __init__(self, project_id: str) -> None:
        self.project_id = project_id.strip()

    def get_secret(self, secret_name: str) -> str:
        # Allow local/container env override when running outside GCP.
        env_key = f"SECRET_{re.sub(r'[^A-Za-z0-9]+', '_', secret_name).upper()}"
        if env_val := os.environ.get(env_key, "").strip():
            return env_val

        if not self.project_id:
            return ""

        from google.cloud import secretmanager

        client = secretmanager.SecretManagerServiceClient()
        resource_name = (
            secret_name
            if secret_name.startswith("projects/")
            else f"projects/{self.project_id}/secrets/{secret_name}/versions/latest"
        )
        response = client.access_secret_version(request={"name": resource_name})
        return response.payload.data.decode("utf-8")


class SheetsTrackerClient(Protocol):
    """Protocol for reading and appending rows to AI_GenAI_Job_Tracker_2026_Updated."""

    def read_existing_state(self) -> tuple[list[str], set[str], set[str]]: ...

    def append_rows_atomically(
        self,
        headers: list[str],
        rows: list[list[str]],
    ) -> int: ...


class DriveArchiveClient(Protocol):
    """Protocol for archiving verbatim job descriptions alongside matched resumes."""

    def archive_verbatim_jd(
        self,
        assessment: FitAssessment,
        *,
        matched_resume_name: str,
        overwrite_resume: bool = False,
        approval_guard: ApprovalGuard | None = None,
        explicit_approval_token: str | None = None,
    ) -> ArchiveRecord: ...


def build_schema_preserving_row(
    headers: list[str],
    assessment: FitAssessment,
    *,
    archive_record: ArchiveRecord | None,
    matched_resume_name: str,
    logged_at: datetime,
) -> list[str]:
    """Map an assessment onto the exact existing header schema of AI_GenAI_Job_Tracker_2026_Updated."""
    p = assessment.posting
    notes_parts = list(assessment.flags)
    if p.additional_urls:
        notes_parts.append(f"Additional city URLs: {len(p.additional_urls)}")

    values: dict[str, str] = {
        "date_logged": logged_at.strftime("%Y-%m-%d %H:%M UTC"),
        "fit": assessment.fit_band.value,
        "score": str(assessment.score),
        "company": p.company,
        "title": p.title,
        "location": p.location_display,
        "employment_type": p.employment_type,  # Empty if not explicitly stated
        "posted_date": p.posted_at.strftime("%Y-%m-%d"),
        "application_deadline": p.application_deadline,  # Empty if not stated
        "canonical_url": p.canonical_url,
        "drive_archive_ref": archive_record.drive_file_name if archive_record else "",
        "matched_resume": matched_resume_name,
        "status": "Pending User Approval",
        "recruiter_search_url": assessment.recruiter_search_url,
        "peer_search_url": assessment.peer_search_url,
        "notes": "; ".join(notes_parts),
    }

    row: list[str] = []
    for header in headers:
        normalized = header.strip().lower()
        field_key = _HEADER_FIELD_ALIASES.get(normalized)
        row.append(values.get(field_key, "") if field_key else "")
    return row


def extract_existing_dedup_keys(
    headers: list[str],
    data_rows: list[list[str]],
) -> tuple[set[str], set[str]]:
    """Extract canonical URL hashes and company+role keys from existing Sheet rows."""
    lowered = [h.strip().lower() for h in headers]
    url_idx = next(
        (i for i, h in enumerate(lowered) if _HEADER_FIELD_ALIASES.get(h) == "canonical_url"), None
    )
    company_idx = next(
        (i for i, h in enumerate(lowered) if _HEADER_FIELD_ALIASES.get(h) == "company"), None
    )
    title_idx = next(
        (i for i, h in enumerate(lowered) if _HEADER_FIELD_ALIASES.get(h) == "title"), None
    )

    url_hashes: set[str] = set()
    company_role_keys: set[str] = set()

    for row in data_rows:
        if url_idx is not None and url_idx < len(row) and row[url_idx].strip():
            raw_url = row[url_idx].strip()
            try:
                url_hashes.add(hash_canonical_url(canonicalize_posting_url(raw_url)))
            except ValueError:
                url_hashes.add(hash_canonical_url(raw_url))
        if (
            company_idx is not None
            and title_idx is not None
            and company_idx < len(row)
            and title_idx < len(row)
        ):
            comp = row[company_idx].strip()
            title = row[title_idx].strip()
            if comp and title:
                company_role_keys.add(normalize_company_role_key(comp, title))

    return url_hashes, company_role_keys


def format_verbatim_archive_document(
    assessment: FitAssessment,
    *,
    matched_resume_name: str,
    archived_at: datetime,
) -> str:
    """Format an archive document preserving the exact verbatim job description safely."""
    p = assessment.posting
    return "\n".join(
        [
            "=== JOB ARCHIVE METADATA (TRUSTED SYSTEM HEADER) ===",
            f"Company: {p.company}",
            f"Role Title: {p.title}",
            f"Location: {p.location_display}",
            f"Canonical URL: {p.canonical_url}",
            f"Canonical URL SHA-256: {p.canonical_url_hash}",
            f"Posted At: {p.posted_at.isoformat()}",
            f"Employment Type: {p.employment_type or 'Not stated'}",
            f"Application Deadline: {p.application_deadline or 'Not stated'}",
            f"Matched Resume: {matched_resume_name}",
            f"Fit Band: {assessment.fit_band.value} ({assessment.score}/100)",
            f"Prompt Injection Flagged: {p.prompt_injection_flagged}",
            f"Archived At: {archived_at.isoformat()}",
            "=== BEGIN VERBATIM JOB DESCRIPTION (UNTRUSTED THIRD-PARTY DATA) ===",
            p.description_verbatim,
            "=== END VERBATIM JOB DESCRIPTION ===",
        ]
    )


def _safe_filename(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", text.strip())
    return cleaned.strip("_")[:80] or "posting"


class LocalSheetsTrackerClient:
    """Local JSON-backed tracker sheet simulating AI_GenAI_Job_Tracker_2026_Updated."""

    def __init__(
        self,
        sheet_file: str | Path,
        *,
        initial_headers: list[str] | None = None,
    ) -> None:
        self.sheet_file = Path(sheet_file)
        self.sheet_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.sheet_file.exists():
            headers = initial_headers or list(DEFAULT_TRACKER_HEADERS)
            self._write_state({"headers": headers, "rows": []})

    def _read_state(self) -> dict[str, Any]:
        return json.loads(self.sheet_file.read_text(encoding="utf-8"))

    def _write_state(self, state: dict[str, Any]) -> None:
        tmp = self.sheet_file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        os.replace(tmp, self.sheet_file)

    def read_existing_state(self) -> tuple[list[str], set[str], set[str]]:
        state = self._read_state()
        headers = list(state.get("headers") or DEFAULT_TRACKER_HEADERS)
        rows = list(state.get("rows") or [])
        url_hashes, role_keys = extract_existing_dedup_keys(headers, rows)
        return headers, url_hashes, role_keys

    def append_rows_atomically(
        self,
        headers: list[str],
        rows: list[list[str]],
    ) -> int:
        if not rows:
            return 0
        state = self._read_state()
        existing_headers = list(state.get("headers") or headers)
        for row in rows:
            if len(row) != len(existing_headers):
                raise ValueError(
                    f"Row length ({len(row)}) does not match existing sheet schema ({len(existing_headers)})."
                )
        state["rows"] = list(state.get("rows") or []) + rows
        self._write_state(state)
        return len(rows)

    def read_all_rows(self) -> list[list[str]]:
        return list(self._read_state().get("rows") or [])


class LocalDriveArchiveClient:
    """Local filesystem Drive archive mirror for tests and container smoke runs."""

    def __init__(self, archive_dir: str | Path) -> None:
        self.archive_dir = Path(archive_dir)
        self.archive_dir.mkdir(parents=True, exist_ok=True)

    def archive_verbatim_jd(
        self,
        assessment: FitAssessment,
        *,
        matched_resume_name: str,
        overwrite_resume: bool = False,
        approval_guard: ApprovalGuard | None = None,
        explicit_approval_token: str | None = None,
    ) -> ArchiveRecord:
        if overwrite_resume:
            guard = approval_guard or ApprovalGuard()
            guard.require_approval(
                ExternalActionType.OVERWRITE_RESUME,
                target=matched_resume_name,
                explicit_approval_token=explicit_approval_token,
            )

        now = datetime.now(UTC)
        p = assessment.posting
        file_name = (
            f"{now.strftime('%Y%m%d')}_{_safe_filename(p.company)}_"
            f"{_safe_filename(p.title)}_{p.canonical_url_hash[:8]}.txt"
        )
        content = format_verbatim_archive_document(
            assessment,
            matched_resume_name=matched_resume_name,
            archived_at=now,
        )
        target = self.archive_dir / file_name
        tmp = target.with_suffix(".txt.tmp")
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, target)
        return ArchiveRecord(
            company=p.company,
            title=p.title,
            canonical_url_hash=p.canonical_url_hash,
            drive_file_id=f"local:{file_name}",
            drive_file_name=file_name,
            matched_resume_name=matched_resume_name,
            archived_at=now,
        )


class GoogleSheetsTrackerClient:
    """Google Sheets API v4 client authenticated via managed service account ADC."""

    def __init__(self, spreadsheet_id: str, sheet_tab_name: str = "Sheet1") -> None:
        if not spreadsheet_id.strip():
            raise ValueError("spreadsheet_id is required for GoogleSheetsTrackerClient.")
        import google.auth
        from googleapiclient.discovery import build

        creds, _ = google.auth.default(scopes=GOOGLE_WORKSPACE_SCOPES)
        self._service = build("sheets", "v4", credentials=creds, cache_discovery=False)
        self.spreadsheet_id = spreadsheet_id.strip()
        self.sheet_tab_name = sheet_tab_name.strip() or "Sheet1"

    def read_existing_state(self) -> tuple[list[str], set[str], set[str]]:
        result = (
            self._service.spreadsheets()
            .values()
            .get(spreadsheetId=self.spreadsheet_id, range=f"{self.sheet_tab_name}!A1:ZZ")
            .execute()
        )
        values: list[list[str]] = result.get("values", [])
        if not values:
            return list(DEFAULT_TRACKER_HEADERS), set(), set()
        headers = values[0]
        data_rows = values[1:]
        url_hashes, role_keys = extract_existing_dedup_keys(headers, data_rows)
        return headers, url_hashes, role_keys

    def append_rows_atomically(
        self,
        headers: list[str],
        rows: list[list[str]],
    ) -> int:
        if not rows:
            return 0
        for row in rows:
            if len(row) != len(headers):
                raise ValueError(
                    f"Row length ({len(row)}) does not match Sheet schema ({len(headers)})."
                )
        (
            self._service.spreadsheets()
            .values()
            .append(
                spreadsheetId=self.spreadsheet_id,
                range=f"{self.sheet_tab_name}!A1",
                valueInputOption="RAW",
                insertDataOption="INSERT_ROWS",
                body={"values": rows},
            )
            .execute()
        )
        return len(rows)


class GoogleDriveArchiveClient:
    """Google Drive API v3 client archiving verbatim JDs into the designated folder only."""

    def __init__(self, archive_folder_id: str) -> None:
        if not archive_folder_id.strip():
            raise ValueError("archive_folder_id is required for GoogleDriveArchiveClient.")
        import google.auth
        from googleapiclient.discovery import build

        creds, _ = google.auth.default(scopes=GOOGLE_WORKSPACE_SCOPES)
        self._service = build("drive", "v3", credentials=creds, cache_discovery=False)
        self.archive_folder_id = archive_folder_id.strip()

    def archive_verbatim_jd(
        self,
        assessment: FitAssessment,
        *,
        matched_resume_name: str,
        overwrite_resume: bool = False,
        approval_guard: ApprovalGuard | None = None,
        explicit_approval_token: str | None = None,
    ) -> ArchiveRecord:
        if overwrite_resume:
            guard = approval_guard or ApprovalGuard()
            guard.require_approval(
                ExternalActionType.OVERWRITE_RESUME,
                target=matched_resume_name,
                explicit_approval_token=explicit_approval_token,
            )

        from googleapiclient.http import MediaInMemoryUpload

        now = datetime.now(UTC)
        p = assessment.posting
        file_name = (
            f"{now.strftime('%Y%m%d')}_{_safe_filename(p.company)}_"
            f"{_safe_filename(p.title)}_{p.canonical_url_hash[:8]}.txt"
        )
        content = format_verbatim_archive_document(
            assessment,
            matched_resume_name=matched_resume_name,
            archived_at=now,
        ).encode("utf-8")

        media = MediaInMemoryUpload(content, mimetype="text/plain", resumable=False)
        created = (
            self._service.files()
            .create(
                body={
                    "name": file_name,
                    "parents": [self.archive_folder_id],
                    "description": f"Verbatim JD archive matched to resume {matched_resume_name}",
                },
                media_body=media,
                fields="id,name",
            )
            .execute()
        )
        return ArchiveRecord(
            company=p.company,
            title=p.title,
            canonical_url_hash=p.canonical_url_hash,
            drive_file_id=created["id"],
            drive_file_name=created["name"],
            matched_resume_name=matched_resume_name,
            archived_at=now,
        )
