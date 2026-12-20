"""Where did the marks go? Turns recorded mistakes into marks lost under NEET's +4 / -1 scheme.

A wrong answer costs 5 marks against a perfect paper (the +4 she did not earn and the -1 penalty).
A skipped question costs 4 (the +4 only). These are estimates built from the mistakes we could read.
"""
from collections import defaultdict

from sqlalchemy.orm import Session

from .models import Mistake, Test, Topic

CORRECT, PENALTY = 4, 1
# Slips she can fix without learning anything new.
SILLY = ("calculation_slip", "misread_question")


def marks_lost(m: Mistake) -> int:
    return CORRECT if m.skipped else CORRECT + PENALTY


def _blank() -> dict:
    return {"total": 0, "forgone": 0, "penalty": 0, "n": 0, "wrong": 0, "skipped": 0,
            "by_cause": defaultdict(int), "by_subject": defaultdict(int)}


def _add(acc: dict, m: Mistake, subject: str) -> None:
    lost = marks_lost(m)
    acc["total"] += lost
    acc["forgone"] += CORRECT
    acc["penalty"] += 0 if m.skipped else PENALTY
    acc["n"] += 1
    acc["skipped" if m.skipped else "wrong"] += 1
    acc["by_cause"][m.effective_cause] += lost
    acc["by_subject"][subject] += lost


def _finish(acc: dict) -> dict:
    acc["by_cause"] = dict(sorted(acc["by_cause"].items(), key=lambda kv: -kv[1]))
    acc["by_subject"] = dict(sorted(acc["by_subject"].items(), key=lambda kv: -kv[1]))
    acc["silly"] = sum(acc["by_cause"].get(c, 0) for c in SILLY)
    return acc


def summarize(rows: list[tuple[Mistake, Topic]]) -> dict:
    """rows: (mistake, topic) pairs from one test."""
    acc = _blank()
    for m, t in rows:
        _add(acc, m, t.subject)
    return _finish(acc)


def overall(db: Session, user_id: int) -> dict:
    """All exam-style tests for a student (quick-added practice questions are not exam marks)."""
    rows = (db.query(Mistake, Topic, Test)
            .join(Topic, Topic.id == Mistake.topic_id).join(Test, Test.id == Mistake.test_id)
            .filter(Mistake.user_id == user_id, Test.kind == "test").all())
    acc = _blank()
    chapters: dict[tuple[str, str], int] = defaultdict(int)
    concepts: dict[int, dict] = {}
    tests: dict[int, dict] = {}
    for m, t, test in rows:
        _add(acc, m, t.subject)
        lost = marks_lost(m)
        chapters[(t.subject, t.chapter)] += lost
        c = concepts.setdefault(t.id, {"topic": t, "marks": 0, "n": 0})
        c["marks"] += lost
        c["n"] += 1
        row = tests.setdefault(test.id, {"test": test, "marks": 0, "n": 0})
        row["marks"] += lost
        row["n"] += 1
    out = _finish(acc)
    out["chapters"] = [{"subject": s, "chapter": c, "marks": v}
                       for (s, c), v in sorted(chapters.items(), key=lambda kv: -kv[1])[:6]]
    out["repeat"] = sorted((c for c in concepts.values() if c["topic"].repeat_count > 0),
                           key=lambda c: -c["marks"])[:5]
    out["repeat_marks"] = sum(c["marks"] for c in concepts.values() if c["topic"].repeat_count > 0)
    out["tests"] = sorted(tests.values(), key=lambda r: -r["test"].id)[:10]
    out["n_tests"] = len(tests)
    return out


def headline(r: dict, causes: dict[str, str]) -> list[str]:
    """Plain-language takeaways, most useful first."""
    if not r["total"]:
        return []
    lines = []
    if r["silly"]:
        lines.append(f"{r['silly']} marks went to calculation slips and misread questions. "
                     "These are slips, not gaps, so they are the quickest marks to win back.")
    if r["penalty"]:
        lines.append(f"The -1 penalty on wrong answers took {r['penalty']} marks.")
    top = next(iter(r["by_cause"].items()), None)
    if top and top[0] not in SILLY:
        lines.append(f"Biggest leak: {causes.get(top[0], top[0]).lower()} ({top[1]} marks).")
    if r.get("repeat_marks"):
        lines.append(f"{r['repeat_marks']} marks came from concepts you slipped on more than once.")
    return lines[:3]
