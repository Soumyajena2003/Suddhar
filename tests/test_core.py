import os
import re
import tempfile
from datetime import date, timedelta

# Must be set before the app imports its settings.
_tmp = tempfile.mkdtemp()
os.environ["DATABASE_URL"] = f"sqlite:///{_tmp}/test.db"
os.environ["AI_MODE"] = "mock"
os.environ["SECRET_KEY"] = "test-secret"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import scheduler  # noqa: E402
from app.db import Base, SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Mistake, Review, Topic  # noqa: E402
from app.syllabus import concept_key, resolve_chapter  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


@pytest.fixture()
def client():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    with TestClient(app) as c:
        yield c


def token(client, path):
    html = client.get(path).text
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def signup(client, email="a@example.com"):
    r = client.post("/signup", data={"csrf": token(client, "/signup"), "name": "Asha", "email": email,
                                      "password": "password123", "age_group": "adult", "agree": "1"})
    assert r.status_code in (200, 303), r.text[:300]


def upload(client):
    r = client.post("/upload", data={"csrf": token(client, "/upload"), "title": "Mock 1"},
                    files=[("files", ("r.png", PNG, "image/png"))])
    return r


def test_pure_helpers():
    assert concept_key("  Moment of Inertia -- of a Ring! ") == "moment of inertia of a ring"
    assert resolve_chapter("Physics", "rotational motion") == "Rotational Motion"
    assert resolve_chapter("Physics", "Rotational Moton") == "Rotational Motion"
    assert resolve_chapter("Biology", "zzzz") == "Other / unmapped"


def test_public_pages(client):
    for p in ("/", "/privacy", "/login", "/signup", "/healthz", "/demo"):
        assert client.get(p).status_code == 200
    assert client.get("/today", follow_redirects=False).status_code == 303


def test_signup_rules(client):
    r = client.post("/signup", data={"csrf": token(client, "/signup"), "email": "kid@example.com",
                                      "password": "password123", "age_group": "minor", "agree": "1"})
    assert r.status_code == 400 and "parent or guardian" in r.text
    r = client.post("/signup", data={"csrf": "bad", "email": "x@example.com", "password": "password123"})
    assert r.status_code == 403


def test_full_flow(client):
    signup(client)
    r = upload(client)
    assert r.status_code == 200  # redirected to the finished test page (mock AI runs in-request)
    assert "Rotational Motion" in r.text and "Where your marks went" in r.text

    db = SessionLocal()
    mistakes = db.query(Mistake).all()
    topics = db.query(Topic).all()
    assert len(mistakes) == 7
    assert len(topics) == 6  # two ring questions collapse into one topic
    reviews = db.query(Review).filter_by(status="pending").all()
    assert len(reviews) == 6 * 4  # fix, d7, d14, d21 per topic, not per mistake
    today = scheduler.today_local()
    offsets = sorted({(r.due_date - today).days for r in reviews})
    assert offsets == [0, 7, 14, 21]

    # daily cap: 6 topics are due, only 3 shown
    shown, waiting = scheduler.due_reviews(db, 1, today)
    assert len(shown) == 3 and waiting == 3
    db.close()

    page = client.get("/today")
    assert "Learn and fix" in page.text and "more tasks are waiting" in page.text


def test_revisit_grading_and_retry(client):
    signup(client)
    upload(client)
    db = SessionLocal()
    review = db.query(Review).filter_by(kind="fix").order_by(Review.id).first()
    rid, topic_id = review.id, review.topic_id
    db.close()

    page = client.get(f"/revisit/{rid}")
    assert page.status_code == 200 and "Check my answers" in page.text
    assert "Because option" not in page.text  # explanations/answers are not leaked before submit

    # Mock answers are indexes 0,1,2. Answer all wrong -> shaky + retry in 3 days.
    r = client.post(f"/revisit/{rid}", data={"csrf": token(client, f"/revisit/{rid}") if False else re.search(
        r'name="csrf" value="([^"]+)"', page.text).group(1), "q0": "3", "q1": "3", "q2": "3"})
    assert r.status_code == 200 and "0 / 3" in r.text

    db = SessionLocal()
    t = db.get(Topic, topic_id)
    assert t.status == "shaky"
    retry = db.query(Review).filter_by(topic_id=topic_id, kind="retry").one()
    assert retry.due_date == scheduler.today_local() + timedelta(days=3)
    db.close()

    # Can't submit twice
    again = client.post(f"/revisit/{rid}", data={"csrf": re.search(r'name="csrf" value="([^"]+)"', page.text).group(1),
                                                 "q0": "0", "q1": "1", "q2": "2"}, follow_redirects=False)
    assert again.status_code == 303


