import difflib
import json
import re
from pathlib import Path

_DATA = json.loads((Path(__file__).parent / "data" / "neet.json").read_text())
SUBJECTS: dict[str, list[str]] = _DATA["subjects"]
UNMAPPED = "Other / unmapped"


def chapters(subject: str) -> list[str]:
    return SUBJECTS.get(subject, [])


def resolve_chapter(subject: str, name: str) -> str:
    cs = chapters(subject)
    low = {c.lower(): c for c in cs}
    n = (name or "").strip().lower()
    if n in low:
        return low[n]
    m = difflib.get_close_matches(n, list(low), n=1, cutoff=0.6)
    return low[m[0]] if m else UNMAPPED


def concept_key(concept: str) -> str:
    s = re.sub(r"[^a-z0-9 ]", "", (concept or "").lower())
    return re.sub(r"\s+", " ", s).strip()[:200] or "general"
