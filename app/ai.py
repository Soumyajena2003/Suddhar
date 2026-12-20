"""All AI calls live here. Set AI_MODE=mock to run the whole app without an API key."""
import base64
import json
import logging
import time

from .config import settings
from .syllabus import SUBJECTS

log = logging.getLogger(__name__)

CAUSES = {
    "concept_gap": "Concept gap",
    "formula_forgotten": "Forgot a formula or rule",
    "calculation_slip": "Calculation slip",
    "misread_question": "Misread the question",
    "time_pressure": "Ran out of time",
    "guess": "Guessed",
    "factual_recall": "Factual recall",
}

PLAIN_TEXT_RULE = (
    "Write plain text only: no LaTeX, no markdown, no Unicode symbols. Write Greek letters as words "
    "(theta, lambda, mu), powers with ^ (v^2), roots as sqrt(x), fractions with /."
)


class AIError(Exception):
    """Raised with a message that is safe to show to the student."""


# ---------------------------------------------------------------- plumbing
def configured() -> bool:
    if settings.ai_mode == "mock":
        return True
    return bool(settings.gemini_key if settings.ai_provider == "gemini" else settings.anthropic_key)


def model_name() -> str:
    if settings.ai_provider == "gemini":
        return _gemini_working or settings.gemini_model
    return settings.ai_model


