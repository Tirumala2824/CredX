locals {
  service_name = "job-tracker-scheduler"
  image_uri    = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.job_tracker.repository_id}/${local.service_name}:${var.image_tag}"
}

# Enable required GCP APIs
resource "google_project_service" "required" {
  for_each = toset([
    "artifactregistry.googleapis.com",
    "cloudscheduler.googleapis.com",
    "logging.googleapis.com",
    "monitoring.googleapis.com",
    "run.googleapis.com",
    "secretmanager.googleapis.com",
    "storage.googleapis.com",
  ])
  service            = each.value
  disable_on_destroy = false
}

# Artifact Registry repository for versioned container images
resource "google_artifact_registry_repository" "job_tracker" {
  location      = var.region
  repository_id = "job-tracker"
  description   = "Versioned container images for the 6-hour AI/GenAI job-tracking pipeline."
  format        = "DOCKER"

  depends_on = [google_project_service.required]
}

# Dedicated least-privilege Service Account for the Cloud Run Job runner
resource "google_service_account" "runner" {
  account_id   = "job-tracker-runner"
  display_name = "Job Tracker Serverless Runner (Least Privilege)"
}

# Dedicated least-privilege Service Account for Cloud Scheduler invocation only
resource "google_service_account" "scheduler" {
  account_id   = "job-tracker-scheduler"
  display_name = "Job Tracker Cloud Scheduler Invoker"
}

# Persistent Cloud Storage bucket for run checkpoints, canonical URL hashes, and audit logs
resource "google_storage_bucket" "ledger" {
  name                        = var.ledger_bucket_name
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"

  versioning {
    enabled = true
  }

  lifecycle_rule {
    condition {
      num_newer_versions = 30
    }
    action {
      type = "Delete"
    }
  }

  depends_on = [google_project_service.required]
}

# Least-privilege bucket-scoped IAM: runner can read/write ONLY the ledger bucket
resource "google_storage_bucket_iam_member" "runner_ledger_object_admin" {
  bucket = google_storage_bucket.ledger.name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${google_service_account.runner.email}"
}

# Secret Manager containers (secret versions populated out-of-band; never raw user passwords)
resource "google_secret_manager_secret" "sources_config" {
  secret_id = "job-tracker-authorized-sources-json"
  replication {
    auto {}
  }
  depends_on = [google_project_service.required]
}

resource "google_secret_manager_secret" "alert_webhook" {
  secret_id = "job-tracker-alert-webhook-url"
  replication {
    auto {}
  }
  depends_on = [google_project_service.required]
}

# Least-privilege per-secret IAM bindings (no project-wide secretAccessor role)
resource "google_secret_manager_secret_iam_member" "runner_sources_accessor" {
  secret_id = google_secret_manager_secret.sources_config.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.runner.email}"
}

resource "google_secret_manager_secret_iam_member" "runner_webhook_accessor" {
  secret_id = google_secret_manager_secret.alert_webhook.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.runner.email}"
}

