"""Startup configuration and single-batch search criteria validation."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from job_tracker.models import SearchCriteria, SourceConfig


class MissingCriteriaError(ValueError):
    """Raised when one or more required startup search criteria are missing."""

    def __init__(self, missing_items: list[dict[str, str]]) -> None:
        self.missing_items = missing_items
        lines = [
            "Startup halted: missing required search criteria. Please confirm all items in one batch:",
        ]
        for idx, item in enumerate(missing_items, start=1):
            lines.append(f"  {idx}. [{item['field']}] {item['prompt']}")
        super().__init__("\n".join(lines))

    def to_payload(self) -> dict[str, Any]:
        return {
            "status": "halted_missing_criteria",
            "missing_count": len(self.missing_items),
            "missing_items": self.missing_items,
            "message": str(self),
        }


class RuntimeConfig(BaseModel):
    """Runtime settings for a single scheduled job-tracker execution."""

    tracker_sheet_name: str = "AI_GenAI_Job_Tracker_2026_Updated"
    spreadsheet_id: str = ""
    sheet_tab_name: str = "Sheet1"
    drive_archive_folder_id: str = ""
    ledger_backend: str = Field(default="local", pattern="^(gcs|local)$")
    gcs_bucket: str = ""
    gcs_prefix: str = "job-tracker"
    local_state_dir: str = "/tmp/job_tracker_state"
    gcp_project_id: str = ""
    alert_webhook_url: str = ""
    max_retries: int = Field(default=3, ge=1, le=5)
    retry_base_delay_seconds: float = Field(default=1.0, ge=0.0, le=30.0)
    dry_run: bool = False
    criteria: SearchCriteria = Field(default_factory=SearchCriteria)
    sources: list[SourceConfig] = Field(default_factory=list)


@dataclass(frozen=True)
class CriteriaValidationResult:
    valid: bool
    missing_items: list[dict[str, str]]


def validate_search_criteria(criteria: SearchCriteria) -> CriteriaValidationResult:
    """Validate all required search criteria in one batch before discovery begins."""
    missing: list[dict[str, str]] = []

    cleaned_locations = [loc.strip() for loc in criteria.target_locations if loc.strip()]
    if not cleaned_locations:
        missing.append(
            {
                "field": "target_locations",
                "prompt": "Provide target locations / remote policy (e.g. 'Bengaluru, Hyderabad, Remote India').",
            }
        )

    cleaned_seniority = [lvl.strip() for lvl in criteria.seniority_levels if lvl.strip()]
    if not cleaned_seniority:
        missing.append(
            {
                "field": "seniority_levels",
                "prompt": "Provide target seniority levels (e.g. 'Mid-level, Senior, Staff').",
            }
        )

    if criteria.last_working_day_feb10_year is None or not (
        2024 <= criteria.last_working_day_feb10_year <= 2035
    ):
        missing.append(
            {
                "field": "last_working_day_feb10_year",
                "prompt": "Confirm the 4-digit year for the February 10 last working day (e.g. 2026 or 2027).",
            }
        )

    if not criteria.matched_resume_name.strip():
        missing.append(
            {
                "field": "matched_resume_name",
                "prompt": "Specify the matched resume filename in Google Drive to reference alongside archived JDs.",
            }
        )

    return CriteriaValidationResult(valid=len(missing) == 0, missing_items=missing)


def require_valid_search_criteria(criteria: SearchCriteria) -> None:
    """Halt immediately with a single batched error if any search criterion is missing."""
    result = validate_search_criteria(criteria)
    if not result.valid:
        raise MissingCriteriaError(result.missing_items)


def _parse_csv_env(name: str) -> list[str]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def load_runtime_config(config_path: str | Path | None = None) -> RuntimeConfig:
    """Load runtime config from an optional JSON file merged with environment variables."""
    data: dict[str, Any] = {}
    if config_path is not None:
        path = Path(config_path)
        data = json.loads(path.read_text(encoding="utf-8"))

    criteria_data: dict[str, Any] = dict(data.get("criteria", {}))

    if env_locs := _parse_csv_env("JOB_TRACKER_TARGET_LOCATIONS"):
        criteria_data["target_locations"] = env_locs
    if env_sen := _parse_csv_env("JOB_TRACKER_SENIORITY_LEVELS"):
        criteria_data["seniority_levels"] = env_sen
    if env_year := os.environ.get("JOB_TRACKER_FEB10_LWD_YEAR", "").strip():
        try:
            criteria_data["last_working_day_feb10_year"] = int(env_year)
        except ValueError:
            criteria_data["last_working_day_feb10_year"] = None
    if env_resume := os.environ.get("JOB_TRACKER_MATCHED_RESUME_NAME", "").strip():
        criteria_data["matched_resume_name"] = env_resume
    if env_recency := os.environ.get("JOB_TRACKER_RECENCY_HOURS", "").strip():
        criteria_data["recency_hours"] = int(env_recency)

    data["criteria"] = criteria_data

    env_overrides = {
        "spreadsheet_id": "JOB_TRACKER_SPREADSHEET_ID",
        "sheet_tab_name": "JOB_TRACKER_SHEET_TAB_NAME",
        "drive_archive_folder_id": "JOB_TRACKER_DRIVE_FOLDER_ID",
        "ledger_backend": "JOB_TRACKER_LEDGER_BACKEND",
        "gcs_bucket": "JOB_TRACKER_GCS_BUCKET",
        "gcs_prefix": "JOB_TRACKER_GCS_PREFIX",
        "local_state_dir": "JOB_TRACKER_LOCAL_STATE_DIR",
        "gcp_project_id": "GCP_PROJECT_ID",
        "alert_webhook_url": "JOB_TRACKER_ALERT_WEBHOOK_URL",
    }
    for field_name, env_key in env_overrides.items():
        if val := os.environ.get(env_key, "").strip():
            data[field_name] = val

    if env_retries := os.environ.get("JOB_TRACKER_MAX_RETRIES", "").strip():
        data["max_retries"] = int(env_retries)
    if env_delay := os.environ.get("JOB_TRACKER_RETRY_BASE_DELAY", "").strip():
        data["retry_base_delay_seconds"] = float(env_delay)
    if os.environ.get("JOB_TRACKER_DRY_RUN", "").strip().lower() in {"1", "true", "yes"}:
        data["dry_run"] = True

    if raw_sources := os.environ.get("JOB_TRACKER_SOURCES_JSON", "").strip():
        data["sources"] = json.loads(raw_sources)

    return RuntimeConfig.model_validate(data)