def explain_error(e: Exception) -> tuple[str, str]:
    """Map an SDK failure to (message safe for students, short technical code for the operator)."""
    import anthropic

    status = getattr(e, "status_code", None)
    code = f"{type(e).__name__}{f' {status}' if status else ''}"
    if isinstance(e, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
        return "The AI service is not set up correctly on this server (API key rejected).", code
    if isinstance(e, anthropic.NotFoundError):
        return "The AI model configured on this server is unavailable.", code
    if isinstance(e, anthropic.RateLimitError):
        return "Lots of students are using Sudhaar right now. Please try again in a minute.", code
    if isinstance(e, anthropic.APITimeoutError):
        return "Reading the test took too long. Try uploading fewer or smaller pages.", code
    if isinstance(e, anthropic.APIConnectionError):
        return "Could not reach the AI service. Please try again in a minute.", code
    if isinstance(e, anthropic.BadRequestError):
        text = str(e).lower()
        if "credit" in text or "billing" in text:
            return "The AI service is out of credit on this server. Please try again later.", code
        return "We couldn't process that file. Try a clearer photo or a smaller PDF.", code
    return "The AI service is busy right now. Please try again in a minute.", code


def _run_tool(system: str, content: list, tool: dict, max_tokens: int) -> dict:
    if not configured():
        raise AIError("The AI service is not configured on this server yet.")
    if settings.ai_provider == "gemini":
        return _run_gemini(system, content, tool, max_tokens)
    import anthropic

    client = anthropic.Anthropic(api_key=settings.anthropic_key, timeout=settings.ai_timeout, max_retries=settings.ai_retries)
    try:
        resp = client.messages.create(
            model=settings.ai_model,
            max_tokens=max_tokens,
            system=system,
            tools=[tool],
            tool_choice={"type": "tool", "name": tool["name"]},
            messages=[{"role": "user", "content": content}],
        )
    except Exception as e:  # network, rate limit, overload...
        friendly, code = explain_error(e)
        log.exception("AI call failed (%s)", code)
        raise AIError(f"{friendly} [{code}]") from e
    if resp.stop_reason == "max_tokens":
        raise AIError("That upload has too many questions to read in one go. Try fewer pages.")
    for block in resp.content:
        if block.type == "tool_use" and block.name == tool["name"]:
            return block.input
    raise AIError("Could not read the AI response. Please try again.")


# ---- Google AI Studio (Gemini), plain REST so no extra dependency
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


def _gemini_parts(content: list) -> list:
    parts = []
    for b in content:
        if b["type"] == "text":
            parts.append({"text": b["text"]})
        else:  # image or document block
            src = b["source"]
            parts.append({"inlineData": {"mimeType": src["media_type"], "data": src["data"]}})
    return parts


_gemini_working = ""  # last model that answered, for /healthz


def _gemini_call(body: dict, timeout: float) -> dict:
    global _gemini_working
    import httpx

    headers = {"x-goog-api-key": settings.gemini_key, "content-type": "application/json"}
    models = [settings.gemini_model] + [m for m in settings.gemini_fallbacks if m != settings.gemini_model]
    last = ("The AI service is busy right now. Please try again in a minute.", "Gemini")
    for model in models:
        url = GEMINI_URL.format(model=model)
        retry_model = False
        for attempt in range(settings.ai_retries + 1):
            try:
                r = httpx.post(url, headers=headers, json=body, timeout=timeout)
            except httpx.TimeoutException as e:
                last = ("Reading the test took too long. Try uploading fewer or smaller pages.", "Timeout")
                log.warning("Gemini timeout: %s", e)
            except httpx.HTTPError as e:
                last = ("Could not reach the AI service. Please try again in a minute.", type(e).__name__)
            else:
                if r.status_code == 200:
                    _gemini_working = model
                    return r.json()
                detail = ""
                try:
                    detail = r.json().get("error", {}).get("message", "")
                except Exception:
                    pass
                log.error("Gemini %s HTTP %s: %s", model, r.status_code, detail[:300])
                code = f"Gemini {r.status_code}"
                low = detail.lower()
                if r.status_code == 429:
                    last = ("Lots of students are using Sudhaar right now. Please try again in a minute.", code)
                elif r.status_code in (401, 403) or "api key" in low:
                    last = ("The AI service is not set up correctly on this server (API key rejected).", code)
                elif r.status_code == 404:
                    last = ("The AI model configured on this server is unavailable.", code)
                    retry_model = True  # retired model: move on to the next one
                elif r.status_code == 400:
                    last = ("We couldn't process that file. Try a clearer photo or a smaller PDF.", code)
                else:
                    last = ("The AI service is busy right now. Please try again in a minute.", code)
                if r.status_code == 404 or r.status_code not in (429, 500, 502, 503, 504):
                    break
            if attempt < settings.ai_retries:
                time.sleep(4)
        if not retry_model:
            break
    raise AIError(f"{last[0]} [{last[1]}]")


def _run_gemini(system: str, content: list, tool: dict, max_tokens: int) -> dict:
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": _gemini_parts(content)}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseJsonSchema": tool["input_schema"],
            "temperature": 0.2,
            "maxOutputTokens": max_tokens + 8000,  # headroom: thinking tokens count against this
        },
    }
    data = _gemini_call(body, settings.ai_timeout)
    cands = data.get("candidates") or []
    if not cands:
        raise AIError("The AI could not read that upload. Try a clearer photo. [Gemini empty]")
    cand = cands[0]
    if cand.get("finishReason") == "MAX_TOKENS":
        raise AIError("That upload has too many questions to read in one go. Try fewer pages.")
    text = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts", []))
    try:
        out = json.loads(text)
    except ValueError:
        raise AIError("Could not read the AI response. Please try again. [Gemini bad JSON]")
    if not isinstance(out, dict):
        raise AIError("Could not read the AI response. Please try again.")
    return out


def ping() -> None:
    """One tiny real call, for /healthz?ai=1. Raises on any failure."""
    if settings.ai_provider == "gemini":
        try:
            _gemini_call({"contents": [{"role": "user", "parts": [{"text": "hi"}]}],
                          "generationConfig": {"maxOutputTokens": 50}}, 20)
        except AIError as e:
            raise RuntimeError(str(e)) from e
        return
    import anthropic

    anthropic.Anthropic(api_key=settings.anthropic_key, timeout=20, max_retries=0).messages.create(
        model=settings.ai_model, max_tokens=5, messages=[{"role": "user", "content": "hi"}])


