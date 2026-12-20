# Sudhaar – NEET Mistake Notebook

Upload a NEET test result → AI finds *why* each mark was lost (chapter, concept, cause) → a 15-minute fix today → quick re-checks on day 7, 14 and 21 → a monthly "Mistake Notebook" PDF.

Web app, mobile-first. FastAPI + Postgres. AI via the Anthropic API (Claude, with vision/PDF reading).
WhatsApp is **not** included yet; reminders live in the app (the "Today" page).
.....
## What's in v1

| Feature | Where |
|---|---|
| Sign up / log in, under-18 guardian consent, delete-my-data | `routes.py`, `privacy.html` |
| Upload screenshots/PDF → mistakes (Physics, Chemistry, Biology) | `ai.analyze_test`, `routes.process_test` |
| Cause tags + one-tap correction | `test.html`, `/mistakes/{id}/cause` |
| Learn & fix, Day 7 / 14 / 21 checks, retry if she struggles | `scheduler.py`, `revisit*.html` |
| Daily cap (default 3 tasks) so it never becomes a backlog | `scheduler.due_reviews` |
| Monthly notebook PDF | `pdfgen.py`, `/notebook/YYYY-MM.pdf` |
| Repeat-error tracking (the north-star metric) | `Topic.repeat_count`, shown on Today |
| Marks report: marks lost by cause, subject, chapter (+4 / -1 maths) | `report.py`, `/report`, `test.html` |
| Quick add: one question photo or text into the same loop | `/quick`, `ai.analyze_test(mode="quick")` |
| Answer check: a second AI pass re-solves generated questions, disagreements are dropped | `ai.verify_questions`, `ai.make_pack` |
| Weak-spot mini-mock: timed, CBT-style palette, +4/-1, feeds the schedule | `/mock`, `MockSession`, `ai.make_mock` |

Uploaded files are **not stored**: they are read by the AI in a background job and dropped.

## Run locally

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # then edit
export $(grep -v '^#' .env | xargs)
AI_MODE=mock uvicorn app.main:app --reload     # no API key needed, fake AI data
# or with a real key:
ANTHROPIC_API_KEY=sk-ant-... uvicorn app.main:app --reload
```
Open http://localhost:8000. Tests: `pytest -q` (uses the mock AI).

## Deploy on Vercel

Vercel auto-detects the FastAPI app at `app/main.py` (no `vercel.json` needed).

1. **Database first.** Vercel has no local disk, so you need hosted Postgres: add Neon from Vercel's Storage/Marketplace tab, or use Supabase or any Postgres. Use the **pooled** connection string.
2. Push this repo to GitHub, then in Vercel: **Add New → Project → import the repo**.
3. Set these environment variables (Project → Settings → Environment Variables):
   - `APP_ENV` = `production`
   - `SECRET_KEY` = a long random string
   - `DATABASE_URL` = your Postgres connection string
   - `ANTHROPIC_API_KEY` = your Anthropic API key
4. Deploy, open the URL, sign up and upload a real test screenshot.

How the app adapts to Vercel (it detects `VERCEL=1` automatically):
- **Analysis runs inside the upload request** (the student waits up to ~a minute on the upload button) instead of in a background task, because work after the response can be cut off on serverless.
- **Screenshots are shrunk in the browser** before upload, and total upload is capped at 4 MB, because Vercel limits request bodies to about 4.5 MB. PDFs over the cap are rejected with a clear message.
- Connections are not pooled in the app (`NullPool`); rely on your provider's pooler.
- Static files are served from `public/static/` by Vercel's CDN.
- Function time limits apply (check your plan's current max duration; analysis normally takes 20 to 60 seconds). Vercel's Hobby plan is meant for personal, non-commercial use, so check their terms before a public launch.

Not yet verified on a live Vercel deployment: the local tests run the same code in Vercel mode, but the first real deploy may need small tweaks.

## Deploy (Render, ~10 minutes)

1. Push this repo to GitHub.
2. In Render: **New → Blueprint**, pick the repo. `render.yaml` creates the web service and a Postgres database.
3. Set `ANTHROPIC_API_KEY` in the service's environment. (`SECRET_KEY` is generated for you.)
4. Open the URL, sign up, upload a real test screenshot.

Check Render's current plan limits before launch: some free tiers sleep when idle or limit database life, which matters for reminders.
Any host that runs `uvicorn app.main:app` and gives you a Postgres `DATABASE_URL` works.

## Environment variables

| Name | Purpose | Default |
|---|---|---|
| `ANTHROPIC_API_KEY` | AI calls (Claude) | – (set this or `GEMINI_API_KEY` in production) |
| `GEMINI_API_KEY` | AI calls via Google AI Studio (used when no Anthropic key is set, or `AI_PROVIDER=gemini`) | – |
| `GEMINI_MODEL` | Gemini model name | `gemini-3.5-flash-lite` |
| `AI_MODEL` | Model id | `claude-sonnet-5-5` |
| `AI_MODE` | `mock` = fake AI for dev/tests only | empty |
| `SECRET_KEY` | Session signing | required when `APP_ENV=production` |
| `DATABASE_URL` | Postgres URL | local SQLite file |
| `APP_ENV` | `production` turns on secure cookies | development |
| `APP_NAME` | Product name shown in the UI | Sudhaar |
| `DAILY_REVIEW_CAP` | Max revision tasks shown per day | 3 |
| `UPLOADS_PER_DAY` | Upload limit per student per 24h (controls AI cost) | 5 |
| `APP_TZ` | Timezone for "today" | Asia/Kolkata |

## Known limits (be honest about these at launch)

- **Cause tags are best guesses** from a screenshot (no timing data). The UI says so and lets students correct them.
- **AI practice questions and notes can be wrong.** There is a "flag a wrong question" button (`Review.flagged`); review flagged items, and consider sourcing questions from a vetted bank.
- **Screenshots with diagrams/equations** are read less reliably than text-heavy ones.
- **Marks lost are estimates**: built from the mistakes the AI could read, assuming +4 / -1 marking. Quick-added questions are excluded.
- **Syllabus list** in `app/data/neet.json` is a unit/chapter grouping: verify it against the current official NEET UG syllabus.
- Tables are created on startup (`create_all`) and missing columns are added in place (`db.add_missing_columns`). Adopt Alembic before any rename, drop or type change.
- Login throttling is in-memory (per instance). Fine for one instance; use Redis if you scale out.
- Background analysis runs in-process. If the server restarts mid-analysis the student sees "failed" and re-uploads. A job queue is the next step if volume grows.
- The privacy page is a plain-language draft. Have it reviewed (India's DPDP Act has rules for children's data) before a public launch.

## Next: WhatsApp

Reminders are already computed per student per day (`scheduler.due_reviews`). Adding WhatsApp = (1) store a verified phone number + opt-in, (2) a daily job that sends "Today's tasks" via the Meta WhatsApp Cloud API using an approved template, (3) optionally accept test photos on WhatsApp. No change to the core logic.

## Layout

```
app/
  main.py        app + middleware        routes.py     all HTTP routes   (static files: public/static/)
  ai.py          every AI call + mock    scheduler.py  spaced-revision logic
  models.py      tables                  pdfgen.py     notebook PDF
  syllabus.py    chapter mapping         templates/ static/ data/
tests/           pytest (mock AI)
```
