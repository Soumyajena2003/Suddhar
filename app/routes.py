import hashlib
import json
import logging
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import func
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from . import ai, report, scheduler
from .config import settings
from .db import SessionLocal, get_db
from .models import Mistake, MockSession, NotebookCache, Review, Test, Topic, User, utcnow
from .pdfgen import build_notebook_pdf
from .security import EMAIL_RE, check_csrf, csrf_token, hash_password, verify_password

log = logging.getLogger(__name__)
router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.globals.update(app_name=settings.app_name, ai_provider=settings.ai_provider, CAUSES=ai.CAUSES, KIND_LABEL=scheduler.KIND_LABEL)


class LoginRequired(Exception):
    pass


def render(request: Request, name: str, user=None, status_code: int = 200, **ctx):
    ctx.update(user=user, csrf=csrf_token(request), msg=request.query_params.get("msg", ""))
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


def get_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    uid = request.session.get("uid")
    return db.get(User, uid) if uid else None


def require_user(user: User | None = Depends(get_user)) -> User:
    if not user:
        raise LoginRequired()
    return user


def go(path: str, msg: str = "") -> RedirectResponse:
    if msg:
        path += ("&" if "?" in path else "?") + "msg=" + re.sub(r"\s", "+", msg)
    return RedirectResponse(path, status_code=303)


# ------------------------------------------------------------------ public pages
@router.get("/demo")
def demo(request: Request, user: User | None = Depends(get_user)):
    return render(request, "demo.html", user)


@router.get("/")
def home(request: Request, user: User | None = Depends(get_user)):
    return render(request, "home.html", user)


@router.get("/privacy")
def privacy(request: Request, user: User | None = Depends(get_user)):
    return render(request, "privacy.html", user)


# ------------------------------------------------------------------ auth
_fails: dict[str, list[float]] = defaultdict(list)


@router.get("/signup")
def signup_form(request: Request, user: User | None = Depends(get_user)):
    if user:
        return go("/today")
    return render(request, "signup.html", user, form={}, errors=[])


@router.post("/signup")
def signup(
    request: Request, csrf: str = Form(""), name: str = Form(""), email: str = Form(""),
    password: str = Form(""), age_group: str = Form(""), guardian_name: str = Form(""),
    guardian_contact: str = Form(""), agree: str = Form(""), db: Session = Depends(get_db),
):
    check_csrf(request, csrf)
    email = email.strip().lower()
    errors = []
    if not EMAIL_RE.match(email):
        errors.append("Enter a valid email address.")
    if len(password) < 8:
        errors.append("Password must be at least 8 characters.")
    if age_group not in ("adult", "minor"):
        errors.append("Tell us whether you are 18 or older.")
    if age_group == "minor" and not (guardian_name.strip() and guardian_contact.strip()):
        errors.append("Students under 18 need a parent or guardian's name and contact.")
    if not agree:
        errors.append("Please accept the privacy terms (a parent or guardian must accept if you are under 18).")
    if not errors and db.query(User).filter(User.email == email).first():
        errors.append("An account with this email already exists. Try logging in.")
    if errors:
        form = {"name": name, "email": email, "age_group": age_group,
                "guardian_name": guardian_name, "guardian_contact": guardian_contact}
        return render(request, "signup.html", None, status_code=400, form=form, errors=errors)
    user = User(email=email, password_hash=hash_password(password), name=name.strip()[:120],
                is_minor=(age_group == "minor"), guardian_name=guardian_name.strip()[:120],
                guardian_contact=guardian_contact.strip()[:255])
    db.add(user)
    db.commit()
    request.session.clear()
    request.session["uid"] = user.id
    return go("/upload", "Welcome! Upload your first test result to get started.")


@router.get("/login")
def login_form(request: Request, user: User | None = Depends(get_user)):
    if user:
        return go("/today")
    return render(request, "login.html", user, error="", email="")


@router.post("/login")
def login(request: Request, csrf: str = Form(""), email: str = Form(""), password: str = Form(""),
          db: Session = Depends(get_db)):
    check_csrf(request, csrf)
    email = email.strip().lower()
    key = f"{email}|{request.client.host if request.client else ''}"
    now = time.time()
    _fails[key] = [t for t in _fails[key] if now - t < 900]
    if len(_fails[key]) >= 8:
        return render(request, "login.html", None, status_code=429, email=email,
                      error="Too many attempts. Please wait 15 minutes and try again.")
    user = db.query(User).filter(User.email == email).first()
    if not user or not verify_password(password, user.password_hash):
        _fails[key].append(now)
        return render(request, "login.html", None, status_code=400, email=email, error="Wrong email or password.")
    request.session.clear()
    request.session["uid"] = user.id
    return go("/today")


