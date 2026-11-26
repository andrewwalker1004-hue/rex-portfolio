"""
test_rex489_answer_guide.py
---------------------------
REX-489: the guided Answer Bank. Checks each answer format is validated,
answers land where auto-apply reads them (career_answers / career_profile),
re-answering updates in place, readiness gates turning on the daily batch,
and the routes work.

    python3 tests/test_rex489_answer_guide.py
"""

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import database  # noqa: E402

_TMP = tempfile.mkdtemp()
os.chdir(_TMP)
database.DB_FILE = os.path.join(_TMP, "jarvis.db")
database.init_db()

from flask import Flask  # noqa: E402

from services import career_answer_guide as g  # noqa: E402
from services import career_apply_queue, career_service  # noqa: E402


def _raises(fn, *a):
    try:
        fn(*a)
    except g.GuideError:
        return True
    return False


def _required_answers():
    return {
        "work_authorized": "Yes", "sponsorship": "No", "over_18": "Yes", "start_date": "June 2027",
        "role_type": "Both full-time roles and internships", "relocation": "Yes, anywhere in the U.S.",
        "years_experience": "None yet (student)", "degree_in_progress": "Yes",
        "salary": "$60,000 - $75,000, open to discussion", "how_heard": "Online job board",
        "github_url": "https://github.com/example-dev",
        "why_role": "I like building real systems end to end and want to learn from a strong team.",
    }


def test_every_question_is_well_formed():
    keys = set()
    for s in g.SECTIONS:
        for q in s["questions"]:
            assert q["type"] in g.TYPES, q["key"]
            assert q["key"] not in keys, q["key"]
            keys.add(q["key"])
            if q["type"] in ("choice", "dropdown"):
                assert len(q["options"]) >= 2, q["key"]
    assert set(_required_answers()) == {q["key"] for s in g.SECTIONS for q in s["questions"] if q["required"]}


def test_formats_are_validated():
    q = lambda k: g._BY_KEY[k][1]  # noqa: E731
    assert g.normalize(q("work_authorized"), "yes") == "Yes"
    assert _raises(g.normalize, q("work_authorized"), "maybe")
    assert g.normalize(q("relocation"), "yes, anywhere in the u.s.") == "Yes, anywhere in the U.S."
    assert _raises(g.normalize, q("relocation"), "Mars")
    assert g.normalize(q("start_date"), "2027-06") == "June 2027"
    assert g.normalize(q("start_date"), "june 2027") == "June 2027"
    assert _raises(g.normalize, q("start_date"), "2001-01")
    assert _raises(g.normalize, q("start_date"), "soon")
    assert g.normalize(q("gpa"), "3.50") == "3.5"
    assert _raises(g.normalize, q("gpa"), "5")
    assert _raises(g.normalize, q("github_url"), "github.com/me")
    assert _raises(g.normalize, q("why_role"), "short")
    assert _raises(g.normalize, q("salary"), "   ")


def test_answers_save_where_auto_apply_reads_them():
    g.save_answer("work_authorized", "yes")
    g.save_answer("work_authorized", "no")   # re-answer updates in place
    g.save_answer("github_url", "https://github.com/example-dev")
    rows = [a for a in career_service.list_answers() if a.get("guide_key") == "work_authorized"]
    assert len(rows) == 1 and rows[0]["answer"] == "No" and rows[0]["verified"] == 1
    assert career_service.get_profile()["profile"]["github_url"] == "https://github.com/example-dev"
    brief = career_apply_queue.applicant_brief()
    assert "Are you legally authorized to work in the United States?" in brief
    assert "GitHub: https://github.com/example-dev" in brief
    g.clear_answer("work_authorized")
    assert not [a for a in career_service.list_answers() if a.get("guide_key") == "work_authorized"]


def test_readiness_gates_the_daily_batch():
    guide = g.get_guide()
    assert guide["ready"] is False and guide["missing_required"]
    try:
        career_apply_queue.update_settings(enabled=True)
        raise AssertionError("enabling before the required questions are answered should fail")
    except ValueError as e:
        assert "required application questions" in str(e)
    for k, v in _required_answers().items():
        g.save_answer(k, v)
    guide = g.get_guide()
    assert guide["ready"] is True and guide["missing_required"] == []
    p = guide["progress"]
    assert p["required_answered"] == p["required_total"]
    assert career_apply_queue.update_settings(enabled=True)["enabled"]
    career_apply_queue.update_settings(enabled=False)


def test_routes():
    from routes.control_routes import control_bp
    app = Flask(__name__)
    app.register_blueprint(control_bp)
    c = app.test_client()
    data = c.get("/control/career/answer-guide").get_json()["data"]
    assert data["sections"][0]["questions"][0]["type"] == "yesno"
    ok = c.put("/control/career/answer-guide/travel", json={"answer": "Up to 10%"})
    assert ok.status_code == 200
    bad = c.put("/control/career/answer-guide/travel", json={"answer": "Always"})
    assert bad.status_code == 400 and "listed options" in bad.get_json()["error"]
    assert c.put("/control/career/answer-guide/nope", json={"answer": "x"}).status_code == 400
    assert c.delete("/control/career/answer-guide/travel").status_code == 200


def test_self_id_rule_uses_saved_answer():
    goal = career_apply_queue.build_goal({"title": "SWE", "company": "Acme"}, False)
    assert "use the saved answer if there is one" in goal


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
