import os
import re
import tempfile

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/test.db")
os.environ.setdefault("AI_MODE", "mock")
os.environ.setdefault("SECRET_KEY", "test-secret")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.config import settings  # noqa: E402
from app.db import Base, SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Mistake, Test  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


@pytest.fixture()
def client():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    with TestClient(app) as c:
        yield c


def _csrf(client, path):
    return re.search(r'name="csrf" value="([^"]+)"', client.get(path).text).group(1)


def _signup(client):
    client.post("/signup", data={"csrf": _csrf(client, "/signup"), "email": "v@example.com",
                                  "password": "password123", "age_group": "adult", "agree": "1"})


def test_static_css_is_served(client):
    r = client.get("/static/style.css")
    assert r.status_code == 200 and "--green" in r.text


def test_serverless_mode_finishes_inside_the_request(client, monkeypatch):
    """On Vercel nothing may run after the response, so the test is analysed before we redirect."""
    monkeypatch.setattr(settings, "on_vercel", True)
    _signup(client)
    r = client.post("/upload", data={"csrf": _csrf(client, "/upload")},
                    files=[("files", ("r.png", PNG, "image/png"))], follow_redirects=False)
    assert r.status_code == 303
    db = SessionLocal()
    test = db.query(Test).one()
    assert test.status == "done" and db.query(Mistake).count() == 6
    db.close()


def test_total_upload_cap(client, monkeypatch):
    monkeypatch.setattr(settings, "max_total_upload_bytes", 100)
    _signup(client)
    big = PNG + b"1" * 200
    r = client.post("/upload", data={"csrf": _csrf(client, "/upload")}, files=[("files", ("r.png", big, "image/png"))])
    assert r.status_code == 400 and "limit is" in r.text
