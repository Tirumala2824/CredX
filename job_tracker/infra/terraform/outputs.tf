output "artifact_registry_image_uri" {
  description = "Full Artifact Registry image URI for pushing versioned job-tracker builds."
  value       = local.image_uri
}

output "runner_service_account_email" {
  description = "Share ONLY AI_GenAI_Job_Tracker_2026_Updated (Editor) and the designated Drive archive folder (Editor) with this email."
  value       = google_service_account.runner.email
}

output "ledger_bucket_name" {
  description = "Cloud Storage bucket storing durable run checkpoints, canonical URL hashes, and audit logs."
  value       = google_storage_bucket.ledger.name
}

output "cloud_run_job_name" {
  description = "Deployed Cloud Run v2 Job name."
  value       = google_cloud_run_v2_job.job_tracker.name
}

output "cloud_scheduler_job_name" {
  description = "Deployed Cloud Scheduler job name running on 0 */6 * * *."
  value       = google_cloud_scheduler_job.six_hour_trigger.name
}
