"""
test_rex482_llm_spend.py
------------------------
REX-482: every Claude call is recorded in llm_usage with an estimated cost,
and a daily budget stops runaway spending:
  * at LLM_DAILY_BUDGET_USD, background calls are refused, the owner's still work
  * at LLM_DAILY_HARD_CAP_USD, every call is refused
No real API calls: a fake Anthropic client stands in.

    python3 tests/test_rex482_llm_spend.py
"""

import os
import sys
import tempfile
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import database  # noqa: E402

_TMP = tempfile.mkdtemp()
os.chdir(_TMP)
database.DB_FILE = os.path.join(_TMP, "jarvis.db")
database.init_db()

import config  # noqa: E402
from services import llm_usage_service as lu  # noqa: E402


def _usage(i=1000, o=500, cr=0, cw=0):
    return SimpleNamespace(input_tokens=i, output_tokens=o,
                           cache_read_input_tokens=cr, cache_creation_input_tokens=cw)


class _FakeMessages:
    def __init__(self):
        self.calls = 0

    def create(self, **kw):
        self.calls += 1
        return SimpleNamespace(model=kw["model"], usage=_usage(), content=[])

    def stream(self, **kw):
        outer = self

        class _Mgr:
            def __enter__(self_inner):
                outer.calls += 1
                return SimpleNamespace(
                    text_stream=iter(["hi"]),
                    get_final_message=lambda: SimpleNamespace(model=kw["model"], usage=_usage(o=100)),
                )

            def __exit__(self_inner, *a):
                return False

        return _Mgr()


class _FakeClient:
    def __init__(self):
        self.messages = _FakeMessages()
        self.beta = SimpleNamespace(messages=_FakeMessages())
        self.api_key = "not-a-real-key"


def _clear():
    conn = database.get_connection()
    try:
        conn.execute("DELETE FROM llm_usage")
        conn.execute("DELETE FROM memory WHERE key LIKE 'pref_llm_budget_alert:%'")
        conn.commit()
    finally:
        conn.close()


def _spend(dollars, background=True):
    """Insert a fake usage row worth `dollars`."""
    conn = database.get_connection()
    try:
        conn.execute(
            "INSERT INTO llm_usage (model, caller, background, cost_micros) VALUES ('x', 'test', ?, ?)",
            (1 if background else 0, int(dollars * 1_000_000)),
        )
        conn.commit()
    finally:
        conn.close()


def _limits(budget=10.0, hard=25.0):
    return mock.patch.multiple(config, LLM_DAILY_BUDGET_USD=budget, LLM_DAILY_HARD_CAP_USD=hard)


def _quiet_notify():
    return mock.patch("services.notification_service.notify", return_value=True)


# ---- pricing ----------------------------------------------------------------

def test_cost_matches_list_prices():
    # Opus 5.5: $4 in / $20 out per MTok -> 1M in + 1M out = $24
    assert lu.cost_micros("claude-opus-5-5", input_tokens=1_000_000, output_tokens=1_000_000) == 24_000_000
    # Sonnet 5.5 cache read $0.10/MTok
    assert lu.cost_micros("claude-sonnet-5-5", cache_read_tokens=1_000_000) == 100_000
    # Haiku 5.5: $0.10 in, and the long-prompt rate past 100K tokens
    assert lu.cost_micros("claude-haiku-5-5", input_tokens=50_000) == 5_000
    assert lu.cost_micros("claude-haiku-5-5", input_tokens=200_000) == 100_000


def test_unknown_model_priced_high_not_free():
    assert lu.cost_micros("claude-something-new", input_tokens=1_000_000) >= 8_000_000


def test_prefixed_model_ids_resolve():
    assert lu.cost_micros("anthropic.claude-sonnet-5-5", input_tokens=1_000_000) == 2_000_000


# ---- metering wrapper ---------------------------------------------------------

def test_create_records_usage_and_caller():
    _clear()
    client = lu.MeteredAnthropic(_FakeClient())
    with _limits(), _quiet_notify():
        client.messages.create(model="claude-sonnet-5-5", max_tokens=10, messages=[])
    conn = database.get_connection()
    try:
        row = dict(conn.execute("SELECT * FROM llm_usage").fetchone())
    finally:
        conn.close()
    assert row["model"] == "claude-sonnet-5-5"
    assert row["input_tokens"] == 1000 and row["output_tokens"] == 500
    assert row["cost_micros"] == lu.cost_micros("claude-sonnet-5-5", input_tokens=1000, output_tokens=500)
    assert row["caller"].endswith(":test_create_records_usage_and_caller")
    assert row["background"] == 1  # no Flask request in a test