def _s(v, n=300) -> str:
    return str(v or "").strip()[:n]


# ---------------------------------------------------------------- 1. read a test
ANALYZE_TOOL = {
    "name": "record_mistakes",
    "description": "Record every NEET Physics, Chemistry or Biology question the student got wrong or skipped.",
    "input_schema": {
        "type": "object",
        "properties": {
            "test_title": {"type": "string", "description": "Short name of the test if visible, else ''."},
            "unreadable_note": {"type": "string", "description": "Anything you could not read, else ''."},
            "mistakes": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "question_no": {"type": "string"},
                        "question_text": {"type": "string", "description": "As written, plain text. Include options if visible."},
                        "subject": {"type": "string", "enum": list(SUBJECTS)},
                        "chapter": {"type": "string", "enum": [c for cs in SUBJECTS.values() for c in cs]},
                        "concept": {"type": "string", "description": "Specific concept, 2-6 words, e.g. 'Moment of inertia of a ring'."},
                        "her_answer": {"type": "string", "description": "Her chosen option/answer, '' if skipped or not visible."},
                        "correct_answer": {"type": "string", "description": "Correct option/answer if visible, else ''."},
                        "skipped": {"type": "boolean"},
                        "cause": {"type": "string", "enum": list(CAUSES)},
                        "likely_reason": {"type": "string", "description": "One sentence on why she likely lost the mark."},
                        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
                    },
                    "required": ["question_text", "subject", "chapter", "concept", "cause", "likely_reason", "confidence"],
                },
            },
        },
        "required": ["mistakes"],
    },
}

ANALYZE_SYSTEM = f"""You help a NEET aspirant understand why she lost marks. You are given screenshots or a PDF of a test result page showing her answers.

Record every Physics, Chemistry and Biology question she got wrong or skipped. Never invent a question: use only what is visible. If her answer or the correct answer is not visible, leave it empty. If text is partly unreadable, record what you can and set confidence to low.

For each mistake pick the closest chapter from the allowed list and a SPECIFIC concept name. Reuse an existing concept name (given below) when the question tests the same concept.

Pick the most likely cause. You usually cannot see timing, so use time_pressure only when timing or an unattempted tail of the paper is visible. Use guess only when the evidence suggests it. Be honest about uncertainty through the confidence field. Biology errors are mostly factual_recall or concept_gap. In Chemistry, name reactions and exceptions are usually factual_recall, while numericals are usually calculation_slip or formula_forgotten.

{PLAIN_TEXT_RULE}"""

QUICK_SYSTEM = f"""You help a NEET aspirant learn from one practice question she got wrong or did not understand. It comes from a DPP, a previous-year paper, a book or a class test. She gives you a photo and/or typed text, and maybe a note about what happened.

Record the question (or up to 3 separate questions if the photo clearly shows several). The student chose to add it, so record it even when you cannot see her answer. Put what she says she marked in her_answer. Fill correct_answer only when it is shown in the image or her text, or you are certain of it; otherwise leave it empty. Pick the closest chapter from the allowed list and a SPECIFIC concept name, reusing an existing concept name (given below) when it tests the same concept. Judge the cause from her note; if she gives none, pick the most likely cause and say you are unsure through confidence.

{PLAIN_TEXT_RULE}"""


def _file_block(media_type: str, data: bytes) -> dict:
    b64 = base64.standard_b64encode(data).decode()
    if media_type == "application/pdf":
        return {"type": "document", "source": {"type": "base64", "media_type": media_type, "data": b64}}
    return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": b64}}