# Serverless Cloud Run v2 Job with strict low-cost memory, CPU, timeout, and retry caps
resource "google_cloud_run_v2_job" "job_tracker" {
  name     = local.service_name
  location = var.region

  template {
    task_count = 1
    template {
      service_account = google_service_account.runner.email
      timeout         = "${var.job_timeout_seconds}s"
      max_retries     = var.job_max_retries

      containers {
        image = local.image_uri

        resources {
          limits = {
            cpu    = var.job_cpu_limit
            memory = var.job_memory_limit
          }
        }

        env {
          name  = "GCP_PROJECT_ID"
          value = var.project_id
        }
        env {
          name  = "JOB_TRACKER_LEDGER_BACKEND"
          value = "gcs"
        }
        env {
          name  = "JOB_TRACKER_GCS_BUCKET"
          value = google_storage_bucket.ledger.name
        }
        env {
          name  = "JOB_TRACKER_SPREADSHEET_ID"
          value = var.tracker_spreadsheet_id
        }
        env {
          name  = "JOB_TRACKER_SHEET_TAB_NAME"
          value = var.tracker_sheet_tab_name
        }
        env {
          name  = "JOB_TRACKER_DRIVE_FOLDER_ID"
          value = var.drive_archive_folder_id
        }
        env {
          name  = "JOB_TRACKER_TARGET_LOCATIONS"
          value = var.target_locations
        }
        env {
          name  = "JOB_TRACKER_SENIORITY_LEVELS"
          value = var.seniority_levels
        }
        env {
          name  = "JOB_TRACKER_FEB10_LWD_YEAR"
          value = tostring(var.last_working_day_feb10_year)
        }
        env {
          name  = "JOB_TRACKER_MATCHED_RESUME_NAME"
          value = var.matched_resume_name
        }
        env {
          name  = "JOB_TRACKER_RECENCY_HOURS"
          value = "24"
        }
        env {
          name  = "JOB_TRACKER_MAX_RETRIES"
          value = tostring(var.job_max_retries)
        }
        env {
          name = "JOB_TRACKER_SOURCES_JSON"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.sources_config.secret_id
              version = "latest"
            }
          }
        }
        env {
          name = "JOB_TRACKER_ALERT_WEBHOOK_URL"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.alert_webhook.secret_id
              version = "latest"
            }
          }
        }
      }
    }
  }

  depends_on = [
    google_project_service.required,
    google_secret_manager_secret_iam_member.runner_sources_accessor,
    google_secret_manager_secret_iam_member.runner_webhook_accessor,
  ]
}

# Least-privilege invoker permission: scheduler SA can ONLY invoke this Cloud Run Job
resource "google_cloud_run_v2_job_iam_member" "scheduler_invoker" {
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_job.job_tracker.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.scheduler.email}"
}

# Managed Cloud Scheduler triggering every 6 hours on exact `0 */6 * * *` cadence
resource "google_cloud_scheduler_job" "six_hour_trigger" {
  name             = "${local.service_name}-6h"
  description      = "Triggers the containerized AI/GenAI job-tracking pipeline every 6 hours."
  region           = var.region
  schedule         = var.schedule_cron
  time_zone        = var.time_zone
  attempt_deadline = "320s"

  retry_config {
    retry_count          = 3
    min_backoff_duration = "30s"
    max_backoff_duration = "300s"
    max_doublings        = 3
  }

  http_target {
    http_method = "POST"
    uri         = "https://${var.region}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${var.project_id}/jobs/${google_cloud_run_v2_job.job_tracker.name}:run"

    oauth_token {
      service_account_email = google_service_account.scheduler.email
      scope                 = "https://www.googleapis.com/auth/cloud-platform"
    }
  }

  depends_on = [
    google_cloud_run_v2_job_iam_member.scheduler_invoker,
  ]
}

# Log-based failure alert policy for unattended 6-hour runs
resource "google_monitoring_notification_channel" "email" {
  count        = var.alert_notification_email != "" ? 1 : 0
  display_name = "Job Tracker Failure Email"
  type         = "email"
  labels = {
    email_address = var.alert_notification_email
  }
  depends_on = [google_project_service.required]
}

resource "google_monitoring_alert_policy" "run_failure" {
  display_name = "Job Tracker 6-Hour Run Failure"
  combiner     = "OR"
  enabled      = true

  conditions {
    display_name = "Structured job_tracker_run_failed log emitted"
    condition_matched_log {
      filter = "resource.type=\"cloud_run_job\" AND resource.labels.job_name=\"${google_cloud_run_v2_job.job_tracker.name}\" AND severity=\"ERROR\" AND jsonPayload.event=\"job_tracker_run_failed\""
    }
  }

  alert_strategy {
    notification_rate_limit {
      period = "3600s"
    }
    auto_close = "86400s"
  }

  notification_channels = [
    for ch in google_monitoring_notification_channel.email : ch.id
  ]

  documentation {
    content   = "A scheduled 6-hour job-tracker run encountered a source or Google Workspace sync failure after retries. Inspect Cloud Run Job logs and the GCS persistent ledger audit logs."
    mime_type = "text/markdown"
  }

  depends_on = [google_project_service.required]
}
