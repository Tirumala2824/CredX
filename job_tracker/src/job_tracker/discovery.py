"""Authorized job discovery connectors with exponential backoff and access-control enforcement."""

from __future__ import annotations

import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from job_tracker.models import JobPosting, SourceConfig
from job_tracker.sanitizer import (
    AccessControlViolationError,
    canonicalize_posting_url,
    contains_captcha_challenge,
    detect_prompt_injection,
    hash_canonical_url,
    sanitize_single_line,
    sanitize_untrusted_text,
    validate_allowed_fetch_url,
)


class DiscoveryError(RuntimeError):
    """Raised when an authorized discovery source fails after all retries."""


class CaptchaBlockedError(AccessControlViolationError):
    """Raised when an upstream source presents a CAPTCHA challenge (never bypassed)."""


def _parse_datetime(raw: Any, default_now: datetime) -> datetime:
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=UTC)
    if isinstance(raw, str) and raw.strip():
        text = raw.strip()
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
        except ValueError:
            pass
        try:
            dt = parsedate_to_datetime(text)
            return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
        except (TypeError, ValueError):
            pass
    return default_now


def _parse_json_feed(
    payload: Any,
    source: SourceConfig,
    now: datetime,
) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("jobs", "postings", "items", "results", "data"):
            candidate = payload.get(key)
            if isinstance(candidate, list):
                return [item for item in candidate if isinstance(item, dict)]
    return []


def _parse_rss_or_atom(xml_text: str) -> list[dict[str, Any]]:
    root = ET.fromstring(xml_text)
    records: list[dict[str, Any]] = []
    # RSS 2.0 <item>
    for item in root.findall(".//item"):
        records.append(
            {
                "title": (item.findtext("title") or "").strip(),
                "company": (
                    item.findtext("author") or item.findtext("source") or "Unknown"
                ).strip(),
                "location": (item.findtext("location") or "Unspecified").strip(),
                "url": (item.findtext("link") or "").strip(),
                "description": (item.findtext("description") or "").strip(),
                "posted_at": (item.findtext("pubDate") or "").strip(),
            }
        )
    if records:
        return records
    # Atom <entry>
    ns = {"atom": "http://www.w3.org/2005/Atom"}
    for entry in root.findall(".//atom:entry", ns):
        link_el = entry.find("atom:link", ns)
        href = link_el.attrib.get("href", "") if link_el is not None else ""
        records.append(
            {
                "title": (entry.findtext("atom:title", default="", namespaces=ns) or "").strip(),
                "company": (
                    entry.findtext("atom:author/atom:name", default="Unknown", namespaces=ns)
                    or "Unknown"
                ).strip(),
                "location": "Unspecified",
                "url": href.strip(),
                "description": (
                    entry.findtext("atom:content", default="", namespaces=ns)
                    or entry.findtext("atom:summary", default="", namespaces=ns)
                    or ""
                ).strip(),
                "posted_at": (
                    entry.findtext("atom:updated", default="", namespaces=ns)
                    or entry.findtext("atom:published", default="", namespaces=ns)
                    or ""
                ).strip(),
            }
        )
    return records


def normalize_raw_posting(
    raw: dict[str, Any],
    *,
    source: SourceConfig,
    now: datetime,
) -> JobPosting | None:
    """Sanitize and normalize a single raw posting dict from an authorized source."""
    raw_url = str(raw.get("url") or raw.get("absolute_url") or raw.get("apply_url") or "").strip()
    if not raw_url:
        return None

    canonical_url = canonicalize_posting_url(raw_url)
    canonical_hash = hash_canonical_url(canonical_url)

    title = sanitize_single_line(str(raw.get("title") or ""))
    company = sanitize_single_line(
        str(raw.get("company") or raw.get("company_name") or source.name)
    )
    location_raw = raw.get("location")
    if isinstance(location_raw, dict):
        location_raw = location_raw.get("name") or ""
    location = sanitize_single_line(str(location_raw or "Unspecified"))

    if not title or not company:
        return None

    description_verbatim = str(raw.get("description") or raw.get("content") or "")
    description_sanitized = sanitize_untrusted_text(description_verbatim)
    injection_signals = detect_prompt_injection(f"{title}\n{description_verbatim}")

    posted_at = _parse_datetime(
        raw.get("posted_at") or raw.get("updated_at") or raw.get("created_at"),
        default_now=now,
    )

    # Preserve employment_type and application_deadline only when explicitly stated.
    employment_type = sanitize_single_line(str(raw.get("employment_type") or ""))
    application_deadline = sanitize_single_line(str(raw.get("application_deadline") or ""))
    required_language = (
        sanitize_single_line(str(raw.get("required_language") or "english")) or "english"
    )

    status_val = str(raw.get("status") or "").strip().lower()
    is_closed = bool(raw.get("is_closed")) or status_val in {"closed", "expired", "filled"}

    return JobPosting(
        source_name=source.name,
        source_kind=source.kind,
        title=title,
        company=company,
        location=location,
        canonical_url=canonical_url,
        canonical_url_hash=canonical_hash,
        description_verbatim=description_verbatim,
        description_sanitized=description_sanitized,
        posted_at=posted_at,
        employment_type=employment_type,
        application_deadline=application_deadline,
        is_closed=is_closed,
        required_language=required_language,
        prompt_injection_flagged=bool(injection_signals),
        injection_signals=injection_signals,
    )


