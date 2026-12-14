"""Explicit user approval guardrails and ranked review digest generator."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum

from job_tracker.models import ApprovalGatedDigest, FitAssessment, FitBand


class ExternalActionType(StrEnum):
    SUBMIT_APPLICATION = "submit_application"
    SEND_OUTREACH_MESSAGE = "send_outreach_message"
    OVERWRITE_RESUME = "overwrite_resume"
    CHANGE_ACCOUNT_SETTINGS = "change_account_settings"


class ApprovalRequiredError(PermissionError):
    """Raised whenever an external action is attempted without explicit user approval."""


class ApprovalGuard:
    """Enforces that no external action executes without explicit user approval."""

    def __init__(self, *, approved_actions: set[str] | None = None) -> None:
        self._approved_actions: set[str] = set(approved_actions or set())

    def require_approval(
        self,
        action: ExternalActionType,
        *,
        target: str,
        explicit_approval_token: str | None = None,
    ) -> None:
        key = f"{action.value}:{target}"
        if explicit_approval_token and key in self._approved_actions:
            return
        raise ApprovalRequiredError(
            f"Blocked external action '{action.value}' on '{target}': "
            "explicit user approval is required before proceeding."
        )


def build_approval_gated_digest(
    *,
    run_id: str,
    ranked_assessments: list[FitAssessment],
) -> ApprovalGatedDigest:
    """Render a ranked review summary that awaits explicit user approval."""
    now = datetime.now(UTC)
    high_items = [a for a in ranked_assessments if a.fit_band == FitBand.HIGH]
    med_items = [a for a in ranked_assessments if a.fit_band == FitBand.MEDIUM]
    low_items = [a for a in ranked_assessments if a.fit_band == FitBand.LOW]

    lines = [
        f"# Job Tracker Review Digest (`{run_id}`)",
        "",
        f"- Generated at: `{now.isoformat()}`",
        f"- New roles logged: **{len(ranked_assessments)}** "
        f"(High: {len(high_items)}, Medium: {len(med_items)}, Low: {len(low_items)})",
        "- **Approval Gate:** No applications submitted, no outreach messages sent, and no resumes overwritten. "
        "Reply with explicit approval for any role you want to evaluate or apply to.",
        "",
    ]

    if ranked_assessments:
        lines.extend(
            [
                "| # | Fit | Title | Company | Location | Posted | Deadline | URL |",
                "|---|-----|-------|---------|----------|--------|----------|-----|",
            ]
        )
        for idx, item in enumerate(ranked_assessments, start=1):
            p = item.posting
            posted = p.posted_at.strftime("%Y-%m-%d")
            deadline = p.application_deadline or "—"
            lines.append(
                f"| {idx} | {item.fit_band.value} ({item.score}) | {p.title} | {p.company} | "
                f"{p.location_display} | {posted} | {deadline} | {p.canonical_url} |"
            )
    else:
        lines.append("_No new qualifying AI/GenAI roles discovered in this 6-hour window._")

    if high_items:
        lines.extend(["", "## High-Match Highlights"])
        for item in high_items:
            p = item.posting
            lines.append(f"### {p.title} — {p.company}")
            for bullet in item.highlights[:3]:
                lines.append(f"- {bullet}")
            for flag in item.flags:
                lines.append(f"- **Flag:** {flag}")
            if item.recruiter_search_url:
                lines.append(
                    f"- Manual Recruiter Search (open in browser): {item.recruiter_search_url}"
                )
            if item.peer_search_url:
                lines.append(f"- Manual Team Peer Search (open in browser): {item.peer_search_url}")

    digest_items = [
        {
            "fit": item.fit_band.value,
            "score": item.score,
            "title": item.posting.title,
            "company": item.posting.company,
            "location": item.posting.location_display,
            "posted_at": item.posting.posted_at.isoformat(),
            "application_deadline": item.posting.application_deadline,
            "canonical_url": item.posting.canonical_url,
            "recruiter_search_url": item.recruiter_search_url,
            "peer_search_url": item.peer_search_url,
            "flags": item.flags,
        }
        for item in ranked_assessments
    ]

    return ApprovalGatedDigest(
        run_id=run_id,
        generated_at=now,
        approval_required=True,
        external_actions_taken=0,
        total_new_matches=len(ranked_assessments),
        high_matches=len(high_items),
        medium_matches=len(med_items),
        low_matches=len(low_items),
        markdown_summary="\n".join(lines),
        items=digest_items,
    )
