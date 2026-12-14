"""Persistent run ledger for checkpoints, canonical URL hashes, and structured audit logs."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Protocol

from job_tracker.models import AuditLogEntry, RunCheckpoint


class LedgerStore(Protocol):
    """Persistent storage interface for deduplication state and audit logs."""

    def load_known_url_hashes(self) -> set[str]: ...

    def load_known_company_role_keys(self) -> set[str]: ...

    def commit_run(
        self,
        checkpoint: RunCheckpoint,
        audit_entries: list[AuditLogEntry],
    ) -> None: ...

    def list_checkpoints(self) -> list[RunCheckpoint]: ...


class LocalFileLedgerStore:
    """Atomic local filesystem ledger for tests, container smoke checks, and local dry runs."""

    def __init__(self, state_dir: str | Path) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._index_path = self.state_dir / "ledger_index.json"
        self._checkpoints_dir = self.state_dir / "checkpoints"
        self._audit_path = self.state_dir / "audit_logs.jsonl"
        self._checkpoints_dir.mkdir(parents=True, exist_ok=True)

    def _read_index(self) -> dict[str, list[str]]:
        if not self._index_path.exists():
            return {"canonical_url_hashes": [], "company_role_keys": []}
        return json.loads(self._index_path.read_text(encoding="utf-8"))

    def load_known_url_hashes(self) -> set[str]:
        return set(self._read_index().get("canonical_url_hashes", []))

    def load_known_company_role_keys(self) -> set[str]:
        return set(self._read_index().get("company_role_keys", []))

    def commit_run(
        self,
        checkpoint: RunCheckpoint,
        audit_entries: list[AuditLogEntry],
    ) -> None:
        # 1. Write checkpoint atomically
        cp_path = self._checkpoints_dir / f"{checkpoint.run_id}.json"
        tmp_cp = cp_path.with_suffix(".json.tmp")
        tmp_cp.write_text(checkpoint.model_dump_json(indent=2), encoding="utf-8")
        os.replace(tmp_cp, cp_path)

        # 2. Update deduplication index atomically
        index = self._read_index()
        merged_hashes = sorted(
            set(index.get("canonical_url_hashes", [])) | set(checkpoint.canonical_url_hashes)
        )
        merged_keys = sorted(
            set(index.get("company_role_keys", [])) | set(checkpoint.company_role_keys)
        )
        tmp_idx = self._index_path.with_suffix(".json.tmp")
        tmp_idx.write_text(
            json.dumps(
                {
                    "canonical_url_hashes": merged_hashes,
                    "company_role_keys": merged_keys,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        os.replace(tmp_idx, self._index_path)

        # 3. Append structured JSONL audit log entries
        if audit_entries:
            with self._audit_path.open("a", encoding="utf-8") as fh:
                for entry in audit_entries:
                    fh.write(entry.model_dump_json() + "\n")

    def list_checkpoints(self) -> list[RunCheckpoint]:
        checkpoints: list[RunCheckpoint] = []
        for path in sorted(self._checkpoints_dir.glob("*.json")):
            checkpoints.append(RunCheckpoint.model_validate_json(path.read_text(encoding="utf-8")))
        return checkpoints


class GCSLedgerStore:
    """Google Cloud Storage persistent ledger using service-account IAM authentication."""

    def __init__(self, bucket_name: str, prefix: str = "job-tracker") -> None:
        if not bucket_name.strip():
            raise ValueError("gcs_bucket must be configured when ledger_backend='gcs'.")
        from google.cloud import storage

        self._client = storage.Client()
        self._bucket = self._client.bucket(bucket_name.strip())
        self._prefix = prefix.strip("/")

    def _blob_name(self, relative: str) -> str:
        return f"{self._prefix}/{relative}" if self._prefix else relative

    def _read_index(self) -> dict[str, list[str]]:
        blob = self._bucket.blob(self._blob_name("ledger_index.json"))
        if not blob.exists():
            return {"canonical_url_hashes": [], "company_role_keys": []}
        return json.loads(blob.download_as_text(encoding="utf-8"))

    def load_known_url_hashes(self) -> set[str]:
        return set(self._read_index().get("canonical_url_hashes", []))

    def load_known_company_role_keys(self) -> set[str]:
        return set(self._read_index().get("company_role_keys", []))

    def commit_run(
        self,
        checkpoint: RunCheckpoint,
        audit_entries: list[AuditLogEntry],
    ) -> None:
        cp_blob = self._bucket.blob(self._blob_name(f"checkpoints/{checkpoint.run_id}.json"))
        cp_blob.upload_from_string(
            checkpoint.model_dump_json(indent=2),
            content_type="application/json",
        )

        index = self._read_index()
        merged_hashes = sorted(
            set(index.get("canonical_url_hashes", [])) | set(checkpoint.canonical_url_hashes)
        )
        merged_keys = sorted(
            set(index.get("company_role_keys", [])) | set(checkpoint.company_role_keys)
        )
        idx_blob = self._bucket.blob(self._blob_name("ledger_index.json"))
        idx_blob.upload_from_string(
            json.dumps(
                {
                    "canonical_url_hashes": merged_hashes,
                    "company_role_keys": merged_keys,
                },
                indent=2,
            ),
            content_type="application/json",
        )

        if audit_entries:
            audit_blob = self._bucket.blob(self._blob_name(f"audit_logs/{checkpoint.run_id}.jsonl"))
            payload = "\n".join(entry.model_dump_json() for entry in audit_entries) + "\n"
            audit_blob.upload_from_string(payload, content_type="application/x-ndjson")

    def list_checkpoints(self) -> list[RunCheckpoint]:
        prefix = self._blob_name("checkpoints/")
        checkpoints: list[RunCheckpoint] = []
        for blob in self._client.list_blobs(self._bucket, prefix=prefix):
            if blob.name.endswith(".json"):
                checkpoints.append(
                    RunCheckpoint.model_validate_json(blob.download_as_text(encoding="utf-8"))
                )
        return sorted(checkpoints, key=lambda cp: cp.started_at)
