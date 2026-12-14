#!/usr/bin/env python3
"""Container smoke test verifying all acceptance criteria inside the built Docker image."""

from __future__ import annotations

import http.server
import json
import os
import socketserver
import subprocess
import sys
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path


class _MockFeedHandler(http.server.BaseHTTPRequestHandler):
    fail_mode = False

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/fail" or self.fail_mode:
            self.send_response(503)
            self.end_headers()
            self.wfile.write(b"Upstream API failure")
            return

        now = datetime.now(UTC)
        payload = {
            "jobs": [
                {
                    "title": "Senior Agentic AI Engineer",
                    "company": "SmokeTest AI",
                    "location": "Bengaluru",
                    "url": "https://careers.smoketest.example/jobs/1?utm_source=test#frag",
                    "description": "Enterprise AI multi-agent orchestration RAG LangGraph Python FastAPI.",
                    "posted_at": (now - timedelta(hours=1)).isoformat(),
                    "employment_type": "Full-time",
                },
                {
                    "title": "Senior Agentic AI Engineer",
                    "company": "SmokeTest AI",
                    "location": "Hyderabad",
                    "url": "https://careers.smoketest.example/jobs/2",
                    "description": "Enterprise AI multi-agent orchestration RAG LangGraph Python FastAPI.",
                    "posted_at": (now - timedelta(hours=1)).isoformat(),
                    "employment_type": "Full-time",
                },
            ]
        }
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


def _run_container(
    image: str,
    env_vars: dict[str, str],
    state_dir: Path,
    extra_args: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = [
        "docker",
        "run",
        "--rm",
        "--network=host",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "-v",
        f"{state_dir}:/tmp/job_tracker_state",
    ]
    for k, v in env_vars.items():
        cmd.extend(["-e", f"{k}={v}"])
    cmd.append(image)
    if extra_args:
        cmd.extend(extra_args)
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def main() -> int:
    if len(sys.argv) != 2:
        print("Usage: smoke_container.py <image-tag>", file=sys.stderr)
        return 2
    image = sys.argv[1]

    with tempfile.TemporaryDirectory(prefix="job-tracker-smoke-") as tmp:
        state_dir = Path(tmp)
        state_dir.chmod(0o777)

        # 1. Missing criteria must halt immediately with exit code 2 and batched list
        res_missing = _run_container(image, {}, state_dir)
        assert res_missing.returncode == 2, (
            f"Expected exit code 2, got {res_missing.returncode}: {res_missing.stderr}"
        )
        missing_payload = json.loads(res_missing.stderr)
        assert missing_payload["missing_count"] == 4, missing_payload
        print("[OK] Missing criteria halted in one batch (exit code 2)")

        # Start local authorized feed server
        with socketserver.TCPServer(("127.0.0.1", 0), _MockFeedHandler) as httpd:
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()

            base_env = {
                "JOB_TRACKER_DRY_RUN": "true",
                "JOB_TRACKER_LOCAL_STATE_DIR": "/tmp/job_tracker_state",
                "JOB_TRACKER_TARGET_LOCATIONS": "Bengaluru,Hyderabad,Remote India",
                "JOB_TRACKER_SENIORITY_LEVELS": "Senior",
                "JOB_TRACKER_FEB10_LWD_YEAR": "2026",
                "JOB_TRACKER_MATCHED_RESUME_NAME": "Pitani_Durga_Prasad_AI_Engineer_2026.pdf",
                "JOB_TRACKER_RETRY_BASE_DELAY": "0.05",
                "JOB_TRACKER_SOURCES_JSON": json.dumps(
                    [
                        {
                            "name": "local-smoke-feed",
                            "kind": "job_portal",
                            "endpoint_url": f"http://127.0.0.1:{port}/jobs",
                        }
                    ]
                ),
            }

            # 2. Run 4 consecutive simulated 6-hour cycles -> 1 consolidated row on run 1, 0 duplicates on runs 2-4
            for cycle in range(1, 5):
                res = _run_container(image, base_env, state_dir)
                assert res.returncode == 0, f"Cycle {cycle} failed: {res.stderr}\n{res.stdout}"

            sheet_data = json.loads(
                (state_dir / "AI_GenAI_Job_Tracker_2026_Updated.json").read_text(encoding="utf-8")
            )
            assert len(sheet_data["rows"]) == 1, (
                f"Expected 1 consolidated row, got {len(sheet_data['rows'])}"
            )
            assert "2 cities" in sheet_data["rows"][0][5], sheet_data["rows"][0]

            checkpoints = list((state_dir / "ledger" / "checkpoints").glob("*.json"))
            assert len(checkpoints) == 4, f"Expected 4 checkpoints, got {len(checkpoints)}"

            archives = list((state_dir / "drive_archive").glob("*.txt"))
            assert len(archives) == 1, f"Expected 1 verbatim archive, got {len(archives)}"
            print("[OK] 4 consecutive runs completed with 0 duplicates and verbatim JD archive")

            # 3. Simulated upstream API failure -> retries, emits alert, leaves Sheet untouched
            fail_env = dict(base_env)
            fail_env["JOB_TRACKER_SOURCES_JSON"] = json.dumps(
                [
                    {
                        "name": "failing-feed",
                        "kind": "company_careers",
                        "endpoint_url": f"http://127.0.0.1:{port}/fail",
                    }
                ]
            )
            res_fail = _run_container(image, fail_env, state_dir)
            assert res_fail.returncode == 1, (
                f"Expected exit code 1 on failure, got {res_fail.returncode}"
            )
            assert "job_tracker_run_failed" in res_fail.stdout
            sheet_after_fail = json.loads(
                (state_dir / "AI_GenAI_Job_Tracker_2026_Updated.json").read_text(encoding="utf-8")
            )
            assert len(sheet_after_fail["rows"]) == 1, "Sheet was corrupted after failure!"
            print("[OK] Simulated API failure retried, emitted alert, and left Sheet uncorrupted")

            httpd.shutdown()

    print("All container smoke checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