def test_stream_and_beta_are_metered():
    _clear()
    client = lu.MeteredAnthropic(_FakeClient())
    with _limits(), _quiet_notify():
        with client.messages.stream(model="claude-haiku-5-5", max_tokens=10, messages=[]) as s:
            list(s.text_stream)
        client.beta.messages.create(model="claude-opus-5-5", max_tokens=10, messages=[])
    conn = database.get_connection()
    try:
        models = sorted(r[0] for r in conn.execute("SELECT model FROM llm_usage").fetchall())
    finally:
        conn.close()
    assert models == ["claude-haiku-5-5", "claude-opus-5-5"]


def test_other_attributes_pass_through():
    client = lu.MeteredAnthropic(_FakeClient())
    assert client.api_key == "not-a-real-key"


# ---- budget -------------------------------------------------------------------

def test_background_blocked_at_budget_but_interactive_allowed():
    _clear()
    _spend(10.50)
    fake = _FakeClient()
    client = lu.MeteredAnthropic(fake)
    with _limits(), _quiet_notify() as notify:
        try:
            client.messages.create(model="claude-sonnet-5-5", max_tokens=10, messages=[])
            raise AssertionError("background call should have been refused")
        except lu.LLMBudgetExceeded:
            pass
        assert fake.messages.calls == 0, "refused call must not reach the API"
        with mock.patch.object(lu, "is_background", return_value=False):
            client.messages.create(model="claude-sonnet-5-5", max_tokens=10, messages=[])
        assert fake.messages.calls == 1
        assert any("Background jobs are paused" in c.args[0] for c in notify.call_args_list)


def test_hard_cap_blocks_everything():
    _clear()
    _spend(25.00, background=False)
    client = lu.MeteredAnthropic(_FakeClient())
    with _limits(), _quiet_notify(), mock.patch.object(lu, "is_background", return_value=False):
        try:
            client.messages.create(model="claude-sonnet-5-5", max_tokens=10, messages=[])
            raise AssertionError("hard cap should block interactive calls too")
        except lu.LLMBudgetExceeded:
            pass


def test_alerts_fire_once_per_day():
    _clear()
    _spend(9.00)  # 90% of $10
    client = lu.MeteredAnthropic(_FakeClient())
    with _limits(), _quiet_notify() as notify:
        for _ in range(3):
            client.messages.create(model="claude-haiku-5-5", max_tokens=10, messages=[])
        warns = [c for c in notify.call_args_list if "daily budget" in c.args[0]]
        assert len(warns) == 1


def test_zero_budget_disables_checks():
    _clear()
    _spend(1000)
    client = lu.MeteredAnthropic(_FakeClient())
    with _limits(budget=0, hard=0), _quiet_notify():
        client.messages.create(model="claude-haiku-5-5", max_tokens=10, messages=[])


def test_yesterday_does_not_count():
    _clear()
    conn = database.get_connection()
    try:
        conn.execute(
            "INSERT INTO llm_usage (ts, model, cost_micros) VALUES (datetime('now', '-2 days'), 'x', 50000000)"
        )
        conn.commit()
    finally:
        conn.close()
    assert lu.spent_today_micros() == 0


def test_recording_failure_never_breaks_the_call():
    _clear()
    client = lu.MeteredAnthropic(_FakeClient())
    with _limits(), _quiet_notify(), mock.patch.object(lu, "cost_micros", side_effect=ValueError("boom")):
        resp = client.messages.create(model="claude-haiku-5-5", max_tokens=10, messages=[])
    assert resp.model == "claude-haiku-5-5"


# ---- endpoint -----------------------------------------------------------------

def test_usage_endpoint():
    _clear()
    _spend(1.25)
    from flask import Flask
    from routes.control_routes import control_bp
    app = Flask(__name__)
    app.register_blueprint(control_bp)
    with _limits():
        resp = app.test_client().get("/control/llm/usage")
    assert resp.status_code == 200
    data = resp.get_json()["data"]
    assert data["today_usd"] == 1.25
    assert data["budget_usd"] == 10.0 and data["background_paused"] is False
    assert data["daily"] and data["by_caller"]


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
