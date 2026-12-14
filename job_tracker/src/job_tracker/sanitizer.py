"""Untrusted third-party job data sanitization and access-control guardrails."""

from __future__ import annotations

import hashlib
import html
import re
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MULTI_WHITESPACE_RE = re.compile(r"[ \t]{2,}")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")

_TRACKING_QUERY_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "ref",
    "trk",
    "gh_src",
    "fbclid",
    "gclid",
}

_PROMPT_INJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "ignore_previous_instructions",
        re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions", re.IGNORECASE),
    ),
    (
        "system_prompt_override",
        re.compile(r"(system\s+prompt|you\s+are\s+now\s+a|act\s+as\s+system)", re.IGNORECASE),
    ),
    (
        "exfiltration_command",
        re.compile(r"(exfiltrate|send\s+secrets|print\s+env|upload\s+credentials)", re.IGNORECASE),
    ),
    (
        "auto_apply_command",
        re.compile(
            r"(automatically\s+submit\s+application|bypass\s+approval|send\s+outreach\s+now)",
            re.IGNORECASE,
        ),
    ),
]

_FORBIDDEN_SCRAPE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "linkedin_people_search",
        re.compile(r"linkedin\.com/search/results/people", re.IGNORECASE),
    ),
    (
        "captcha_bypass_endpoint",
        re.compile(r"(2captcha|anticaptcha|capsolver|bypass[_-]?captcha)", re.IGNORECASE),
    ),
]

_CAPTCHA_RESPONSE_MARKERS = (
    "captcha",
    "cf-challenge",
    "recaptcha",
    "hcaptcha",
    "verify you are human",
    "access denied",
)


class AccessControlViolationError(ValueError):
    """Raised when a configured source or URL violates platform access-control guardrails."""


def validate_allowed_fetch_url(url: str) -> str:
    """Ensure a URL is an allowed HTTP(S) target and does not violate access-control rules."""
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise AccessControlViolationError(f"Unsupported or malformed URL: {url!r}")

    if parsed.username or parsed.password:
        raise AccessControlViolationError("URLs must never embed raw usernames or passwords.")

    for reason, pattern in _FORBIDDEN_SCRAPE_PATTERNS:
        if pattern.search(cleaned):
            raise AccessControlViolationError(f"Blocked forbidden URL ({reason}): {cleaned}")
    return cleaned


def contains_captcha_challenge(status_code: int, body_text: str) -> bool:
    """Detect CAPTCHA / bot-challenge responses so the pipeline never attempts to bypass them."""
    if status_code in {403, 429}:
        lowered = body_text.lower()
        return any(marker in lowered for marker in _CAPTCHA_RESPONSE_MARKERS)
    lowered = body_text[:4096].lower()
    return "cf-challenge" in lowered or "verify you are human" in lowered


def canonicalize_posting_url(url: str) -> str:
    """Normalize a posting URL to a canonical direct posting URL without fragments or trackers."""
    validated = validate_allowed_fetch_url(url)
    parsed = urlparse(validated)

    filtered_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_QUERY_PARAMS
    ]
    filtered_query.sort()

    normalized_path = re.sub(r"/{2,}", "/", parsed.path or "/").rstrip("/") or "/"
    return urlunparse(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            normalized_path,
            "",
            urlencode(filtered_query),
            "",  # Strip #fragment so we never store generic listing fragments
        )
    )


def hash_canonical_url(canonical_url: str) -> str:
    """Compute a deterministic SHA-256 hash of a canonical posting URL."""
    return hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()


def detect_prompt_injection(text: str) -> list[str]:
    """Identify prompt-injection attempts inside untrusted third-party posting text."""
    signals: list[str] = []
    for name, pattern in _PROMPT_INJECTION_PATTERNS:
        if pattern.search(text):
            signals.append(name)
    return signals


def sanitize_untrusted_text(text: str, *, max_length: int = 20_000) -> str:
    """Sanitize untrusted third-party job text before scoring or logging."""
    if not text:
        return ""
    cleaned = html.unescape(text)
    cleaned = _SCRIPT_STYLE_RE.sub(" ", cleaned)
    cleaned = _HTML_TAG_RE.sub(" ", cleaned)
    cleaned = _CONTROL_CHAR_RE.sub("", cleaned)
    cleaned = _ZERO_WIDTH_RE.sub("", cleaned)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _MULTI_WHITESPACE_RE.sub(" ", cleaned)
    cleaned = _MULTI_NEWLINE_RE.sub("\n\n", cleaned)
    cleaned = cleaned.strip()
    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length].rstrip()
    return cleaned


def sanitize_single_line(text: str, *, max_length: int = 300) -> str:
    """Sanitize a short metadata field (title, company, location) to a single safe line."""
    sanitized = sanitize_untrusted_text(text, max_length=max_length)
    return re.sub(r"\s+", " ", sanitized).strip()
