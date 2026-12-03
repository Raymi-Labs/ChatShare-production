"""Entrypoint: python -m mirror.serve"""
from __future__ import annotations

import logging
import os

import uvicorn

from .accesslog import SafeAccessLog
from .app import create_app
from .config import load_settings
from .pool import Pool
from .accounts import registry_for

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")


def main() -> None:
    settings = load_settings()
    app = create_app(Pool(settings, registry_for(settings)))
    # Single worker is not a tuning choice: a credential jar is process-local and
    # is written to by upstream's own `Set-Cookie`, so a second worker would
    # present a second, divergent session — and with several accounts, two copies
    # of each jar, each learning different cookies.
    uvicorn.run(
        SafeAccessLog(app),
        host=os.environ.get("MIRROR_HOST", "127.0.0.1"),
        port=int(os.environ.get("MIRROR_PORT", "8080")),
        log_level="info", access_log=False,
        workers=1,
    )


if __name__ == "__main__":
    main()
