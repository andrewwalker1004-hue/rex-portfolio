"""
worker.py — the rex-worker process (REX-483).

Runs the scheduler's heavy background jobs in their own process, so a slow,
CPU-bound or stuck job (pipelines, scans, backtests, browser work, big LLM
workflows) can no longer freeze the single gevent web worker that serves
every HTTP request. The web process and this one share only the SQLite
database. See rex_role.py for which jobs run where.

On the VPS it runs under systemd as rex-worker.service (deploy/rex-worker.service),
which is PartOf=rex.service: `systemctl restart rex` restarts both.

    REX_ROLE=worker .venv/bin/python worker.py

No gevent here on purpose: plain threads, like the scheduler always used.
"""
from __future__ import annotations

import logging
import os
import signal
import sys
import time
from pathlib import Path

os.environ.setdefault("REX_ROLE", "worker")

from dotenv import load_dotenv  # noqa: E402

load_dotenv(dotenv_path=Path(__file__).resolve().parent / ".env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("rex.worker")


def main() -> int:
    import rex_role
    if rex_role.get_role() != "worker":
        logger.error("worker.py needs REX_ROLE=worker (got %r); refusing to start", rex_role.get_role())
        return 2

    import database
    # Schema is idempotent (CREATE IF NOT EXISTS / guarded ALTERs). The unit
    # starts after rex.service, which has normally created it already.
    database.init_db()

    from services import scheduler
    scheduler.start()
    logger.info("rex-worker started (pid %s)", os.getpid())

    stopping = {"flag": False}

    def _stop(signum, _frame):
        logger.info("rex-worker: signal %s, stopping", signum)
        stopping["flag"] = True
        scheduler.stop()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    while not stopping["flag"]:
        time.sleep(5)
        thread = getattr(scheduler, "_THREAD", None)
        if thread is not None and not thread.is_alive() and not stopping["flag"]:
            # The ticker should never die (every job is wrapped); if it does,
            # exit non-zero so systemd restarts the worker.
            logger.error("rex-worker: scheduler thread died; exiting for systemd to restart")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
