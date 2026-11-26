"""
heartbeat_service.py — REX-480 external dead-man's switch.

Rex's notifications are in-app only (REX-373) and health_service runs inside
Rex, so when the backend crashes or the single gevent worker freezes, nothing
tells the owner. This fixes that with an outside watcher:

  * Every HEARTBEAT_INTERVAL_SECONDS the scheduler ticker calls maybe_ping().
  * maybe_ping() checks the database answers, then GETs HEALTHCHECK_PING_URL
    (or <url>/fail if the database check failed).
  * The outside service (e.g. healthchecks.io, free) expects a ping every few
    minutes and emails/pushes the owner when they stop or a /fail arrives.

Because the ping comes from the ticker, it stops if the process dies, the
worker hangs, or the ticker thread dies: all three were silent before.

REX-483: on the VPS the ping comes from rex-worker. Before pinging it also
checks the web process answers on 127.0.0.1:5000 (any HTTP status counts:
/health answers 401 when healthy), and reports /fail if it doesn't, so one
check covers both processes.

Setup (by hand, once):
  1. Create a check at https://healthchecks.io (Period 5 min, Grace 10 min)
     and turn on an email or phone integration there.
  2. Add HEALTHCHECK_PING_URL=https://hc-ping.com/<uuid> to the VPS .env.
  3. Restart Rex. With no URL set this module does nothing.
"""
from __future__ import annotations

import logging
import time

import requests

logger = logging.getLogger(__name__)

HEARTBEAT_INTERVAL_SECONDS = 300
_PING_TIMEOUT_SECONDS = 10

_last_ping_at = 0.0


def _ping_url() -> str:
    try:
        import config
        return (getattr(config, "HEALTHCHECK_PING_URL", "") or "").strip()
    except Exception:
        return ""


def _database_ok() -> bool:
    """A quick read with its own short timeout, so a stuck write lock shows
    up as a failure instead of hanging the ticker for 30 seconds."""
    import sqlite3

    import database
    conn = None
    try:
        conn = sqlite3.connect(database.DB_FILE, timeout=5)
        conn.execute("SELECT 1").fetchone()
        return True
    except Exception:
        logger.exception("heartbeat: database check failed")
        return False
    finally:
        if conn is not None:
            conn.close()


def _web_ok() -> bool:
    """Only checked in the worker process: does gunicorn answer at all?"""
    import os

    import rex_role
    if rex_role.get_role() != "worker":
        return True
    url = os.getenv("REX_WEB_HEALTH_URL", "http://127.0.0.1:5000/health")
    try:
        requests.get(url, timeout=_PING_TIMEOUT_SECONDS)
        return True
    except Exception:
        logger.warning("heartbeat: web process didn't answer at %s", url)
        return False


def maybe_ping(now: float | None = None) -> bool:
    """Ping the outside monitor if the interval has passed. Never raises
    (it runs inside the scheduler ticker). Returns True if a ping was sent."""
    global _last_ping_at
    url = _ping_url()
    if not url:
        return False
    now = time.time() if now is None else now
    if now - _last_ping_at < HEARTBEAT_INTERVAL_SECONDS:
        return False
    _last_ping_at = now
    try:
        if not url.startswith("https://"):
            logger.warning("heartbeat: HEALTHCHECK_PING_URL must be https, not pinging")
            return False
        healthy = _database_ok() and _web_ok()
        target = url if healthy else url.rstrip("/") + "/fail"
        requests.get(target, timeout=_PING_TIMEOUT_SECONDS)
        return True
    except Exception:
        # The monitor alerts on the *missing* ping, so a network blip here
        # needs no handling beyond a log line.
        logger.warning("heartbeat: ping failed", exc_info=True)
        return False