def analyze_test(files: list[tuple[str, bytes]], known_concepts: dict[str, list[str]],
                 mode: str = "test", note: str = "") -> dict:
    """files: [(media_type, bytes)]. known_concepts: {chapter: [concept names she already has]}.
    mode "quick" reads one practice question she added by hand; `note` is her own words about it."""
    quick = mode == "quick"
    if settings.ai_mode == "mock":
        return _mock_analyze(quick, note)
    known = "\n".join(f"- {ch}: {', '.join(cs[:15])}" for ch, cs in known_concepts.items() if cs) or "(none yet)"
    content = [_file_block(mt, data) for mt, data in files]
    ask = "Record her question." if quick else "Record her mistakes."
    extra = f"\n\nHer note:\n{note[:1500]}" if note.strip() else ""
    content.append({"type": "text", "text": f"Existing concept names for this student:\n{known}{extra}\n\n{ask}"})
    raw = _run_tool(QUICK_SYSTEM if quick else ANALYZE_SYSTEM, content, ANALYZE_TOOL,
                    max_tokens=4000 if quick else 16000)
    out = _clean_analysis(raw)
    if quick:
        out["mistakes"] = out["mistakes"][:3]
    return out


def _clean_analysis(raw: dict) -> dict:
    out = []
    for m in (raw.get("mistakes") or [])[:80]:
        if m.get("subject") not in SUBJECTS:
            continue
        cause = m.get("cause") if m.get("cause") in CAUSES else "concept_gap"
        conf = m.get("confidence") if m.get("confidence") in ("low", "medium", "high") else "medium"
        out.append({
            "question_no": _s(m.get("question_no"), 20),
            "question_text": _s(m.get("question_text"), 1500),
            "subject": m["subject"],
            "chapter": _s(m.get("chapter"), 120),
            "concept": _s(m.get("concept"), 200) or "General",
            "her_answer": _s(m.get("her_answer")),
            "correct_answer": _s(m.get("correct_answer")),
            "skipped": bool(m.get("skipped")),
            "cause": cause,
            "likely_reason": _s(m.get("likely_reason"), 400),
            "confidence": conf,
        })
    return {
        "title": _s(raw.get("test_title"), 200),
        "other_subject_count": 0,
        "note": _s(raw.get("unreadable_note"), 500),
        "mistakes": out,
    }


# ---------------------------------------------------------------- 2. learn + practice pack
PACK_TOOL = {
    "name": "record_pack",
    "description": "A short revision note and candidate practice questions for one concept.",
    "input_schema": {
        "type": "object",
        "properties": {
            "key_points": {"type": "array", "items": {"type": "string"}, "description": "3-5 short points."},
            "formulas": {"type": "array", "items": {"type": "string"}, "description": "Key formulas/rules, plain text. Empty list for pure theory."},
            "tip": {"type": "string", "description": "One exam tip about the specific trap she fell into."},
            "questions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "q": {"type": "string"},
                        "options": {"type": "array", "items": {"type": "string"}},
                        "answer": {"type": "integer", "description": "Index 0-3 of the correct option."},
                        "explanation": {"type": "string"},
                    },
                    "required": ["q", "options", "answer", "explanation"],
                },
            },
        },
        "required": ["key_points", "formulas", "tip", "questions"],
    },
}

PACK_CANDIDATES = 5

PACK_SYSTEM = f"""You are a careful NEET Physics/Chemistry/Biology teacher writing a SHORT revision pack for one concept a student keeps getting wrong.

Write 3-5 key points (NCERT-aligned), the key formulas if any, and one tip about the exact trap she fell into. Then write {PACK_CANDIDATES} NEET-level multiple-choice questions on this concept, each with exactly 4 options, one correct answer, and a 1-2 sentence explanation. Questions must be answerable without a diagram or a calculator. Make them different from the earlier questions listed. Every answer key must be right: a second teacher will re-solve each question and discard any that disagree with your key, so prefer a simpler question you are certain about over a clever one you are not.

{PLAIN_TEXT_RULE}"""