class JobDiscoveryClient:
    """Queries authorized job sources with exponential backoff, recency filtering, and guardrails."""

    def __init__(
        self,
        *,
        http_client: httpx.Client | None = None,
        secret_resolver: Callable[[str], str] | None = None,
        max_retries: int = 3,
        retry_base_delay_seconds: float = 1.0,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._http_client = http_client
        self._secret_resolver = secret_resolver
        self.max_retries = max_retries
        self.retry_base_delay_seconds = retry_base_delay_seconds
        self._sleep = sleep_fn

    def fetch_source(
        self,
        source: SourceConfig,
        *,
        now: datetime,
        recency_hours: int = 24,
    ) -> list[JobPosting]:
        """Fetch postings from one authorized source with retries and 24-hour recency filtering."""
        validated_url = validate_allowed_fetch_url(source.endpoint_url)

        headers: dict[str, str] = {
            "User-Agent": "CredX-JobTrackerScheduler/0.1.0 (+authorized-feed-client)",
            "Accept": "application/json, application/rss+xml, application/atom+xml, text/xml;q=0.9",
        }
        if source.auth_secret_name and self._secret_resolver is not None:
            token = self._secret_resolver(source.auth_secret_name).strip()
            if token:
                headers["Authorization"] = f"Bearer {token}"

        last_error: Exception | None = None
        client = self._http_client or httpx.Client(timeout=source.timeout_seconds)
        try:
            for attempt in range(1, self.max_retries + 1):
                try:
                    response = client.get(validated_url, headers=headers)
                    if contains_captcha_challenge(response.status_code, response.text):
                        raise CaptchaBlockedError(
                            f"Source '{source.name}' returned a CAPTCHA/access challenge "
                            f"(HTTP {response.status_code}); refusing to bypass."
                        )
                    response.raise_for_status()
                    return self._parse_and_filter(
                        response, source=source, now=now, recency_hours=recency_hours
                    )
                except CaptchaBlockedError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    last_error = exc
                    if attempt < self.max_retries:
                        delay = self.retry_base_delay_seconds * (2 ** (attempt - 1))
                        if delay > 0:
                            self._sleep(delay)
        finally:
            if self._http_client is None:
                client.close()

        raise DiscoveryError(
            f"Source '{source.name}' failed after {self.max_retries} attempts: {last_error}"
        ) from last_error

    def _parse_and_filter(
        self,
        response: httpx.Response,
        *,
        source: SourceConfig,
        now: datetime,
        recency_hours: int,
    ) -> list[JobPosting]:
        content_type = response.headers.get("content-type", "").lower()
        body = response.text.strip()

        raw_records: list[dict[str, Any]]
        if "xml" in content_type or body.startswith("<"):
            raw_records = _parse_rss_or_atom(body)
        else:
            raw_records = _parse_json_feed(response.json(), source, now)

        cutoff = now - timedelta(hours=recency_hours)
        postings: list[JobPosting] = []
        for raw in raw_records:
            normalized = normalize_raw_posting(raw, source=source, now=now)
            if normalized is None:
                continue
            if normalized.is_closed:
                continue
            if normalized.posted_at < cutoff:
                continue
            postings.append(normalized)
        return postings
