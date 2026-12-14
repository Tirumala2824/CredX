"""Core domain models for the serverless job-tracking pipeline."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class FitBand(StrEnum):
    HIGH = "High"
    MEDIUM = "Medium"
    LOW = "Low"


class SourceKind(StrEnum):
    JOB_PORTAL = "job_portal"
    COMPANY_CAREERS = "company_careers"
    LINKEDIN_JOBS = "linkedin_jobs"
    PUBLIC_SOCIAL = "public_social"


class SearchCriteria(BaseModel):
    """User-confirmed search criteria validated in a single batch at startup."""

    target_locations: list[str] = Field(default_factory=list)
    seniority_levels: list[str] = Field(default_factory=list)
    last_working_day_feb10_year: int | None = None
    target_roles: list[str] = Field(
        default_factory=lambda: [
            "AI Engineer",
            "GenAI Engineer",
            "Agentic AI Developer",
            "LLM Engineer",
            "ML Engineer",
        ]
    )
    core_skills: list[str] = Field(
        default_factory=lambda: [
            "enterprise ai",
            "multi-agent",
            "rag",
            "langchain",
            "langgraph",
            "python",
            "fastapi",
            "backend",
            "azure openai",
            "llm",
        ]
    )
    allowed_languages: list[str] = Field(default_factory=lambda: ["english"])
    matched_resume_name: str = ""
    recency_hours: int = Field(default=24, ge=1, le=336)


class SourceConfig(BaseModel):
    """Authorized discovery source definition."""

    name: str
    kind: SourceKind
    endpoint_url: str
    enabled: bool = True
    auth_secret_name: str | None = None
    timeout_seconds: float = Field(default=15.0, ge=1.0, le=60.0)


class JobPosting(BaseModel):
    """Normalized raw job posting fetched from an authorized source."""

    source_name: str
    source_kind: SourceKind
    title: str
    company: str
    location: str
    canonical_url: str
    canonical_url_hash: str
    description_verbatim: str
    description_sanitized: str
    posted_at: datetime
    employment_type: str = ""
    application_deadline: str = ""
    is_closed: bool = False
    required_language: str = "english"
    prompt_injection_flagged: bool = False
    injection_signals: list[str] = Field(default_factory=list)


class ConsolidatedJobPosting(BaseModel):
    """Deduplicated posting with multi-city spread consolidated into a single row."""

    title: str
    company: str
    locations: list[str]
    location_display: str
    canonical_url: str
    canonical_url_hash: str
    additional_urls: list[str] = Field(default_factory=list)
    source_names: list[str] = Field(default_factory=list)
    description_verbatim: str
    description_sanitized: str
    posted_at: datetime
    employment_type: str = ""
    application_deadline: str = ""
    required_language: str = "english"
    is_mass_posting: bool = False
    prompt_injection_flagged: bool = False
    injection_signals: list[str] = Field(default_factory=list)


class FitAssessment(BaseModel):
    """Quick fit evaluation and manual-only referral links for a consolidated posting."""

    posting: ConsolidatedJobPosting
    fit_band: FitBand
    score: int = Field(ge=0, le=100)
    matched_skills: list[str] = Field(default_factory=list)
    missing_skills: list[str] = Field(default_factory=list)
    highlights: list[str] = Field(default_factory=list)
    flags: list[str] = Field(default_factory=list)
    recruiter_search_url: str = ""
    peer_search_url: str = ""


class ArchiveRecord(BaseModel):
    """Reference to an archived verbatim job description in Google Drive."""

    company: str
    title: str
    canonical_url_hash: str
    drive_file_id: str
    drive_file_name: str
    matched_resume_name: str
    archived_at: datetime


class RunCheckpoint(BaseModel):
    """Durable checkpoint committed to persistent cloud storage after each run."""

    run_id: str
    started_at: datetime
    completed_at: datetime
    status: str
    discovered_count: int = 0
    deduplicated_count: int = 0
    new_rows_logged: int = 0
    archived_count: int = 0
    failed_sources: list[str] = Field(default_factory=list)
    canonical_url_hashes: list[str] = Field(default_factory=list)
    company_role_keys: list[str] = Field(default_factory=list)


class AuditLogEntry(BaseModel):
    """Structured audit log entry persisted to cloud storage and stdout JSON logs."""

    timestamp: datetime
    run_id: str
    severity: str
    event: str
    message: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class ApprovalGatedDigest(BaseModel):
    """Ranked review summary requiring explicit user approval before any external action."""

    run_id: str
    generated_at: datetime
    approval_required: bool = True
    external_actions_taken: int = 0
    total_new_matches: int = 0
    high_matches: int = 0
    medium_matches: int = 0
    low_matches: int = 0
    markdown_summary: str
    items: list[dict[str, Any]] = Field(default_factory=list)