KIND_HINT = {
    "fix": "This is the first learn-and-fix session: make the note a little fuller and the questions direct.",
    "d7": "Day-7 recall check: shorter note, questions slightly different in framing.",
    "d14": "Day-14 recall check: shorter note, mix in a tricky variant.",
    "d21": "Day-21 final check: very short note, one exam-level tricky question.",
    "retry": "She struggled last time: simpler note focused on the core idea, then direct questions.",
}


def make_pack(topic: dict, mistakes: list[dict], kind: str, prior_stems: list[str]) -> dict:
    """A short note plus 3 practice questions. Candidates are re-solved by a second AI pass and only
    questions whose key the checker agrees with are kept (pack["verified"] says whether the check ran)."""
    if settings.ai_mode == "mock":
        return _mock_pack(topic) | {"verified": True}
    ms = "\n".join(
        f"- Q: {m['question_text'][:400]} | her answer: {m['her_answer'] or '-'} | correct: {m['correct_answer'] or '-'} | likely reason: {m['likely_reason']}"
        for m in mistakes
    ) or "(no question text available)"
    prior = "\n".join(f"- {s[:150]}" for s in prior_stems) or "(none)"
    text = (
        f"Subject: {topic['subject']}\nChapter: {topic['chapter']}\nConcept: {topic['concept']}\n"
        f"{KIND_HINT.get(kind, '')}\n\nHer mistakes on this concept:\n{ms}\n\nEarlier practice questions (do not repeat):\n{prior}"
    )
    good: list[dict] = []
    first: dict | None = None
    for attempt in range(2):
        raw = _run_tool(PACK_SYSTEM, [{"type": "text", "text": text}], PACK_TOOL, max_tokens=4500)
        pack = _clean_pack(raw)
        if not pack:
            log.warning("Pack validation failed (attempt %s)", attempt + 1)
            continue
        first = first or pack
        flags = verify_questions(pack["questions"])
        if flags is None:  # the checker itself could not run: do not block the student
            log.warning("Answer check unavailable; serving unverified questions")
            return pack | {"questions": pack["questions"][:3], "verified": False}
        good += [q for q, ok in zip(pack["questions"], flags) if ok]
        if len(good) >= 3:
            return first | {"questions": good[:3], "verified": True}
        log.warning("Only %s/%s questions passed the answer check (attempt %s)", len(good), len(flags), attempt + 1)
    raise AIError("Could not prepare reliable practice questions for this concept. Please try again in a minute.")


def _clean_question(q: dict) -> dict | None:
    opts = [_s(o, 300) for o in (q.get("options") or [])]
    ans = q.get("answer")
    if len(opts) != 4 or not all(opts) or len(set(opts)) != 4:
        return None
    if isinstance(ans, bool) or not isinstance(ans, int) or not 0 <= ans <= 3 or not _s(q.get("q"), 800):
        return None
    return {"q": _s(q["q"], 800), "options": opts, "answer": ans, "explanation": _s(q.get("explanation"), 600)}


def _clean_pack(raw: dict) -> dict | None:
    qs = [c for c in (_clean_question(q) for q in (raw.get("questions") or [])[:PACK_CANDIDATES + 1]) if c]
    if len(qs) < 3:
        return None
    return {
        "key_points": [_s(p, 300) for p in (raw.get("key_points") or [])[:6] if _s(p)],
        "formulas": [_s(f, 200) for f in (raw.get("formulas") or [])[:8] if _s(f)],
        "tip": _s(raw.get("tip"), 400),
        "questions": qs,
    }


# ---------------------------------------------------------------- 2b. answer check (second opinion)
VERIFY_TOOL = {
    "name": "record_answers",
    "description": "Your own independent answer to each question.",
    "input_schema": {
        "type": "object",
        "properties": {
            "answers": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "answer": {"type": "integer",
                                   "description": "Index 0-3 of the option you believe is correct. -1 if no option or more than one option is correct, or the question is unclear."},
                        "sure": {"type": "boolean", "description": "false if you are not confident in your answer."},
                    },
                    "required": ["id", "answer", "sure"],
                },
            }
        },
        "required": ["answers"],
    },
}

