from __future__ import annotations

import os

import uvicorn

from .app import create_app


def main() -> None:
    host = os.getenv("RESULTS_HOST", "0.0.0.0")
    try:
        port = int(os.getenv("RESULTS_PORT", "8100"))
    except ValueError as exc:
        raise SystemExit("RESULTS_PORT must be an integer") from exc
    uvicorn.run(create_app(), host=host, port=port, reload=False)


if __name__ == "__main__":
    main()
