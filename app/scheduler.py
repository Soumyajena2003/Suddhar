"""Spaced-revision logic: Day 0 (learn & fix), 7, 14, 21, with a daily cap so the pile never explodes."""
import json
from datetime import date, datetime, timedelta, timezone

from sqlalchemy.orm import Session

from .config import settings
from .models import Mistake, Review, Topic, utcnow
from .syllabus import concept_key, resolve_chapter

CHAIN = [("fix", 0), ("d7", 7), ("d14", 14), ("d21", 21)]
KIND_LABEL = {
    "fix": "Learn and fix",
    "d7": "Day 7 check",
    "d14": "Day 14 check",
    "d21": "Day 21 final check",
    "retry": "Quick retry",
}
PASS_MARK = 2  # out of 3


def today_local() -> date:
    return datetime.now(timezone.utc).astimezone(settings.tz).date()


def start_chain(db: Session, topic: Topic, today: date) -> None:
    """(Re)start the 0/7/14/21 chain for a topic; older pending reviews are superseded."""
    for r in db.query(Review).filter(Review.topic_id == topic.id, Review.status == "pending"):
        r.status = "superseded"
    for kind, offset in CHAIN:
        db.add(Review(user_id=topic.user_id, topic_id=topic.id, kind=kind, due_date=today + timedelta(days=offset)))


def due_reviews(db: Session, user_id: int, today: date, cap: int | None = None):
    """Return (shown, waiting_count). One task per topic (the earliest), capped per day."""
    cap = settings.daily_cap if cap is None else cap
    rows = (
        db.query(Review, Topic)
        .join(Topic, Topic.id == Review.topic_id)
        .filter(Review.user_id == user_id, Review.status == "pending", Review.due_date <= today)
        .order_by(Review.due_date, Review.id)
        .all()
    )
    seen, picked = set(), []
    for review, topic in rows:
        if topic.id in seen:
            continue
        seen.add(topic.id)
        picked.append((review, topic))
    picked.sort(key=lambda rt: (rt[0].due_date, -rt[1].repeat_count, rt[0].id))
    return picked[:cap], max(0, len(picked) - cap)


def next_upcoming(db: Session, user_id: int, today: date) -> Review | None:
    return (
        db.query(Review)
        .filter(Review.user_id == user_id, Review.status == "pending", Review.due_date > today)
        .order_by(Review.due_date)
        .first()
    )


def grade_review(db: Session, review: Review, topic: Topic, chosen: list[int | None], today: date) -> dict:
    pack = json.loads(review.pack_json)
    qs = pack["questions"]
    details, score = [], 0
    for i, q in enumerate(qs):
        pick = chosen[i] if i < len(chosen) else None
        ok = pick == q["answer"]
        score += ok
        details.append({"q": q["q"], "options": q["options"], "picked": pick, "answer": q["answer"],
                        "ok": ok, "explanation": q["explanation"]})
    passed = score >= PASS_MARK
    review.status = "done"
    review.score = score
    review.completed_at = utcnow()
    review.answers_json = json.dumps(chosen)

    # She has caught up: don't make her redo stale overdue checks for the same topic.
    for other in db.query(Review).filter(
        Review.topic_id == topic.id, Review.status == "pending", Review.id != review.id, Review.due_date <= today
    ):
        other.status = "superseded"

    if passed:
        topic.status = "mastered" if review.kind == "d21" else "learning"
    else:
        topic.status = "shaky"
        db.add(Review(user_id=topic.user_id, topic_id=topic.id, kind="retry", due_date=today + timedelta(days=3)))
    return {"score": score, "total": len(qs), "passed": passed, "details": details}


def save_analysis(db: Session, test, analysis: dict, today: date) -> int:
    """Turn the AI's reading of a test into topics, mistakes and a revision chain per topic."""
    touched: dict[int, Topic] = {}
    n = 0
    for m in analysis["mistakes"]:
        chapter = resolve_chapter(m["subject"], m["chapter"])
        key = concept_key(m["concept"])
        topic = (
            db.query(Topic)
            .filter(Topic.user_id == test.user_id, Topic.chapter == chapter, Topic.concept_key == key)
            .first()
        )
        if topic is None:
            topic = Topic(user_id=test.user_id, subject=m["subject"], chapter=chapter,
                          concept=m["concept"], concept_key=key)
            db.add(topic)
            db.flush()
        elif topic.id not in touched:
            topic.repeat_count += 1  # she slipped on this concept again
        topic.status = "learning"
        touched[topic.id] = topic
        db.add(Mistake(
            user_id=test.user_id, test_id=test.id, topic_id=topic.id, question_no=m["question_no"],
            question_text=m["question_text"], her_answer=m["her_answer"], correct_answer=m["correct_answer"],
            cause=m["cause"], likely_reason=m["likely_reason"], confidence=m["confidence"], skipped=m["skipped"],
        ))
        n += 1
    for topic in touched.values():
        start_chain(db, topic, today)
    test.n_mistakes = n
    test.other_subject_count = analysis.get("other_subject_count", 0)
    test.note = analysis.get("note", "")
    if analysis.get("title") and not test.title:
        test.title = analysis["title"]
    test.status = "done"
    return n


def known_concepts(db: Session, user_id: int) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for t in db.query(Topic).filter(Topic.user_id == user_id):
        out.setdefault(t.chapter, []).append(t.concept)
    return out


def recent_mistakes(db: Session, topic_id: int, limit: int = 6) -> list[Mistake]:
    return db.query(Mistake).filter(Mistake.topic_id == topic_id).order_by(Mistake.id.desc()).limit(limit).all()