VERIFY_SYSTEM = f"""You are a strict NEET examiner checking multiple-choice questions written by someone else. Solve every question yourself from first principles and NCERT. You are not given their answer key, so do not guess what the writer intended. If a question is ambiguous, has two defensible options, or has no correct option, answer -1. Work carefully through any calculation. Set sure to false when you are not confident.

{PLAIN_TEXT_RULE}"""


def _apply_verdicts(qs: list[dict], raw: dict) -> list[bool] | None:
    """Compare the checker's independent answers with each key. None means the checker returned nothing usable."""
    got = {}
    for a in raw.get("answers") or []:
        if isinstance(a, dict) and isinstance(a.get("id"), int) and not isinstance(a.get("answer"), bool):
            got[a["id"]] = a
    if not got:
        return None
    return [i in got and got[i].get("answer") == q["answer"] and got[i].get("sure") is not False
            for i, q in enumerate(qs)]


def verify_questions(qs: list[dict]) -> list[bool] | None:
    """One flag per question: True if an independent solve agrees with the key. None if the check could not run."""
    if settings.ai_mode == "mock":
        return [True] * len(qs)
    lines = []
    for i, q in enumerate(qs):
        opts = "\n".join(f"  {'ABCD'[j]}. {o}" for j, o in enumerate(q["options"]))
        lines.append(f"id={i}: {q['q']}\n{opts}")
    try:
        raw = _run_tool(VERIFY_SYSTEM, [{"type": "text", "text": "\n\n".join(lines)}], VERIFY_TOOL, max_tokens=3000)
    except AIError as e:
        log.warning("Answer check failed: %s", e)
        return None
    return _apply_verdicts(qs, raw)


# ---------------------------------------------------------------- 2c. weak-spot mini-mock
MOCK_TOOL = {
    "name": "record_mock",
    "description": "NEET-style multiple-choice questions for a timed mini-mock.",
    "input_schema": {
        "type": "object",
        "properties": {
            "questions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "topic_id": {"type": "integer", "description": "The id of the concept this question tests."},
                        "q": {"type": "string"},
                        "options": {"type": "array", "items": {"type": "string"}},
                        "answer": {"type": "integer", "description": "Index 0-3 of the correct option."},
                        "explanation": {"type": "string"},
                    },
                    "required": ["topic_id", "q", "options", "answer", "explanation"],
                },
            }
        },
        "required": ["questions"],
    },
}

MOCK_SYSTEM = f"""You write a short timed NEET mock test for one student, built from the concepts she keeps getting wrong. For each concept (by topic_id) write the number of NEET-level multiple-choice questions asked for, each with exactly 4 options, one correct answer and a 1-2 sentence explanation. Mix direct questions with a couple of tricky ones, as in the real paper. Questions must be answerable in about a minute, without a diagram or a calculator. Do not repeat the earlier questions listed. A second examiner will re-solve every question and discard any that disagree with your key, so prefer a simpler question you are certain about over a clever one you are not.

{PLAIN_TEXT_RULE}"""


