"""Retry result bundles that could not previously be published."""

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from src.results.publisher import retry_spool


PROJECT_ROOT = Path(__file__).resolve().parent


def main() -> int:
    load_dotenv(PROJECT_ROOT / ".env")
    service_url = os.getenv("RESULTS_SERVICE_URL", "http://localhost:8100")
    token = os.getenv("RESULTS_PUBLISH_TOKEN", "")
    if not token:
        print("RESULTS_PUBLISH_TOKEN is not configured", file=sys.stderr)
        return 2

    statuses = retry_spool(PROJECT_ROOT / "output" / "spool", service_url, token)
    if not statuses:
        print("No pending result bundles")
        return 0

    pending = 0
    for status in statuses:
        print(f"{status['bundle']}: {status['status']}")
        pending += status["status"] != "published"
    return 1 if pending else 0


if __name__ == "__main__":
    raise SystemExit(main())
