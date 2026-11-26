"""
llm_usage_service.py — REX-482 Claude spend ledger and daily budget.

Every Claude call goes through llm_service._get_anthropic(), which now
returns a MeteredAnthropic wrapper. For each request it:

  1. checks today's spend against the budget (check_budget), then
  2. after a successful response, records tokens and cost (record_usage)
     in the `llm_usage` table.

Budget rules (all amounts in US dollars, "today" = the owner's local day):
  * LLM_DAILY_BUDGET_USD (default 10): once reached, BACKGROUND calls
    (scheduler, workflows, anything outside an HTTP request) are refused.
    The owner talking to Rex keeps working.
  * LLM_DAILY_HARD_CAP_USD (default 25): once reached, EVERY call is refused
    until local midnight. This is the "a bug is looping" circuit breaker.
  * An in-app notification fires once a day at 80% of the budget, once when
    the budget is reached, and once at the hard cap.

A refused call raises LLMBudgetExceeded (a RuntimeError), which existing
callers already treat like any other LLM failure (most fall back to regex).

Costs are estimates from the price table below (the Claude API's list
prices, cached 2026-11-03), stored as integer micro-dollars so totals never
drift. The Anthropic Console stays the source of truth for the actual bill.
"""
from __future__ import annotations

import inspect
import logging
import random
from datetime import timedelta
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# $ per million tokens: (input, output, cache_read, cache_write_5m)
_PRICES: Dict[str, tuple] = {
    "claude-fable-5-2": (8.00, 40.00, 0.20, 10.00),
    "claude-opus-5-5": (4.00, 20.00, 0.20, 5.00),
    "claude-opus-5": (5.00, 25.00, 0.50, 6.25),
    "claude-opus-4-8": (5.00, 25.00, 0.50, 6.25),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50),
    "claude-sonnet-5": (2.00, 10.00, 0.20, 2.50),
    "claude-sonnet-4-6": (3.00, 15.00, 0.30, 3.75),
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
    "claude-haiku-4-5": (1.00, 5.00, 0.10, 1.25),
}
# Claude Haiku 5.5 prompts over 100K tokens are billed at the higher rate.
_HAIKU_55_LONG = (0.50, 2.50, 0.05, 0.625)
_HAIKU_55_LONG_THRESHOLD = 100_000
# Unknown model: price it like the most expensive one Rex might use, so the
# budget errs on the side of stopping early rather than late.
_UNKNOWN_PRICE = _PRICES["claude-fable-5-2"]

RETENTION_DAYS = 90
_ALERT_FRACTION = 0.8


class LLMBudgetExceeded(RuntimeError):
    """Raised instead of calling Claude when today's budget is spent."""


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

def init_llm_usage(conn=None) -> None:
    from database import get_connection
    own = conn is None
    conn = conn or get_connection()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS llm_usage (
                id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                ts                 TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                model              TEXT NOT NULL,
                caller             TEXT,
                background         INTEGER NOT NULL DEFAULT 0,
                input_tokens       INTEGER NOT NULL DEFAULT 0,
                output_tokens      INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens  INTEGER NOT NULL DEFAULT 0,
                cache_write_tokens INTEGER NOT NULL DEFAULT 0,
                cost_micros        INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_llm_usage_ts ON llm_usage(ts)")
        conn.commit()
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------------------
# Pricing
# ---------------------------------------------------------------------------

def _prices_for(model: str, prompt_tokens: int) -> tuple:
    model = (model or "").strip()
    if model == "claude-haiku-5-5" and prompt_tokens > _HAIKU_55_LONG_THRESHOLD:
        return _HAIKU_55_LONG
    if model in _PRICES:
        return _PRICES[model]
    # Tolerate dated or prefixed ids ("anthropic.claude-sonnet-5-5", "...-20260101").
    for known in sorted(_PRICES, key=len, reverse=True):
        if known in model:
            return _PRICES[known]
    return _UNKNOWN_PRICE


def cost_micros(model: str, *, input_tokens: int = 0, output_tokens: int = 0,
                cache_read_tokens: int = 0, cache_write_tokens: int = 0) -> int:
    """Estimated cost in micro-dollars (1 USD = 1,000,000)."""
    prompt = input_tokens + cache_read_tokens + cache_write_tokens
    p_in, p_out, p_read, p_write = _prices_for(model, prompt)
    # $/MTok * tokens = micro-dollars exactly (1e6 cancels out).
    total = (input_tokens * p_in + output_tokens * p_out
             + cache_read_tokens * p_read + cache_write_tokens * p_write)
    return int(round(total))


# ---------------------------------------------------------------------------
# Budget
# ---------------------------------------------------------------------------

def _limits() -> tuple:
    import config
    budget = float(getattr(config, "LLM_DAILY_BUDGET_USD", 10.0) or 0)
    hard = float(getattr(config, "LLM_DAILY_HARD_CAP_USD", 25.0) or 0)
    return budget, max(hard, budget)


def _today_window_utc() -> tuple:
    """the owner's local day as a UTC [start, end) range, matching llm_usage.ts."""
    from date_utils import local_now, local_to_utc
    start_local = local_now().replace(hour=0, minute=0, second=0, microsecond=0)
    start = local_to_utc(start_local)
    end = local_to_utc(start_local + timedelta(days=1))
    return start.strftime("%Y-%m-%d %H:%M:%S"), end.strftime("%Y-%m-%d %H:%M:%S")


def spent_today_micros() -> int:
    from database import get_connection
    start, end = _today_window_utc()
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT COALESCE(SUM(cost_micros), 0) FROM llm_usage WHERE ts >= ? AND ts < ?",
            (start, end),
        ).fetchone()
        return int(row[0] or 0)
    finally:
        conn.close()


