"""Contract tests for Terraform serverless infrastructure and container packaging."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TF_DIR = ROOT / "infra" / "terraform"


def test_terraform_enforces_exact_six_hour_cron_and_low_cost_caps() -> None:
    variables_tf = (TF_DIR / "variables.tf").read_text(encoding="utf-8")
    main_tf = (TF_DIR / "main.tf").read_text(encoding="utf-8")

    # Exact 6-hour schedule enforced
    assert 'default     = "0 */6 * * *"' in variables_tf
    assert 'var.schedule_cron == "0 */6 * * *"' in variables_tf
    assert 'resource "google_cloud_scheduler_job" "six_hour_trigger"' in main_tf
    assert "schedule         = var.schedule_cron" in main_tf

    # Serverless Cloud Run v2 Job with strict timeout, memory, CPU, and retry caps
    assert 'resource "google_cloud_run_v2_job" "job_tracker"' in main_tf
    assert "memory = var.job_memory_limit" in main_tf
    assert "cpu    = var.job_cpu_limit" in main_tf
    assert "max_retries     = var.job_max_retries" in main_tf
    assert 'default     = "512Mi"' in variables_tf
    assert "default     = 600" in variables_tf


def test_terraform_enforces_least_privilege_iam_and_secret_manager_bindings() -> None:
    main_tf = (TF_DIR / "main.tf").read_text(encoding="utf-8")

    # Separate runner and scheduler service accounts
    assert 'resource "google_service_account" "runner"' in main_tf
    assert 'resource "google_service_account" "scheduler"' in main_tf

    # Bucket-scoped IAM (not project-wide storage admin)
    assert 'resource "google_storage_bucket_iam_member" "runner_ledger_object_admin"' in main_tf
    assert 'role   = "roles/storage.objectUser"' in main_tf

    # Per-secret IAM bindings (not project-wide secretAccessor)
    assert 'resource "google_secret_manager_secret_iam_member" "runner_sources_accessor"' in main_tf
    assert 'resource "google_secret_manager_secret_iam_member" "runner_webhook_accessor"' in main_tf
    assert "google_project_iam" not in main_tf

    # Log-based failure alert policy
    assert 'resource "google_monitoring_alert_policy" "run_failure"' in main_tf
    assert "job_tracker_run_failed" in main_tf


def test_dockerfile_is_versioned_and_runs_as_non_root() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "ARG APP_VERSION=" in dockerfile
    assert "org.opencontainers.image.version" in dockerfile
    assert "USER jobtracker" in dockerfile
    assert 'ENTRYPOINT ["python", "-m", "job_tracker"]' in dockerfile
