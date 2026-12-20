"""v2: Chemistry, marks report, quick add, answer checking, weak-spot mini-mock, schema upgrade."""
import json
import os
import re
import tempfile
from datetime import timedelta

_tmp = tempfile.mkdtemp()
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_tmp}/v2.db")
os.environ.setdefault("AI_MODE", "mock")
os.environ.setdefault("SECRET_KEY", "test-secret")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app import ai, report, scheduler  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import Base, SessionLocal, add_missing_columns, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Mistake, MockSession, Review, Test, Topic  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


@pytest.fixture()
def client():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    with TestClient(app) as c:
        yield c


def csrf(client, path):
    return re.search(r'name="csrf" value="([^"]+)"', client.get(path).text).group(1)


def signup(client, email="a@example.com"):
    r = client.post("/signup", data={"csrf": csrf(client, "/signup"), "name": "Asha", "email": email,
                                      "password": "password123", "age_group": "adult", "agree": "1"})
    assert r.status_code in (200, 303)


def upload(client):
    return client.post("/upload", data={"csrf": csrf(client, "/upload"), "title": "Mock 1"},
                       files=[("files", ("r.png", PNG, "image/png"))])


# ------------------------------------------------------------------ Chemistry
def test_chemistry_is_analysed_and_in_the_notebook(client):
    signup(client)
    r = upload(client)
    assert "Electron gain enthalpy of halogens" in r.text and "not analysed" not in r.text
    db = SessionLocal()
    assert {t.subject for t in db.query(Topic)} == {"Physics", "Chemistry", "Biology"}
    chem = db.query(Topic).filter_by(subject="Chemistry").first()
    assert chem.chapter == "Classification of Elements and Periodicity"
    db.close()
    month = scheduler.today_local().strftime("%Y-%m")
    pdf = client.get(f"/notebook/{month}.pdf")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    assert {"Physics", "Chemistry", "Biology"} <= set(ai.ANALYZE_TOOL["input_schema"]["properties"]["mistakes"]["items"]["properties"]["subject"]["enum"])


# ------------------------------------------------------------------ marks report
def test_marks_lost_maths():
    wrong, skipped = Mistake(skipped=False, cause="guess"), Mistake(skipped=True, cause="time_pressure")
    assert report.marks_lost(wrong) == 5 and report.marks_lost(skipped) == 4


def test_report_totals_and_quick_adds_excluded(client):
    signup(client)
    upload(client)  # mock test: 6 wrong + 1 skipped = 6*5 + 4
    page = client.get(f"/tests/1")
    assert "About 34 marks" in page.text and "6 marks" in page.text  # 6 marks penalty text appears in the summary
    rep = client.get("/report")
    assert rep.status_code == 200 and "34" in rep.text and "1 test" in rep.text
    # a quick add must not change exam-mark totals
    client.post("/quick", data={"csrf": csrf(client, "/quick"), "question_text": "What is the shape of SF6 molecule?"})
    db = SessionLocal()
    assert report.overall(db, 1)["total"] == 34
    db.close()
    assert "34" in client.get("/today").text


def test_report_empty_state(client):
    signup(client)
    assert "Nothing to show yet" in client.get("/report").text


# ------------------------------------------------------------------ quick add
def test_quick_add_text_and_photo(client):
    signup(client)
    r = client.post("/quick", data={"csrf": csrf(client, "/quick"), "question_text": "Hybridisation of carbon in ethene?",
                                     "note": "I picked sp3"})
    assert r.status_code == 200 and "Hybridisation in alkenes" in r.text and "Where your marks went" not in r.text
    r = client.post("/quick", data={"csrf": csrf(client, "/quick")}, files=[("files", ("q.png", PNG, "image/png"))])
    assert r.status_code == 200
    db = SessionLocal()
    quicks = db.query(Test).filter_by(kind="quick").all()
    assert len(quicks) == 2
    topic = db.query(Topic).filter_by(subject="Chemistry").one()  # second add is the same concept
    assert topic.repeat_count == 1
    assert db.query(Review).filter_by(topic_id=topic.id, status="pending").count() == 4
    db.close()
    assert "Quick add" in client.get("/tests").text


