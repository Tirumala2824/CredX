"""Structured Cloud Logging JSON logger and failure alert dispatcher."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from typing import Any

import httpx

from job_tracker.models import AuditLogEntry


class StructuredLogger:
    """Emits Cloud Logging-compatible JSON lines to stdout and buffers audit entries."""

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        self.entries: list[AuditLogEntry] = []

    def emit(
        self,
        *,
        severity: str,
        event: str,
        message: str,
        metadata: dict[str, Any] | None = None,
    ) -> AuditLogEntry:
        entry = AuditLogEntry(
            timestamp=datetime.now(UTC),
            run_id=self.run_id,
            severity=severity.upper(),
            event=event,
            message=message,
            metadata=metadata or {},
        )
        self.entries.append(entry)
        payload = {
            "severity": entry.severity,
            "timestamp": entry.timestamp.isoformat(),
            "run_id": entry.run_id,
            "event": entry.event,
            "message": entry.message,
            "metadata": entry.metadata,
        }
        sys.stdout.write(json.dumps(payload, sort_keys=True) + "\n")
        sys.stdout.flush()
        return entry


class AlertDispatcher:
    """Emits structured failure alerts to Cloud Logging and an optional webhook."""

    def __init__(
        self,
        logger: StructuredLogger,
        webhook_url: str = "",
        http_client: httpx.Client | None = None,
    ) -> None:
        self.logger = logger
        self.webhook_url = webhook_url.strip()
        self._http_client = http_client
        self.sent_alerts: list[dict[str, Any]] = []

    def send_failure_alert(
        self,
        *,
        title: str,
        details: str,
        failed_sources: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        alert_payload: dict[str, Any] = {
            "alert_type": "job_tracker_failure",
            "run_id": self.logger.run_id,
            "timestamp": datetime.now(UTC).isoformat(),
            "title": title,
            "details": details,
            "failed_sources": failed_sources or [],
            "metadata": metadata or {},
        }
        self.sent_alerts.append(alert_payload)
        self.logger.emit(
            severity="ERROR",
            event="job_tracker_run_failed",
            message=f"{title}: {details}",
            metadata=alert_payload,
        )

        if self.webhook_url:
            client = self._http_client or httpx.Client(timeout=10.0)
            try:
                client.post(self.webhook_url, json=alert_payload)
            except Exception as exc:  # noqa: BLE001
                self.logger.emit(
                    severity="WARNING",
                    event="alert_webhook_delivery_failed",
                    message=f"Failed to deliver alert webhook: {exc}",
                )
            finally:
                if self._http_client is None:
                    client.close()

        return alert_payload