def test_pass_and_mastery_and_repeat_error(client):
    signup(client)
    upload(client)
    db = SessionLocal()
    topic = db.query(Topic).filter_by(chapter="Electrostatics").one()
    today = scheduler.today_local()
    rev = db.query(Review).filter_by(topic_id=topic.id, kind="d21").one()
    # pretend we're on day 21
    for r in db.query(Review).filter_by(topic_id=topic.id, status="pending"):
        r.due_date = today
    db.commit()
    rid = rev.id
    db.close()

    page = client.get(f"/revisit/{rid}")
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    # mock answers are 0,1,2
    r = client.post(f"/revisit/{rid}", data={"csrf": csrf, "q0": "0", "q1": "1", "q2": "2"})
    assert "3 / 3" in r.text and "mastered" in r.text

    db = SessionLocal()
    t = db.query(Topic).filter_by(chapter="Electrostatics").one()
    assert t.status == "mastered"
    # stale overdue reviews for that topic were closed instead of piling up
    assert db.query(Review).filter_by(topic_id=t.id, status="pending").count() == 0
    db.close()

    # Same concept wrong again in a new test -> repeat_count goes up and the chain restarts
    upload(client)
    db = SessionLocal()
    t = db.query(Topic).filter_by(chapter="Electrostatics").one()
    assert t.repeat_count == 1 and t.status == "learning"
    assert db.query(Review).filter_by(topic_id=t.id, status="pending").count() == 4
    db.close()


def test_cause_correction_and_isolation(client):
    signup(client)
    upload(client)
    db = SessionLocal()
    mid = db.query(Mistake).first().id
    db.close()
    page = client.get("/tests/1")
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    r = client.post(f"/mistakes/{mid}/cause", data={"csrf": csrf, "cause": "guess"})
    assert r.status_code == 200
    db = SessionLocal()
    assert db.get(Mistake, mid).effective_cause == "guess"
    db.close()

    # another student cannot see her test
    other = TestClient(app)
    signup(other, "b@example.com")
    assert other.get("/tests/1").status_code == 404


def test_upload_validation(client):
    signup(client)
    r = client.post("/upload", data={"csrf": token(client, "/upload")},
                    files=[("files", ("x.png", b"not an image", "image/png"))])
    assert r.status_code == 400 and "not a PNG" in r.text


def test_notebook_pdf_and_delete(client):
    signup(client)
    upload(client)
    page = client.get("/notebook")
    month = re.search(r"/notebook/(\d{4}-\d{2})\.pdf", page.text).group(1)
    pdf = client.get(f"/notebook/{month}.pdf")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF") and len(pdf.content) > 2000
    assert client.get("/notebook/2099-01.pdf").status_code == 404
    assert client.get("/notebook/abcd.pdf").status_code == 404

    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/privacy").text).group(1)
    r = client.post("/account/delete", data={"csrf": csrf, "confirm": "DELETE"})
    assert r.status_code == 200
    db = SessionLocal()
    assert db.query(Mistake).count() == 0 and db.query(Topic).count() == 0 and db.query(Review).count() == 0
    db.close()


def test_demo_page_and_assets():
    from pathlib import Path
    from fastapi.testclient import TestClient
    from app.main import app
    c = TestClient(app)
    html = c.get("/demo").text
    assert "sample-mistake-notebook.pdf" in html and "step4.jpg" in html
    for name in ("step1.jpg", "step2.jpg", "step3.jpg", "step4.jpg", "sample-test.jpg", "sample-mistake-notebook.pdf"):
        assert c.get(f"/static/demo/{name}").status_code == 200, name
    assert c.get("/static/demo/sample-mistake-notebook.pdf").headers["content-type"] == "application/pdf"