def test_quick_add_validation_and_limit(client, monkeypatch):
    signup(client)
    t = csrf(client, "/quick")
    assert client.post("/quick", data={"csrf": t}).status_code == 400
    assert client.post("/quick", data={"csrf": t, "question_text": "short"}).status_code == 400
    bad = client.post("/quick", data={"csrf": t}, files=[("files", ("x.pdf", b"%PDF-1.4 hi", "application/pdf"))])
    assert bad.status_code == 400 and "not a PNG" in bad.text
    three = [("files", (f"{i}.png", PNG, "image/png")) for i in range(3)]
    assert client.post("/quick", data={"csrf": t}, files=three).status_code == 400
    assert client.post("/quick", data={"csrf": "nope", "question_text": "A real question about atoms?"}).status_code in (400, 403)
    monkeypatch.setattr(settings, "quick_per_day", 1)
    assert client.post("/quick", data={"csrf": t, "question_text": "A real question about atoms?"}).status_code == 200
    assert "Daily limit" in client.post("/quick", data={"csrf": t, "question_text": "Another real question?"}).text


def test_quick_add_does_not_use_the_test_upload_allowance(client, monkeypatch):
    signup(client)
    monkeypatch.setattr(settings, "uploads_per_day", 1)
    client.post("/quick", data={"csrf": csrf(client, "/quick"), "question_text": "A real question about atoms?"})
    assert upload(client).status_code == 200  # still allowed one full test


# ------------------------------------------------------------------ answer checking
def _cand(i, ans=0):
    return {"q": f"Question {i}?", "options": [f"a{i}", f"b{i}", f"c{i}", f"d{i}"], "answer": ans, "explanation": "because"}


def test_apply_verdicts():
    qs = [_cand(0, 1), _cand(1, 2), _cand(2, 3), _cand(3, 0)]
    raw = {"answers": [{"id": 0, "answer": 1, "sure": True}, {"id": 1, "answer": 0, "sure": True},
                       {"id": 2, "answer": 3, "sure": False}]}  # id 3 missing
    assert ai._apply_verdicts(qs, raw) == [True, False, False, False]
    assert ai._apply_verdicts(qs, {"answers": []}) is None


@pytest.fixture
def live(monkeypatch):
    monkeypatch.setattr(settings, "ai_mode", "")


def _pack_raw(n=5):
    return {"key_points": ["k"], "formulas": [], "tip": "t", "questions": [_cand(i) for i in range(n)]}


TOPIC = {"subject": "Physics", "chapter": "Optics", "concept": "Lens formula"}


def test_pack_keeps_only_questions_the_checker_agrees_with(live, monkeypatch):
    def fake(system, content, tool, max_tokens):
        if tool["name"] == "record_pack":
            return _pack_raw()
        return {"answers": [{"id": i, "answer": 0 if i not in (1, 3) else 2, "sure": True} for i in range(5)]}

    monkeypatch.setattr(ai, "_run_tool", fake)
    pack = ai.make_pack(TOPIC, [], "fix", [])
    assert pack["verified"] is True
    assert [q["q"] for q in pack["questions"]] == ["Question 0?", "Question 2?", "Question 4?"]


def test_pack_retries_once_then_gives_up(live, monkeypatch):
    calls = []

    def fake(system, content, tool, max_tokens):
        calls.append(tool["name"])
        if tool["name"] == "record_pack":
            return _pack_raw()
        return {"answers": [{"id": i, "answer": 3, "sure": True} for i in range(5)]}  # disagrees with every key

    monkeypatch.setattr(ai, "_run_tool", fake)
    with pytest.raises(ai.AIError):
        ai.make_pack(TOPIC, [], "fix", [])
    assert calls == ["record_pack", "record_answers", "record_pack", "record_answers"]


def test_pack_still_served_if_the_checker_is_down(live, monkeypatch):
    def fake(system, content, tool, max_tokens):
        if tool["name"] == "record_pack":
            return _pack_raw()
        raise ai.AIError("busy")

    monkeypatch.setattr(ai, "_run_tool", fake)
    pack = ai.make_pack(TOPIC, [], "fix", [])
    assert pack["verified"] is False and len(pack["questions"]) == 3


