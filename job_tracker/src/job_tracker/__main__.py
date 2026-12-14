"""Allow `python -m job_tracker` execution."""

from job_tracker.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
