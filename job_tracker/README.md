# Serverless Cloud Scheduler for Job Tracking

Containerized Python pipeline and Google Cloud Platform serverless infrastructure (Cloud Scheduler + Cloud Run Jobs + Cloud Storage persistent ledger + Secret Manager + least-privilege IAM) for unattended six-hour AI/GenAI job discovery, deduplication, fit scoring, and Google Workspace sync.

## Architecture

```text
Cloud Scheduler (0 */6 * * *, UTC)
        │  OAuth2 (job-tracker-scheduler SA, roles/run.invoker only)
        ▼
Cloud Run v2 Job (job-tracker-scheduler, 512Mi / 1 vCPU / 600s timeout / max 3 retries)
        │  Runs as job-tracker-runner SA (least-privilege)
        ├──► Secret Manager (per-secret secretAccessor only: authorized sources + alert webhook)
        ├──► Authorized Job Sources (JSON/RSS/Atom feeds, 24h window, exponential backoff, no CAPTCHA bypass)
        ├──► Persistent GCS Ledger (checkpoints, canonical URL SHA-256 hashes, JSONL audit logs)
        ├──► Google Drive Archive Folder (verbatim JD text + matched resume reference)
        └──► Google Sheets (AI_GenAI_Job_Tracker_2026_Updated, schema-preserving atomic append)
                │
                └──► Approval-Gated Ranked Digest (no applications/outreach sent without explicit user approval)
```

## Guardrails & Compliance

- **Single-batch startup validation:** Validates `target_locations`, `seniority_levels`, `last_working_day_feb10_year`, and `matched_resume_name` before any network call. Missing criteria halt immediately with exit code `2` and emit all missing items in one batch.
- **Untrusted data boundary:** All fetched job text and metadata are sanitized (HTML/scripts/control/zero-width chars stripped) and scanned for prompt-injection signals before scoring or logging. Verbatim text is preserved only inside delimited archive files.
- **Access controls:** Never bypasses CAPTCHAs, never stores or transmits raw user passwords, and never scrapes LinkedIn people-search pages (referral search links are generated purely as manual URLs in the digest).
- **Least-privilege IAM:** The runner service account receives bucket-scoped `roles/storage.objectUser` on the ledger bucket and per-secret `roles/secretmanager.secretAccessor`. Share **only** `AI_GenAI_Job_Tracker_2026_Updated` and the designated Google Drive archive folder with `runner_service_account_email`.
- **Explicit user approval gate:** Submitting applications, sending outreach messages, overwriting resumes, or changing account settings are blocked by `ApprovalGuard` unless explicit user approval is supplied.

## One-Time Cloud Setup

1. Copy and fill in Terraform variables:
   ```bash
   cd job_tracker/infra/terraform
   cp terraform.tfvars.example terraform.tfvars
   ```
2. Provision Artifact Registry, Cloud Storage ledger, Secret Manager shells, IAM, Cloud Run Job, Cloud Scheduler (`0 */6 * * *`), and Cloud Monitoring alert policy:
   ```bash
   terraform init
   terraform apply
   ```
3. Populate Secret Manager versions (never commit secrets or raw passwords):
   ```bash
   gcloud secrets versions add job-tracker-authorized-sources-json --data-file=sources.json
   printf '%s' 'https://your-alert-webhook.example/hook' | gcloud secrets versions add job-tracker-alert-webhook-url --data-file=-
   ```
4. Share **only** `AI_GenAI_Job_Tracker_2026_Updated` (Editor) and the designated Drive archive folder (Editor) with the `runner_service_account_email` printed by `terraform output`.
5. Build and push the versioned container image:
   ```bash
   cd job_tracker
   docker build --build-arg APP_VERSION=0.1.0 -t "$(terraform -chdir=infra/terraform output -raw artifact_registry_image_uri)" .
   docker push "$(terraform -chdir=infra/terraform output -raw artifact_registry_image_uri)"
   ```

## Local Development & Testing

```bash
cd job_tracker
pytest -q
ruff check src tests scripts
ruff format --check src tests scripts
```

Container smoke test (validates missing-criteria halt, 4 consecutive 6-hour runs with zero duplicates, verbatim archiving, and simulated API failure retry + alert):

```bash
docker build -t job-tracker-scheduler:local job_tracker
python3 job_tracker/scripts/smoke_container.py job-tracker-scheduler:local
```