def test_malformed_candidates_are_dropped():
    raw = _pack_raw(5)
    raw["questions"][0]["options"] = ["a", "a", "b", "c"]  # duplicate option
    raw["questions"][1]["answer"] = 7
    raw["questions"][2]["options"] = ["a", "b"]
    assert ai._clean_pack(raw) is None  # only 2 good ones left
    assert len(ai._clean_pack(_pack_raw(5))["questions"]) == 5


def test_revisit_page_shows_checked_badge(client):
    signup(client)
    upload(client)
    db = SessionLocal()
    rid = db.query(Review).filter_by(kind="fix").order_by(Review.id).first().id
    db.close()
    assert "double-checked" in client.get(f"/revisit/{rid}").text


# ------------------------------------------------------------------ mini-mock
def _start_mock(client, size=10):
    r = client.post("/mock/start", data={"csrf": csrf(client, "/mock"), "size": size}, follow_redirects=False)
    assert r.status_code == 303, r.text[:300]
    return int(r.headers["location"].rstrip("/").split("/")[-1])


def test_mock_needs_weak_spots(client):
    signup(client)
    assert "No weak spots yet" in client.get("/mock").text
    r = client.post("/mock/start", data={"csrf": csrf(client, "/mock")}, follow_redirects=False)
    assert r.status_code == 303 and "/upload" in r.headers["location"]


def test_mock_flow_all_correct(client):
    signup(client)
    upload(client)
    assert "Weak-spot mini-mock" in client.get("/mock").text
    mid = _start_mock(client)
    page = client.get(f"/mock/{mid}")
    assert page.status_code == 200 and "Question palette" in page.text
    data = json.loads(re.search(r'id="quizdata">(.*?)</script>', page.text, re.S).group(1))
    assert 0 < len(data) <= 10 and set(data[0]) == {"q", "options"}  # keys stay on the server
    assert "because option" not in page.text.lower()

    db = SessionLocal()
    ms = db.get(MockSession, mid)
    picks = [q["answer"] for q in json.loads(ms.questions_json)]
    n = len(picks)
    db.close()
    r = client.post(f"/mock/{mid}/submit", data={"csrf": csrf(client, "/mock"), "answers": json.dumps(picks)})
    assert r.status_code == 200 and "Mini-mock result" in r.text
    db = SessionLocal()
    ms = db.get(MockSession, mid)
    assert ms.status == "done" and ms.correct == n and ms.wrong == 0 and ms.marks == 4 * n
    db.close()
    # re-submitting does not change anything
    again = client.post(f"/mock/{mid}/submit", data={"csrf": csrf(client, "/mock"), "answers": "[]"}, follow_redirects=False)
    assert again.status_code == 303
    db = SessionLocal()
    assert db.get(MockSession, mid).correct == n
    db.close()


def test_mock_wrong_answers_score_and_reschedule(client):
    signup(client)
    upload(client)
    mid = _start_mock(client)
    db = SessionLocal()
    qs = json.loads(db.get(MockSession, mid).questions_json)
    db.close()
    # first question wrong, second left blank, the rest right
    picks = [(qs[0]["answer"] + 1) % 4, None] + [q["answer"] for q in qs[2:]]
    r = client.post(f"/mock/{mid}/submit", data={"csrf": csrf(client, "/mock"), "answers": json.dumps(picks)})
    assert "negative marking" in r.text and "left 4 marks" in r.text
    db = SessionLocal()
    ms = db.get(MockSession, mid)
    assert (ms.wrong, ms.skipped, ms.correct) == (1, 1, len(qs) - 2)
    assert ms.marks == 4 * (len(qs) - 2) - 1
    topic = db.get(Topic, qs[0]["topic_id"])
    assert topic.status == "shaky"
    assert db.query(Review).filter_by(topic_id=topic.id, status="pending").filter(
        Review.due_date <= scheduler.today_local() + timedelta(days=2)).count() >= 1
    db.close()