def is_background() -> bool:
    """A call is 'background' when no HTTP request is being handled: the
    scheduler ticker, workflows, threads it starts."""
    try:
        from flask import has_request_context
        return not has_request_context()
    except Exception:
        return True


def check_budget(model: str, background: Optional[bool] = None) -> None:
    """Raise LLMBudgetExceeded if this call isn't allowed today."""
    budget, hard = _limits()
    if budget <= 0:
        return  # budget disabled
    background = is_background() if background is None else background
    spent = spent_today_micros() / 1_000_000
    if spent >= hard:
        _alert_once("hard", f"Rex has spent ${spent:.2f} on Claude today, the hard cap of ${hard:.2f}. "
                            "All Claude calls are paused until midnight. Raise LLM_DAILY_HARD_CAP_USD "
                            "in the VPS .env if this is expected.")
        raise LLMBudgetExceeded(f"Daily Claude hard cap reached (${spent:.2f} of ${hard:.2f})")
    if background and spent >= budget:
        _alert_once("budget", f"Rex has spent ${spent:.2f} on Claude today (budget ${budget:.2f}). "
                              "Background jobs are paused until midnight; talking to Rex still works.")
        raise LLMBudgetExceeded(f"Daily Claude budget reached (${spent:.2f} of ${budget:.2f}); "
                                f"background call to {model} skipped")


def _alert_once(level: str, message: str) -> None:
    """One in-app notification per level per local day. Never raises."""
    try:
        from date_utils import today_iso
        from services.preference_service import get_preference, set_preference
        key = f"llm_budget_alert:{level}:{today_iso()}"
        if get_preference(key, "") == "1":
            return
        set_preference(key, "1")
        from services import notification_service
        notification_service.notify(message, title="Rex: Claude spending", tags=["error"], force=True)
    except Exception:
        logger.exception("llm_usage: budget alert failed")


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------

def _usage_field(usage: Any, name: str) -> int:
    value = getattr(usage, name, None)
    if value is None and isinstance(usage, dict):
        value = usage.get(name)
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _caller() -> str:
    """The first frame outside the LLM plumbing, e.g. 'services.agent_service:run'."""
    skip = ("llm_usage_service", "llm_service", "/anthropic/", "contextlib")
    for frame in inspect.stack()[2:12]:
        path = frame.filename.replace("\\", "/")
        if any(s in path for s in skip):
            continue
        module = frame.frame.f_globals.get("__name__", path.rsplit("/", 1)[-1])
        return f"{module}:{frame.function}"[:120]
    return "unknown"


