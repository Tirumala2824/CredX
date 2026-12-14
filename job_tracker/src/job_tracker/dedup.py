"""Deduplication and multi-city mass-posting consolidation."""

from __future__ import annotations

import re
from collections import defaultdict

from job_tracker.models import ConsolidatedJobPosting, JobPosting

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def normalize_company_role_key(company: str, title: str) -> str:
    """Create a case-insensitive normalized key for (company, role title) deduplication."""
    norm_company = _NON_ALNUM_RE.sub(" ", company.lower()).strip()
    norm_title = _NON_ALNUM_RE.sub(" ", title.lower()).strip()
    return f"{norm_company}::{norm_title}"


def deduplicate_and_consolidate(
    postings: list[JobPosting],
    *,
    existing_url_hashes: set[str],
    existing_company_role_keys: set[str],
) -> tuple[list[ConsolidatedJobPosting], int]:
    """Deduplicate against Sheet + persistent ledger and consolidate multi-city postings.

    Returns:
        (consolidated_new_postings, skipped_duplicate_count)
    """
    skipped = 0
    seen_url_hashes_in_run: set[str] = set()
    grouped_by_role: dict[str, list[JobPosting]] = defaultdict(list)

    for posting in postings:
        if posting.is_closed:
            skipped += 1
            continue

        role_key = normalize_company_role_key(posting.company, posting.title)

        if (
            posting.canonical_url_hash in existing_url_hashes
            or role_key in existing_company_role_keys
            or posting.canonical_url_hash in seen_url_hashes_in_run
        ):
            skipped += 1
            continue

        seen_url_hashes_in_run.add(posting.canonical_url_hash)
        grouped_by_role[role_key].append(posting)

    consolidated: list[ConsolidatedJobPosting] = []
    for _role_key, group in grouped_by_role.items():
        # Sort by most recent posted_at first so canonical record is deterministic.
        group_sorted = sorted(group, key=lambda p: p.posted_at, reverse=True)
        primary = group_sorted[0]

        unique_locations: list[str] = []
        seen_loc_lower: set[str] = set()
        for item in group_sorted:
            loc = item.location.strip()
            if loc and loc.lower() not in seen_loc_lower:
                seen_loc_lower.add(loc.lower())
                unique_locations.append(loc)

        if not unique_locations:
            unique_locations = ["Unspecified"]

        is_mass_posting = len(unique_locations) > 1
        location_display = (
            f"{', '.join(unique_locations)} ({len(unique_locations)} cities)"
            if is_mass_posting
            else unique_locations[0]
        )

        additional_urls = [
            item.canonical_url
            for item in group_sorted[1:]
            if item.canonical_url != primary.canonical_url
        ]
        source_names = sorted({item.source_name for item in group_sorted})
        injection_signals = sorted({sig for item in group_sorted for sig in item.injection_signals})

        # Preserve employment_type and application_deadline only if explicitly stated.
        employment_type = next(
            (item.employment_type for item in group_sorted if item.employment_type.strip()),
            "",
        )
        application_deadline = next(
            (
                item.application_deadline
                for item in group_sorted
                if item.application_deadline.strip()
            ),
            "",
        )

        consolidated.append(
            ConsolidatedJobPosting(
                title=primary.title,
                company=primary.company,
                locations=unique_locations,
                location_display=location_display,
                canonical_url=primary.canonical_url,
                canonical_url_hash=primary.canonical_url_hash,
                additional_urls=additional_urls,
                source_names=source_names,
                description_verbatim=primary.description_verbatim,
                description_sanitized=primary.description_sanitized,
                posted_at=primary.posted_at,
                employment_type=employment_type,
                application_deadline=application_deadline,
                required_language=primary.required_language,
                is_mass_posting=is_mass_posting,
                prompt_injection_flagged=bool(injection_signals),
                injection_signals=injection_signals,
            )
        )

    return consolidated, skipped
