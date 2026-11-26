"""
rex_role.py — which half of Rex this process is (REX-483).

On the VPS Rex runs as two processes:
  * web    — gunicorn (rex.service): HTTP routes, plus a light ticker for the
             few background jobs that share in-memory state with routes
             (phone calls, career auto-apply, the task sweep, health checks).
  * worker — worker.py (rex-worker.service): the scheduler's heavy jobs
             (workflows, briefs, pipelines, scans, Gmail, backtests...), so a
             slow or CPU-bound job can't freeze the web process.
Locally, and anywhere REX_ROLE is unset, the role is "all": one process does
everything, exactly as before the split.
"""
import os

ROLES = ("all", "web", "worker")


def get_role() -> str:
    role = (os.getenv("REX_ROLE") or "all").strip().lower()
    return role if role in ROLES else "all"


def runs_web_jobs() -> bool:
    return get_role() in ("all", "web")


def runs_worker_jobs() -> bool:
    return get_role() in ("all", "worker")
