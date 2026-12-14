"""Fit scoring and manual-only LinkedIn referral link generation."""

from __future__ import annotations

from urllib.parse import quote_plus

from job_tracker.models import (
    ConsolidatedJobPosting,
    FitAssessment,
    FitBand,
    SearchCriteria,
)


def build_manual_linkedin_referral_urls(company: str, title: str) -> tuple[str, str]:
    """Generate manual-only LinkedIn people-search URLs for High/Medium matches.

    IMPORTANT: These URLs are strictly for the user to open manually in a browser.
    The pipeline never fetches or scrapes LinkedIn people-search pages.
    """
    role_keyword = title.split("-")[0].split("|")[0].strip()
    recruiter_q = quote_plus(f"{company} recruiter")
    peer_q = quote_plus(f"{company} {role_keyword}")
    base = "https://www.linkedin.com/search/results/people/?keywords="
    suffix = "&origin=GLOBAL_SEARCH_HEADER"
    return f"{base}{recruiter_q}{suffix}", f"{base}{peer_q}{suffix}"


def assess_fit(
    posting: ConsolidatedJobPosting,
    criteria: SearchCriteria,
) -> FitAssessment:
    """Evaluate a consolidated job posting against candidate core skills and hard gates."""
    searchable_text = f"{posting.title}\n{posting.description_sanitized}".lower()

    matched_skills = [skill for skill in criteria.core_skills if skill.lower() in searchable_text]
    missing_skills = [
        skill for skill in criteria.core_skills if skill.lower() not in searchable_text
    ]

    flags: list[str] = []
    hard_gate_failed = False

    # Language gate
    allowed_langs = {lang.lower() for lang in criteria.allowed_languages}
    req_lang = (posting.required_language or "english").lower().strip()
    if allowed_langs and req_lang and req_lang not in allowed_langs:
        hard_gate_failed = True
        flags.append(f"Language requirement mismatch: requires {posting.required_language}")

    # Location gate (matches if any target location or 'remote' overlaps)
    target_locs = [loc.lower() for loc in criteria.target_locations]
    posting_locs = [loc.lower() for loc in posting.locations]
    location_matched = False
    for p_loc in posting_locs:
        if "remote" in p_loc and any("remote" in t for t in target_locs):
            location_matched = True
            break
        if any(t in p_loc or p_loc in t for t in target_locs):
            location_matched = True
            break

    if target_locs and not location_matched:
        hard_gate_failed = True
        flags.append(f"Location outside target list ({posting.location_display})")

    if posting.is_mass_posting:
        flags.append(
            f"Multi-city posting consolidated ({len(posting.locations)} cities: {', '.join(posting.locations)})"
        )

    if posting.prompt_injection_flagged:
        flags.append(
            f"Untrusted text flagged for prompt-injection markers: {', '.join(posting.injection_signals)}"
        )

    # Role title bonus
    role_match = any(role.lower() in posting.title.lower() for role in criteria.target_roles)

    # Compute deterministic 0-100 score
    skill_ratio = len(matched_skills) / max(len(criteria.core_skills), 1)
    raw_score = (
        int(round(skill_ratio * 75)) + (15 if role_match else 0) + (10 if location_matched else 0)
    )
    score = max(0, min(100, raw_score))

    if hard_gate_failed:
        fit_band = FitBand.LOW
        score = min(score, 40)
    elif score >= 60 and len(matched_skills) >= 3:
        fit_band = FitBand.HIGH
    elif score >= 35 and len(matched_skills) >= 1:
        fit_band = FitBand.MEDIUM
    else:
        fit_band = FitBand.LOW

    highlights: list[str] = []
    if matched_skills:
        highlights.append(f"Matches core skills: {', '.join(matched_skills[:5])}")
    if role_match:
        highlights.append(f"Role title aligns with target track ({posting.title})")
    if posting.is_mass_posting:
        highlights.append(f"Available across multiple cities: {', '.join(posting.locations)}")

    recruiter_url = ""
    peer_url = ""
    if fit_band in {FitBand.HIGH, FitBand.MEDIUM}:
        recruiter_url, peer_url = build_manual_linkedin_referral_urls(
            posting.company, posting.title
        )

    return FitAssessment(
        posting=posting,
        fit_band=fit_band,
        score=score,
        matched_skills=matched_skills,
        missing_skills=missing_skills,
        highlights=highlights,
        flags=flags,
        recruiter_search_url=recruiter_url,
        peer_search_url=peer_url,
    )


def rank_assessments(assessments: list[FitAssessment]) -> list[FitAssessment]:
    """Sort assessments High -> Medium -> Low, then by score descending."""
    order = {FitBand.HIGH: 0, FitBand.MEDIUM: 1, FitBand.LOW: 2}
    return sorted(
        assessments,
        key=lambda a: (
            order[a.fit_band],
            -a.score,
            a.posting.company.lower(),
            a.posting.title.lower(),
        ),
    )