def test_mock_wrong_on_an_idle_topic_adds_a_retry(client):
    signup(client)
    upload(client)
    db = SessionLocal()
    for r in db.query(Review).filter_by(kind="fix"):  # leave only the far-off d7/d14/d21 checks
        r.status = "done"
    db.commit()
    db.close()
    mid = _start_mock(client)
    db = SessionLocal()
    qs = json.loads(db.get(MockSession, mid).questions_json)
    db.close()
    client.post(f"/mock/{mid}/submit", data={"csrf": csrf(client, "/mock"),
                                              "answers": json.dumps([(q["answer"] + 1) % 4 for q in qs])})
    db = SessionLocal()
    retries = db.query(Review).filter_by(kind="retry", status="pending").all()
    assert retries and all(r.due_date == scheduler.today_local() + timedelta(days=2) for r in retries)
    db.close()


def test_mock_bad_submit_input_is_safe(client):
    signup(client)
    upload(client)
    mid = _start_mock(client, 15)
    r = client.post(f"/mock/{mid}/submit", data={"csrf": csrf(client, "/mock"), "answers": "{not json"})
    assert r.status_code == 200
    db = SessionLocal()
    ms = db.get(MockSession, mid)
    assert ms.correct == 0 and ms.skipped == len(json.loads(ms.questions_json))
    db.close()


def test_mock_is_private_and_expires(client):
    signup(client)
    upload(client)
    mid = _start_mock(client)
    other = TestClient(app)
    signup(other, "b@example.com")
    assert other.get(f"/mock/{mid}").status_code == 404
    assert other.post(f"/mock/{mid}/submit", data={"csrf": csrf(other, "/mock"), "answers": "[]"}).status_code == 404
    # past its time and never submitted: dropped, not resumable
    db = SessionLocal()
    ms = db.get(MockSession, mid)
    from app.models import utcnow
    ms.started_at = utcnow() - timedelta(seconds=ms.seconds_allowed + 600)
    db.commit()
    db.close()
    r = client.get(f"/mock/{mid}", follow_redirects=False)
    assert r.status_code == 303 and "/mock" in r.headers["location"]
    db = SessionLocal()
    assert db.get(MockSession, mid) is None
    db.close()


def test_mock_daily_limit(client, monkeypatch):
    signup(client)
    upload(client)
    monkeypatch.setattr(settings, "mocks_per_day", 1)
    _start_mock(client)
    r = client.post("/mock/start", data={"csrf": csrf(client, "/mock"), "size": 10}, follow_redirects=False)
    assert r.status_code == 303 and "limit" in r.headers["location"]


def test_mock_generation_filters_unverified_questions(live, monkeypatch):
    topics = [{"id": 1, "subject": "Physics", "chapter": "Optics", "concept": "Lens formula", "mistake_snippets": []},
              {"id": 2, "subject": "Chemistry", "chapter": "Equilibrium", "concept": "Le Chatelier", "mistake_snippets": []}]

    def fake(system, content, tool, max_tokens):
        if tool["name"] == "record_mock":
            return {"questions": [_cand(i) | {"topic_id": 1 + i % 2} for i in range(8)] + [_cand(99) | {"topic_id": 77}]}
        n = len(content[0]["text"].split("id=")) - 1
        return {"answers": [{"id": i, "answer": 0 if i % 4 else 3, "sure": True} for i in range(n)]}  # ids 0,4 disagree

    monkeypatch.setattr(ai, "_run_tool", fake)
    qs, verified = ai.make_mock(topics, 5)
    assert verified is True and len(qs) == 5
    assert {q["topic_id"] for q in qs} == {1, 2}  # both weak spots covered
    assert all(q["q"] not in ("Question 0?", "Question 4?", "Question 99?") for q in qs)


# ------------------------------------------------------------------ schema upgrade
def test_existing_database_gets_the_new_column():
    with engine.begin() as c:
        c.execute(text("DROP TABLE IF EXISTS tests"))
        c.execute(text("CREATE TABLE tests (id INTEGER PRIMARY KEY, user_id INTEGER, title VARCHAR(200), status VARCHAR(20),"
                       " error TEXT, note TEXT, n_mistakes INTEGER, other_subject_count INTEGER, created_at DATETIME)"))
        c.execute(text("INSERT INTO tests (id, user_id, title, status) VALUES (1, 1, 'old', 'done')"))
    assert "tests.kind" in add_missing_columns()
    with engine.begin() as c:
        assert c.execute(text("SELECT kind FROM tests WHERE id = 1")).scalar() == "test"
    assert add_missing_columns() == []  # idempotent
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