def make_mock(topics: list[dict], total: int) -> tuple[list[dict], bool]:
    """topics: [{id, subject, chapter, concept, mistake_snippets, prior}]. Returns (questions, verified).
    Each question carries topic_id. Questions the checker disagrees with are dropped."""
    import math
    import random

    per = min(5, max(2, math.ceil(total * 1.3 / len(topics))))
    if settings.ai_mode == "mock":
        qs = [_mock_pack(t)["questions"][i % 3] | {"topic_id": t["id"]} for i in range(per) for t in topics]
        return _pick_mock(qs, total, topics), True
    lines = []
    for t in topics:
        snippets = " || ".join(m[:160] for m in t["mistake_snippets"][:3]) or "(none)"
        prior = " || ".join(p[:100] for p in t.get("prior", [])[-4:]) or "(none)"
        lines.append(f"topic_id={t['id']} | {t['subject']} > {t['chapter']} > {t['concept']} | write {per} questions\n"
                     f"  her mistakes: {snippets}\n  earlier questions to avoid: {prior}")
    good: list[dict] = []
    for attempt in range(2):
        raw = _run_tool(MOCK_SYSTEM, [{"type": "text", "text": "\n\n".join(lines)}], MOCK_TOOL, max_tokens=7000)
        valid_ids = {t["id"] for t in topics}
        cands = []
        for q in (raw.get("questions") or [])[:total * 3]:
            c = _clean_question(q)
            if c and q.get("topic_id") in valid_ids:
                cands.append(c | {"topic_id": q["topic_id"]})
        if not cands:
            continue
        flags = verify_questions(cands)
        if flags is None:
            log.warning("Answer check unavailable; serving unverified mini-mock")
            return _pick_mock(cands, total, topics), False
        good += [q for q, ok in zip(cands, flags) if ok]
        if len(good) >= total:
            break
    if len(good) < max(4, total // 2):
        raise AIError("Could not build a reliable mini-mock right now. Please try again in a minute.")
    return _pick_mock(good, total, topics), True


def _pick_mock(qs: list[dict], total: int, topics: list[dict]) -> list[dict]:
    """Round-robin across concepts so every weak spot is tested, then mix the order like a real paper."""
    import random

    by: dict[int, list[dict]] = {t["id"]: [] for t in topics}
    for q in qs:
        by[q["topic_id"]].append(q)
    out: list[dict] = []
    while len(out) < total and any(by.values()):
        for t in topics:
            if by[t["id"]] and len(out) < total:
                out.append(by[t["id"]].pop(0))
    random.Random(sum(q["topic_id"] * 31 + len(q["q"]) for q in out)).shuffle(out)
    return out


# ---------------------------------------------------------------- 3. monthly notebook notes
NOTEBOOK_TOOL = {
    "name": "record_notebook",
    "description": "Revision notes for each topic in the student's monthly notebook.",
    "input_schema": {
        "type": "object",
        "properties": {
            "topics": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "key_points": {"type": "array", "items": {"type": "string"}},
                        "formulas": {"type": "array", "items": {"type": "string"}},
                        "tip": {"type": "string"},
                    },
                    "required": ["id", "key_points", "formulas", "tip"],
                },
            }
        },
        "required": ["topics"],
    },
}

NOTEBOOK_SYSTEM = f"""You compile a student's monthly NEET revision notebook. For each topic (by id) write 3-4 crisp key points, the key formulas if any, and one tip aimed at the mistakes she made. If existing notes are provided for a topic, keep them consistent and tighten them. Be accurate and NCERT-aligned.

{PLAIN_TEXT_RULE}"""


def summarize_notebook(topics: list[dict]) -> dict[int, dict]:
    if settings.ai_mode == "mock":
        return {t["id"]: _mock_pack(t) | {"questions": []} for t in topics}
    lines = []
    for t in topics:
        seed = t.get("seed") or {}
        lines.append(
            f"id={t['id']} | {t['subject']} > {t['chapter']} > {t['concept']}\n"
            f"  her mistakes: " + " || ".join(m[:160] for m in t["mistake_snippets"][:4]) + "\n"
            f"  existing notes: {'; '.join(seed.get('key_points', []))[:500] or '(none)'}"
        )
    raw = _run_tool(NOTEBOOK_SYSTEM, [{"type": "text", "text": "\n\n".join(lines)}], NOTEBOOK_TOOL, max_tokens=8000)
    out = {}
    for t in raw.get("topics") or []:
        if isinstance(t.get("id"), int):
            out[t["id"]] = {
                "key_points": [_s(p, 300) for p in t.get("key_points", [])[:6] if _s(p)],
                "formulas": [_s(f, 200) for f in t.get("formulas", [])[:8] if _s(f)],
                "tip": _s(t.get("tip"), 400),
            }
    return out