@router.post("/logout")
def logout(request: Request, csrf: str = Form("")):
    check_csrf(request, csrf)
    request.session.clear()
    return go("/")


@router.post("/account/delete")
def delete_account(request: Request, csrf: str = Form(""), confirm: str = Form(""),
                   user: User = Depends(require_user), db: Session = Depends(get_db)):
    check_csrf(request, csrf)
    if confirm.strip() != "DELETE":
        return go("/privacy", "Type DELETE to confirm deleting your account.")
    for model in (Review, Mistake, Topic, Test, NotebookCache, MockSession):
        db.query(model).filter(model.user_id == user.id).delete()
    db.delete(user)
    db.commit()
    request.session.clear()
    return go("/", "Your account and all your data were deleted.")


# ------------------------------------------------------------------ today
@router.get("/today")
def today(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    today_d = scheduler.today_local()
    shown, waiting = scheduler.due_reviews(db, user.id, today_d)
    upcoming = scheduler.next_upcoming(db, user.id, today_d) if not shown else None
    counts = dict(db.query(Topic.status, func.count()).filter(Topic.user_id == user.id).group_by(Topic.status).all())
    stats = {
        "mistakes": db.query(func.count(Mistake.id)).filter(Mistake.user_id == user.id).scalar() or 0,
        "learning": counts.get("learning", 0), "shaky": counts.get("shaky", 0), "mastered": counts.get("mastered", 0),
        "repeat": db.query(func.count(Topic.id)).filter(Topic.user_id == user.id, Topic.repeat_count > 0).scalar() or 0,
    }
    last_test = db.query(Test).filter(Test.user_id == user.id).order_by(Test.id.desc()).first()
    stats["marks_lost"] = report.overall(db, user.id)["total"]
    return render(request, "today.html", user, shown=shown, waiting=waiting, upcoming=upcoming,
                  stats=stats, last_test=last_test, today=today_d)


# ------------------------------------------------------------------ upload + tests
def _sniff(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"%PDF"):
        return "application/pdf"
    return None


def process_test(test_id: int, files: list[tuple[str, bytes]], mode: str = "test", note: str = "") -> None:
    """Background job: read the uploaded test, save mistakes, schedule revisions. Files are never stored."""
    db = SessionLocal()
    try:
        test = db.get(Test, test_id)
        try:
            analysis = ai.analyze_test(files, scheduler.known_concepts(db, test.user_id), mode=mode, note=note)
            scheduler.save_analysis(db, test, analysis, scheduler.today_local())
            db.commit()
        except ai.AIError as e:
            db.rollback()
            _fail(db, test_id, str(e))
        except Exception:
            log.exception("process_test crashed")
            db.rollback()
            _fail(db, test_id, "Something went wrong while reading your test. Please upload it again.")
    finally:
        db.close()


def _fail(db: Session, test_id: int, message: str) -> None:
    t = db.get(Test, test_id)
    t.status, t.error = "failed", message
    db.commit()


@router.get("/upload")
def upload_form(request: Request, user: User = Depends(require_user)):
    return render(request, "upload.html", user, error="", max_files=settings.max_files)


@router.post("/upload")
async def upload(request: Request, background: BackgroundTasks, csrf: str = Form(""), title: str = Form(""),
                 files: list[UploadFile] = File(default=[]), user: User = Depends(require_user),
                 db: Session = Depends(get_db)):
    check_csrf(request, csrf)

    def fail(msg):
        return render(request, "upload.html", user, status_code=400, error=msg, max_files=settings.max_files)

    files = [f for f in files if f.filename]
    if not files:
        return fail("Choose at least one screenshot or PDF.")
    if len(files) > settings.max_files:
        return fail(f"Upload at most {settings.max_files} files at a time.")
    since = utcnow() - timedelta(hours=24)
    if db.query(func.count(Test.id)).filter(Test.user_id == user.id, Test.kind == "test", Test.created_at >= since).scalar() >= settings.uploads_per_day:
        return fail(f"Daily limit of {settings.uploads_per_day} uploads reached. Try again tomorrow.")

    payload = []
    for f in files:
        data = await f.read(settings.max_pdf_bytes + 1)
        kind = _sniff(data)
        if kind is None:
            return fail(f"'{f.filename}' is not a PNG, JPG, WEBP or PDF file.")
        limit = settings.max_pdf_bytes if kind == "application/pdf" else settings.max_image_bytes
        if len(data) > limit:
            return fail(f"'{f.filename}' is too large (max {limit // (1024 * 1024)} MB).")
        payload.append((kind, data))

    total = sum(len(d) for _, d in payload)
    if total > settings.max_total_upload_bytes:
        mb = settings.max_total_upload_bytes / 1_000_000
        return fail(f"Your files add up to {total / 1_000_000:.1f} MB; the limit is {mb:.0f} MB in total. "
                    "Upload fewer pages, or screenshots instead of a PDF.")

    test = Test(user_id=user.id, title=title.strip()[:200])
    db.add(test)
    db.commit()
    if settings.on_vercel:
        # Serverless: work after the response can be cut off, so finish inside this request.
        await run_in_threadpool(process_test, test.id, payload)
    else:
        background.add_task(process_test, test.id, payload)
    return go(f"/tests/{test.id}")


def _own_test(db: Session, user: User, tid: int) -> Test:
    t = db.get(Test, tid)
    if not t or t.user_id != user.id:
        raise HTTPException(404, "Test not found.")
    return t


@router.get("/tests/{tid}/status")
def test_status(tid: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    t = _own_test(db, user, tid)
    return JSONResponse({"status": t.status, "error": t.error})


@router.get("/tests")
def tests_list(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    tests = db.query(Test).filter(Test.user_id == user.id).order_by(Test.id.desc()).limit(50).all()
    return render(request, "tests.html", user, tests=tests)


@router.get("/tests/{tid}")
def test_page(tid: int, request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    test = _own_test(db, user, tid)
    if test.status != "done":
        return render(request, "test_wait.html", user, test=test)
    rows = (db.query(Mistake, Topic).join(Topic, Topic.id == Mistake.topic_id)
            .filter(Mistake.test_id == tid).order_by(Mistake.id).all())
    causes: dict[str, int] = defaultdict(int)
    groups: dict[int, dict] = {}
    for m, t in rows:
        causes[m.effective_cause] += 1
        g = groups.setdefault(t.id, {"topic": t, "mistakes": []})
        g["mistakes"].append(m)
    ordered = sorted(groups.values(), key=lambda g: (-len(g["mistakes"]), g["topic"].id))
    fix_ids = {}
    for g in ordered[:3]:
        r = (db.query(Review).filter(Review.topic_id == g["topic"].id, Review.kind == "fix", Review.status == "pending")
             .order_by(Review.id.desc()).first())
        if r:
            fix_ids[g["topic"].id] = r.id
    leak = report.summarize(rows) if test.kind == "test" and rows else None
    return render(request, "test.html", user, test=test, groups=ordered, causes=dict(causes),
                  total=len(rows), fix_ids=fix_ids, top_ids=[g["topic"].id for g in ordered[:3]],
                  leak=leak, insights=report.headline(leak, ai.CAUSES) if leak else [])


@router.post("/mistakes/{mid}/cause")
def fix_cause(mid: int, request: Request, csrf: str = Form(""), cause: str = Form(""),
              user: User = Depends(require_user), db: Session = Depends(get_db)):
    check_csrf(request, csrf)
    m = db.get(Mistake, mid)
    if not m or m.user_id != user.id or cause not in ai.CAUSES:
        raise HTTPException(404, "Not found.")
    m.user_cause = cause
    db.commit()
    return go(f"/tests/{m.test_id}")


# ------------------------------------------------------------------ quick add (one question)
QUICK_MAX_FILES = 2


@router.get("/quick")
def quick_form(request: Request, user: User = Depends(require_user)):
    return render(request, "quick.html", user, error="", form={})


@router.post("/quick")
async def quick_add(request: Request, background: BackgroundTasks, csrf: str = Form(""),
                    question_text: str = Form(""), note: str = Form(""),
                    files: list[UploadFile] = File(default=[]), user: User = Depends(require_user),
                    db: Session = Depends(get_db)):
    check_csrf(request, csrf)
    text, note = question_text.strip()[:1500], note.strip()[:600]
    form = {"question_text": text, "note": note}

    def fail(msg):
        return render(request, "quick.html", user, status_code=400, error=msg, form=form)

    files = [f for f in files if f.filename]
    if not files and len(text) < 8:
        return fail("Add a photo of the question, or type it in.")
    if len(files) > QUICK_MAX_FILES:
        return fail(f"Add at most {QUICK_MAX_FILES} photos.")
    since = utcnow() - timedelta(hours=24)
    if db.query(func.count(Test.id)).filter(Test.user_id == user.id, Test.kind == "quick",
                                            Test.created_at >= since).scalar() >= settings.quick_per_day:
        return fail(f"Daily limit of {settings.quick_per_day} quick adds reached. Try again tomorrow.")
    payload = []
    for f in files:
        data = await f.read(settings.max_image_bytes + 1)
        kind = _sniff(data)
        if kind not in ("image/png", "image/jpeg", "image/webp"):
            return fail(f"'{f.filename}' is not a PNG, JPG or WEBP photo.")
        if len(data) > settings.max_image_bytes:
            return fail(f"'{f.filename}' is too large (max {settings.max_image_bytes // (1024 * 1024)} MB).")
        payload.append((kind, data))
    if sum(len(d) for _, d in payload) > settings.max_total_upload_bytes:
        return fail("Those photos are too large. Try a closer, smaller photo of just the question.")

    test = Test(user_id=user.id, title="Quick add", kind="quick")
    db.add(test)
    db.commit()
    parts = []
    if text:
        parts.append(f"Question as typed: {text}")
    if note:
        parts.append(f"What happened: {note}")
    hint = "\n".join(parts)
    if settings.on_vercel:
        await run_in_threadpool(process_test, test.id, payload, "quick", hint)
    else:
        background.add_task(process_test, test.id, payload, "quick", hint)
    return go(f"/tests/{test.id}")


# ------------------------------------------------------------------ where the marks went
@router.get("/report")
def report_page(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    r = report.overall(db, user.id)
    return render(request, "report.html", user, r=r, insights=report.headline(r, ai.CAUSES),
                  correct=report.CORRECT, penalty=report.PENALTY)


# ------------------------------------------------------------------ weak-spot mini-mock
MOCK_SIZES = {10: 600, 15: 900}  # questions -> seconds (NEET gives about a minute a question)
MOCK_GRACE = 120  # seconds of slack after the timer for the submit request to arrive


def _weak_topics(db: Session, user_id: int, n: int = 5) -> list[Topic]:
    rank = {"shaky": 0, "learning": 1, "mastered": 2}
    topics = db.query(Topic).filter(Topic.user_id == user_id).all()
    topics.sort(key=lambda t: (rank.get(t.status, 1), -t.repeat_count, -t.id))
    open_ = [t for t in topics if t.status != "mastered"]
    return (open_ or topics)[:n]


def _own_mock(db: Session, user: User, mid: int) -> MockSession:
    m = db.get(MockSession, mid)
    if not m or m.user_id != user.id:
        raise HTTPException(404, "Mini-mock not found.")
    return m


def _mock_left(m: MockSession) -> int:
    return int(m.seconds_allowed - (utcnow() - m.started_at).total_seconds())


@router.get("/mock")
def mock_home(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    topics = _weak_topics(db, user.id)
    active = (db.query(MockSession).filter(MockSession.user_id == user.id, MockSession.status == "active")
              .order_by(MockSession.id.desc()).first())
    if active and _mock_left(active) + MOCK_GRACE <= 0:
        db.delete(active)  # abandoned past its time: nothing to resume
        db.commit()
        active = None
    done = (db.query(MockSession).filter(MockSession.user_id == user.id, MockSession.status == "done")
            .order_by(MockSession.id.desc()).limit(5).all())
    return render(request, "mock_home.html", user, topics=topics, active=active, done=done, sizes=MOCK_SIZES)


@router.post("/mock/start")
def mock_start(request: Request, csrf: str = Form(""), size: int = Form(10), user: User = Depends(require_user),
               db: Session = Depends(get_db)):
    check_csrf(request, csrf)
    if size not in MOCK_SIZES:
        size = 10
    topics = _weak_topics(db, user.id)
    if not topics:
        return go("/upload", "Upload a test first so we know your weak spots.")
    since = utcnow() - timedelta(hours=24)
    if db.query(func.count(MockSession.id)).filter(MockSession.user_id == user.id,
                                                   MockSession.started_at >= since).scalar() >= settings.mocks_per_day:
        return go("/mock", f"You have reached today's limit of {settings.mocks_per_day} mini-mocks. Try again tomorrow.")
    specs = [{"id": t.id, "subject": t.subject, "chapter": t.chapter, "concept": t.concept,
              "mistake_snippets": [m.question_text for m in scheduler.recent_mistakes(db, t.id, 3)]} for t in topics]
    try:
        questions, verified = ai.make_mock(specs, size)
    except ai.AIError as e:
        return render(request, "error.html", user, status_code=502, title="Couldn't build your mini-mock yet",
                      message=str(e))
    ms = MockSession(user_id=user.id, questions_json=json.dumps(questions), verified=verified,
                     seconds_allowed=len(questions) * 60, started_at=utcnow())
    db.add(ms)
    db.commit()
    return go(f"/mock/{ms.id}")


@router.get("/mock/{mid}")
def mock_take(mid: int, request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    ms = _own_mock(db, user, mid)
    if ms.status == "done":
        return go(f"/mock/{ms.id}/result")
    left = _mock_left(ms)
    if left + MOCK_GRACE <= 0:
        db.delete(ms)
        db.commit()
        return go("/mock", "That mini-mock timed out before you submitted. Start a fresh one.")
    quiz = [{"q": q["q"], "options": q["options"]} for q in json.loads(ms.questions_json)]
    return render(request, "mock_take.html", user, ms=ms, quiz=quiz, left=max(left, 0))


def _grade_mock(db: Session, ms: MockSession, picks: list[int | None]) -> None:
    qs = json.loads(ms.questions_json)
    correct = wrong = skipped = 0
    weak: set[int] = set()
    for i, q in enumerate(qs):
        pick = picks[i] if i < len(picks) else None
        if pick is None:
            skipped += 1
        elif pick == q["answer"]:
            correct += 1
        else:
            wrong += 1
            weak.add(q["topic_id"])
    ms.correct, ms.wrong, ms.skipped = correct, wrong, skipped
    ms.marks = correct * report.CORRECT - wrong * report.PENALTY
    ms.answers_json = json.dumps(picks)
    ms.status, ms.finished_at = "done", utcnow()
    today_d = scheduler.today_local()
    for tid in weak:  # a wrong answer on a concept puts it back in play soon
        topic = db.get(Topic, tid)
        if not topic or topic.user_id != ms.user_id:
            continue
        topic.status = "shaky"
        soon = db.query(Review).filter(Review.topic_id == tid, Review.status == "pending",
                                       Review.due_date <= today_d + timedelta(days=2)).first()
        if not soon:
            db.add(Review(user_id=ms.user_id, topic_id=tid, kind="retry", due_date=today_d + timedelta(days=2)))


@router.post("/mock/{mid}/submit")
def mock_submit(mid: int, request: Request, csrf: str = Form(""), answers: str = Form("[]"),
                user: User = Depends(require_user), db: Session = Depends(get_db)):
    check_csrf(request, csrf)
    ms = _own_mock(db, user, mid)
    if ms.status == "done":
        return go(f"/mock/{ms.id}/result")
    try:
        raw = json.loads(answers)
    except ValueError:
        raw = []
    raw = raw if isinstance(raw, list) else []
    picks = [x if isinstance(x, int) and not isinstance(x, bool) and 0 <= x <= 3 else None for x in raw[:60]]
    _grade_mock(db, ms, picks)
    db.commit()
    return go(f"/mock/{ms.id}/result")


@router.get("/mock/{mid}/result")
def mock_result(mid: int, request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    ms = _own_mock(db, user, mid)
    if ms.status != "done":
        return go(f"/mock/{ms.id}")
    qs = json.loads(ms.questions_json)
    picks = json.loads(ms.answers_json or "[]")
    names = {t.id: t for t in db.query(Topic).filter(Topic.id.in_({q["topic_id"] for q in qs}))}
    rows, per_topic = [], {}
    for i, q in enumerate(qs):
        pick = picks[i] if i < len(picks) else None
        ok = pick == q["answer"]
        t = names.get(q["topic_id"])
        rows.append({"n": i + 1, "q": q, "pick": pick, "ok": ok, "topic": t})
        if t:
            c = per_topic.setdefault(t.id, {"topic": t, "right": 0, "total": 0})
            c["total"] += 1
            c["right"] += ok
    used = int(min((ms.finished_at - ms.started_at).total_seconds(), ms.seconds_allowed))
    return render(request, "mock_result.html", user, ms=ms, rows=rows, per_topic=list(per_topic.values()),
                  out_of=len(qs) * report.CORRECT, used=used, penalty=ms.wrong * report.PENALTY,
                  missed=ms.skipped * report.CORRECT)


# ------------------------------------------------------------------ revisit
def _own_review(db: Session, user: User, rid: int) -> tuple[Review, Topic]:
    r = db.get(Review, rid)
    if not r or r.user_id != user.id:
        raise HTTPException(404, "Revision task not found.")
    return r, db.get(Topic, r.topic_id)


def ensure_pack(db: Session, review: Review, topic: Topic) -> dict:
    if review.pack_json:
        return json.loads(review.pack_json)
    ms = [{"question_text": m.question_text, "her_answer": m.her_answer, "correct_answer": m.correct_answer,
           "likely_reason": m.likely_reason} for m in scheduler.recent_mistakes(db, topic.id)]
    prior = []
    for r in db.query(Review).filter(Review.topic_id == topic.id, Review.pack_json != "", Review.id != review.id):
        prior += [q["q"] for q in json.loads(r.pack_json).get("questions", [])]
    pack = ai.make_pack({"subject": topic.subject, "chapter": topic.chapter, "concept": topic.concept},
                        ms, review.kind, prior[-9:])
    review.pack_json = json.dumps(pack)
    db.commit()
    return pack


@router.get("/revisit/{rid}")
def revisit(rid: int, request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    review, topic = _own_review(db, user, rid)
    if review.status != "pending":
        return go("/today", "That task is already done.")
    try:
        pack = ensure_pack(db, review, topic)
    except ai.AIError as e:
        return render(request, "error.html", user, status_code=502, title="Couldn't prepare this yet", message=str(e))
    quiz = [{"q": q["q"], "options": q["options"]} for q in pack["questions"]]  # answers stay on the server
    return render(request, "revisit.html", user, review=review, topic=topic, pack=pack, quiz=quiz)


@router.post("/revisit/{rid}")
def revisit_submit(rid: int, request: Request, csrf: str = Form(""), q0: str = Form(""), q1: str = Form(""),
                   q2: str = Form(""), user: User = Depends(require_user), db: Session = Depends(get_db)):
    check_csrf(request, csrf)
    review, topic = _own_review(db, user, rid)
    if review.status != "pending" or not review.pack_json:
        return go("/today", "That task is already done.")
    chosen = [int(x) if x in ("0", "1", "2", "3") else None for x in (q0, q1, q2)]
    result = scheduler.grade_review(db, review, topic, chosen, scheduler.today_local())
    db.commit()
    nxt = (db.query(Review).filter(Review.topic_id == topic.id, Review.status == "pending")
           .order_by(Review.due_date).first())
    return render(request, "revisit_result.html", user, review=review, topic=topic, result=result, nxt=nxt)


@router.post("/revisit/{rid}/flag")
def flag_review(rid: int, request: Request, csrf: str = Form(""), user: User = Depends(require_user),
                db: Session = Depends(get_db)):
    check_csrf(request, csrf)
    review, _ = _own_review(db, user, rid)
    review.flagged = True
    db.commit()
    return go("/today", "Thanks, we've flagged that question for review.")


# ------------------------------------------------------------------ notebook
def _month_bounds(month: str) -> tuple[datetime, datetime]:
    m = re.fullmatch(r"(\d{4})-(\d{2})", month)
    if not m or not 1 <= int(m.group(2)) <= 12:
        raise HTTPException(404, "Unknown month.")
    y, mo = int(m.group(1)), int(m.group(2))
    start = datetime(y, mo, 1, tzinfo=settings.tz)
    end = datetime(y + (mo == 12), mo % 12 + 1, 1, tzinfo=settings.tz)
    to_utc = lambda d: d.astimezone(timezone.utc).replace(tzinfo=None)  # noqa: E731
    return to_utc(start), to_utc(end)


def _local_month(dt: datetime) -> str:
    return dt.replace(tzinfo=timezone.utc).astimezone(settings.tz).strftime("%Y-%m")


@router.get("/notebook")
def notebook(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    topics = (db.query(Topic).filter(Topic.user_id == user.id)
              .order_by(Topic.subject, Topic.chapter, Topic.concept).all())
    groups = {"shaky": [], "learning": [], "mastered": []}
    for t in topics:
        groups.setdefault(t.status, []).append(t)
    months: dict[str, int] = defaultdict(int)
    for (created,) in db.query(Mistake.created_at).filter(Mistake.user_id == user.id):
        months[_local_month(created)] += 1
    month_list = [{"key": k, "label": datetime.strptime(k, "%Y-%m").strftime("%B %Y"), "n": n}
                  for k, n in sorted(months.items(), reverse=True)]
    return render(request, "notebook.html", user, groups=groups, months=month_list)


@router.get("/notebook/{month}.pdf")
def notebook_pdf(month: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    start, end = _month_bounds(month)
    mistakes = (db.query(Mistake).filter(Mistake.user_id == user.id, Mistake.created_at >= start,
                                          Mistake.created_at < end).order_by(Mistake.id).all())
    if not mistakes:
        raise HTTPException(404, "No mistakes recorded in that month.")
    topic_ids = sorted({m.topic_id for m in mistakes})
    topics = db.query(Topic).filter(Topic.id.in_(topic_ids)).all()

    # latest finished practice pack per topic = seed notes
    seeds: dict[int, dict] = {}
    done_ids = []
    for r in (db.query(Review).filter(Review.topic_id.in_(topic_ids), Review.pack_json != "")
              .order_by(Review.id)):
        seeds[r.topic_id] = json.loads(r.pack_json)
        done_ids.append(r.id)
    fp_src = json.dumps([[m.id, m.user_cause] for m in mistakes] + [[t.id, t.status] for t in topics] + done_ids)
    fingerprint = hashlib.sha256(fp_src.encode()).hexdigest()

    cache = db.query(NotebookCache).filter_by(user_id=user.id, month=month).first()
    if cache and cache.fingerprint == fingerprint:
        notes = {int(k): v for k, v in json.loads(cache.json_data).items()}
    else:
        by_topic: dict[int, list[Mistake]] = defaultdict(list)
        for m in mistakes:
            by_topic[m.topic_id].append(m)
        payload = [{"id": t.id, "subject": t.subject, "chapter": t.chapter, "concept": t.concept,
                    "mistake_snippets": [m.question_text for m in by_topic[t.id]], "seed": seeds.get(t.id)}
                   for t in topics]
        try:
            notes = ai.summarize_notebook(payload)
        except ai.AIError as e:
            raise HTTPException(502, str(e))
        if cache:
            cache.fingerprint, cache.json_data = fingerprint, json.dumps(notes)
        else:
            db.add(NotebookCache(user_id=user.id, month=month, fingerprint=fingerprint, json_data=json.dumps(notes)))
        db.commit()

    by_topic = defaultdict(list)
    for m in mistakes:
        by_topic[m.topic_id].append(m)
    items = []
    for t in sorted(topics, key=lambda t: (t.subject, t.chapter, t.concept)):
        ms = by_topic[t.id]
        counts: dict[str, int] = defaultdict(int)
        for m in ms:
            counts[ai.CAUSES.get(m.effective_cause, m.effective_cause)] += 1
        n = notes.get(t.id) or seeds.get(t.id) or {}
        items.append({
            "id": t.id, "subject": t.subject, "chapter": t.chapter, "concept": t.concept, "status": t.status,
            "repeat_count": t.repeat_count,
            "causes": [f"{k} x{v}" if v > 1 else k for k, v in counts.items()],
            "key_points": n.get("key_points", []), "formulas": n.get("formulas", []), "tip": n.get("tip", ""),
            "mistake_lines": [f"Q{m.question_no or '?'}: {m.question_text[:140]} | you: {m.her_answer or 'skipped'} | correct: {m.correct_answer or '?'}" for m in ms],
        })
    stats = {"tests": len({m.test_id for m in mistakes}), "mistakes": len(mistakes),
             "repeat_topics": sum(1 for t in topics if t.repeat_count > 0),
             "mastered": sum(1 for t in topics if t.status == "mastered")}
    label = datetime.strptime(month, "%Y-%m").strftime("%B %Y")
    pdf = build_notebook_pdf(user.name or "Student", label, stats, items, settings.app_name)
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="mistake-notebook-{month}.pdf"'})
