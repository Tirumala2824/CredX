variable "project_id" {
  description = "Target Google Cloud project ID."
  type        = string
}

variable "region" {
  description = "Google Cloud region for Cloud Run Jobs, Cloud Scheduler, and Artifact Registry."
  type        = string
  default     = "asia-south1"
}

variable "image_tag" {
  description = "Versioned container image tag pushed to Artifact Registry (e.g., 0.1.0 or git SHA)."
  type        = string
  default     = "0.1.0"
}

variable "schedule_cron" {
  description = "Exact 6-hour Cloud Scheduler cron expression."
  type        = string
  default     = "0 */6 * * *"

  validation {
    condition     = var.schedule_cron == "0 */6 * * *"
    error_message = "schedule_cron must remain '0 */6 * * *' to guarantee strict six-hour cadence."
  }
}

variable "time_zone" {
  description = "IANA time zone for the Cloud Scheduler trigger."
  type        = string
  default     = "UTC"
}

variable "ledger_bucket_name" {
  description = "Globally unique Cloud Storage bucket name for persistent run checkpoints, URL hashes, and audit logs."
  type        = string
}

variable "tracker_spreadsheet_id" {
  description = "Google Spreadsheet ID of AI_GenAI_Job_Tracker_2026_Updated (shared explicitly with the runner service account)."
  type        = string
}

variable "tracker_sheet_tab_name" {
  description = "Tab name inside AI_GenAI_Job_Tracker_2026_Updated."
  type        = string
  default     = "Sheet1"
}

variable "drive_archive_folder_id" {
  description = "Google Drive folder ID designated for verbatim job description archives (shared explicitly with the runner service account)."
  type        = string
}

variable "target_locations" {
  description = "Comma-separated target locations confirmed during one-time setup."
  type        = string
}

variable "seniority_levels" {
  description = "Comma-separated target seniority levels confirmed during one-time setup."
  type        = string
}

variable "last_working_day_feb10_year" {
  description = "Confirmed 4-digit year for the February 10 last working day."
  type        = number
}

variable "matched_resume_name" {
  description = "Filename of the matched resume in Google Drive referenced alongside archived JDs."
  type        = string
}

variable "alert_notification_email" {
  description = "Optional email address for Cloud Monitoring run failure alerts."
  type        = string
  default     = ""
}

variable "job_timeout_seconds" {
  description = "Strict per-attempt execution timeout cap to keep serverless costs bounded."
  type        = number
  default     = 600
}

variable "job_memory_limit" {
  description = "Strict memory cap for the Cloud Run Job container."
  type        = string
  default     = "512Mi"
}

variable "job_cpu_limit" {
  description = "Strict CPU cap for the Cloud Run Job container."
  type        = string
  default     = "1"
}

variable "job_max_retries" {
  description = "Maximum task retries on failure."
  type        = number
  default     = 3
}