# ---------------------------------------------------------------- mock (dev/tests only)
def _mock_analyze(quick: bool = False, note: str = "") -> dict:
    base = {"her_answer": "B", "correct_answer": "C", "skipped": False, "confidence": "medium"}
    if quick:
        return {
            "title": "", "other_subject_count": 0, "note": "",
            "mistakes": [base | {
                "question_no": "", "question_text": (note.strip() or "Hybridisation of carbon in ethene?")[:300],
                "subject": "Chemistry", "chapter": "Hydrocarbons", "concept": "Hybridisation in alkenes",
                "cause": "concept_gap", "likely_reason": "Added by the student as a question she missed."}],
        }
    return {
        "title": "Mock NEET Test",
        "other_subject_count": 0,
        "note": "",
        "mistakes": [
            base | {"question_no": "3", "question_text": "Moment of inertia of a ring about its diameter? (A) MR^2 (B) MR^2/2 (C) MR^2/4 (D) 2MR^2",
                    "subject": "Physics", "chapter": "Rotational Motion", "concept": "Moment of inertia of a ring",
                    "cause": "formula_forgotten", "likely_reason": "Used the axis-through-centre value instead of the diameter value."},
            base | {"question_no": "9", "question_text": "Two rings of equal mass, one rotating about axis and other about diameter. Ratio of I?",
                    "subject": "Physics", "chapter": "Rotational Motion", "concept": "Moment of inertia of a ring",
                    "cause": "concept_gap", "likely_reason": "Perpendicular and parallel axis theorems seem mixed up."},
            base | {"question_no": "14", "question_text": "Force between two point charges is halved when distance is changed to?",
                    "subject": "Physics", "chapter": "Electrostatics", "concept": "Coulomb's law",
                    "cause": "calculation_slip", "likely_reason": "Likely squared the distance ratio incorrectly."},
            base | {"question_no": "112", "question_text": "Which enzyme joins Okazaki fragments?",
                    "subject": "Biology", "chapter": "Genetics and Evolution", "concept": "DNA replication enzymes",
                    "cause": "factual_recall", "likely_reason": "Confused DNA ligase with DNA polymerase."},
            base | {"question_no": "130", "question_text": "Site of gaseous exchange in human lungs?",
                    "subject": "Biology", "chapter": "Human Physiology", "concept": "Alveoli and gas exchange",
                    "cause": "misread_question", "likely_reason": "Possibly misread 'site' as 'pathway'."},
            base | {"question_no": "75", "question_text": "Which halogen has the highest electron gain enthalpy magnitude? (A) F (B) Cl (C) Br (D) I",
                    "subject": "Chemistry", "chapter": "Classification of Elements and Periodicity",
                    "concept": "Electron gain enthalpy of halogens", "cause": "factual_recall",
                    "likely_reason": "Assumed fluorine is highest, but chlorine is the exception."},
            base | {"question_no": "55", "question_text": "A convex lens of focal length 20 cm forms an image of... (skipped)",
                    "subject": "Physics", "chapter": "Optics", "concept": "Lens formula", "her_answer": "",
                    "skipped": True, "cause": "time_pressure", "likely_reason": "Left unattempted."},
        ],
    }


def _mock_pack(topic: dict) -> dict:
    c = topic["concept"]
    return {
        "key_points": [f"Core idea of {c}.", "Know the definition cold.", "Link it to one solved example."],
        "formulas": ["I = M R^2 (ring, centre axis)"] if topic.get("subject") == "Physics" else [],
        "tip": f"Read the question twice before choosing an option on {c}.",
        "questions": [
            {"q": f"Mock question {i + 1} on {c}?", "options": ["A1", "B2", "C3", "D4"], "answer": i % 4,
             "explanation": f"Because option {'ABCD'[i % 4]} is right."}
            for i in range(3)
        ],
    }