def record_usage(model: str, usage: Any, *, caller: Optional[str] = None,
                 background: Optional[bool] = None) -> int:
    """Store one call's tokens and estimated cost. Never raises; returns
    the cost in micro-dollars (0 if nothing could be recorded)."""
    try:
        tokens = {
            "input_tokens": _usage_field(usage, "input_tokens"),
            "output_tokens": _usage_field(usage, "output_tokens"),
            "cache_read_tokens": _usage_field(usage, "cache_read_input_tokens"),
            "cache_write_tokens": _usage_field(usage, "cache_creation_input_tokens"),
        }
        micros = cost_micros(model, **tokens)
        background = is_background() if background is None else background
        from database import get_connection
        conn = get_connection()
        try:
            conn.execute(
                """
                INSERT INTO llm_usage (model, caller, background, input_tokens, output_tokens,
                                       cache_read_tokens, cache_write_tokens, cost_micros)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (model, caller or _caller(), 1 if background else 0, tokens["input_tokens"],
                 tokens["output_tokens"], tokens["cache_read_tokens"], tokens["cache_write_tokens"], micros),
            )
            if random.random() < 0.01:
                conn.execute(
                    "DELETE FROM llm_usage WHERE ts < datetime('now', ?)", (f"-{RETENTION_DAYS} days",)
                )
            conn.commit()
        finally:
            conn.close()
        _maybe_warn()
        return micros
    except Exception:
        logger.exception("llm_usage: failed to record usage for %s", model)
        return 0


def _maybe_warn() -> None:
    budget, _ = _limits()
    if budget <= 0:
        return
    spent = spent_today_micros() / 1_000_000
    if spent >= budget * _ALERT_FRACTION:
        _alert_once("warn", f"Rex has spent ${spent:.2f} on Claude today, "
                            f"{spent / budget:.0%} of the ${budget:.2f} daily budget.")


# ---------------------------------------------------------------------------
# Reporting (Control Hub)
# ---------------------------------------------------------------------------

def usage_summary(days: int = 7) -> Dict[str, Any]:
    from database import get_connection
    from date_utils import local_now, utc_now
    budget, hard = _limits()
    start, end = _today_window_utc()
    conn = get_connection()
    try:
        def rows(sql, params):
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

        by_caller = rows(
            "SELECT caller, COUNT(*) AS calls, SUM(cost_micros) AS cost_micros FROM llm_usage "
            "WHERE ts >= ? AND ts < ? GROUP BY caller ORDER BY cost_micros DESC LIMIT 15",
            (start, end),
        )
        by_model = rows(
            "SELECT model, COUNT(*) AS calls, SUM(input_tokens) AS input_tokens, "
            "SUM(output_tokens) AS output_tokens, SUM(cache_read_tokens) AS cache_read_tokens, "
            "SUM(cost_micros) AS cost_micros FROM llm_usage WHERE ts >= ? AND ts < ? "
            "GROUP BY model ORDER BY cost_micros DESC",
            (start, end),
        )
        background_micros = conn.execute(
            "SELECT COALESCE(SUM(cost_micros), 0) FROM llm_usage WHERE ts >= ? AND ts < ? AND background = 1",
            (start, end),
        ).fetchone()[0]
        # Daily totals, grouped by the owner's local date.
        offset_hours = round((local_now() - utc_now()).total_seconds() / 3600)
        daily = rows(
            "SELECT DATE(ts, ?) AS day, COUNT(*) AS calls, SUM(cost_micros) AS cost_micros "
            "FROM llm_usage WHERE ts >= datetime('now', ?) GROUP BY day ORDER BY day",
            (f"{offset_hours:+d} hours", f"-{days} days"),
        )
    finally:
        conn.close()

    def usd(micros):
        return round((micros or 0) / 1_000_000, 4)

    spent = spent_today_micros()
    return {
        "today_usd": usd(spent),
        "today_background_usd": usd(background_micros),
        "budget_usd": budget,
        "hard_cap_usd": hard,
        "background_paused": budget > 0 and spent / 1_000_000 >= budget,
        "all_paused": budget > 0 and spent / 1_000_000 >= hard,
        "by_caller": [{**r, "cost_usd": usd(r.pop("cost_micros"))} for r in by_caller],
        "by_model": [{**r, "cost_usd": usd(r.pop("cost_micros"))} for r in by_model],
        "daily": [{**r, "cost_usd": usd(r.pop("cost_micros"))} for r in daily],
        "note": "Estimates from list prices; the Anthropic Console has the actual bill.",
    }


# ---------------------------------------------------------------------------
# The client wrapper used by llm_service._get_anthropic()
# ---------------------------------------------------------------------------

class _MeteredStream:
    """Wraps the context manager from messages.stream(...)."""

    def __init__(self, manager, model: str, background: bool, caller: str):
        self._manager = manager
        self._model = model
        self._background = background
        self._caller = caller
        self._stream = None

    def __enter__(self):
        self._stream = self._manager.__enter__()
        return self._stream

    def __exit__(self, exc_type, exc, tb):
        try:
            if self._stream is not None:
                message = self._stream.get_final_message()
                record_usage(getattr(message, "model", None) or self._model,
                             getattr(message, "usage", None),
                             caller=self._caller, background=self._background)
        except Exception:
            # Interrupted streams have no final message; the partial output
            # still costs money but can't be measured here.
            logger.debug("llm_usage: no final message to record for a stream", exc_info=True)
        return self._manager.__exit__(exc_type, exc, tb)


class _MeteredMessages:
    def __init__(self, inner):
        self._inner = inner

    def create(self, **kwargs):
        model = kwargs.get("model", "")
        background = is_background()
        check_budget(model, background)
        caller = _caller()
        response = self._inner.create(**kwargs)
        record_usage(getattr(response, "model", None) or model, getattr(response, "usage", None),
                     caller=caller, background=background)
        return response

    def stream(self, **kwargs):
        model = kwargs.get("model", "")
        background = is_background()
        check_budget(model, background)
        return _MeteredStream(self._inner.stream(**kwargs), model, background, _caller())

    def __getattr__(self, name):
        return getattr(self._inner, name)


class _MeteredBeta:
    def __init__(self, inner):
        self._inner = inner
        self.messages = _MeteredMessages(inner.messages)

    def __getattr__(self, name):
        return getattr(self._inner, name)


class MeteredAnthropic:
    """Drop-in wrapper around anthropic.Anthropic that meters and budgets
    messages.create / messages.stream / beta.messages.create."""

    def __init__(self, inner):
        self._inner = inner
        self.messages = _MeteredMessages(inner.messages)
        self.beta = _MeteredBeta(inner.beta)

    def __getattr__(self, name):
        return getattr(self._inner, name)
