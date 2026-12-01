# Adaptive Interview Agent

Practice screening interviews for a real job. Paste a job description, and the agent interviews you out loud, then gives a pass/fail verdict and specific feedback.

- **Real questions** — searches the web for questions candidates recently reported being asked at that company,
  blends them with questions generated from the job description, and shows where each came from.
- **Voice or text** — questions are spoken via ElevenLabs; answer by speaking or typing.
- **Tracks improvement** — past attempts are saved per job, and practicing again is judged against your last attempt.

![Agent and persistence architecture](docs/Agentic%20Architecture.svg)

## Technical highlights

- **LangGraph state machine with human-in-the-loop** — the graph pauses on `interrupt()` for each answer and resumes
  on the next API call, so the interview runs across stateless HTTP requests.
- **Two-tier memory on Postgres** — a checkpointer makes in-progress interviews survive server restarts; a long-term
  store keeps past attempts per user and job, which the judges use to score improvement.
- **Grounded web research** — Claude's server-side web search finds reported questions; each one is kept only if its
  source URL actually came back from search and it's under 24 months old. Results are cached for 7 days.
- **Model routing by task** — Opus for research, Haiku for question generation, and two Sonnet judges (feedback and
  pass/fail) running in parallel.
- **Structured outputs and prompt caching** — every model call returns schema-validated JSON, and inputs reused across
  calls are cached.
- **Graceful degradation** — if research fails, questions come from the job description alone; if text-to-speech
  fails, the question stays on screen.

Built with FastAPI, LangGraph, Claude, PostgreSQL, React + TypeScript, and ElevenLabs.

## Setup

Requires Python >=3.11, [uv](https://docs.astral.sh/uv/), Node.js, and Docker.

Create a `.env` with `ANTHROPIC_API_KEY`, `ELEVENLABS_API_KEY`, `DATABASE_URL`, and `POSTGRES_USER` /
`POSTGRES_PASSWORD` / `POSTGRES_DB`.

```bash
docker compose up -d                  # Postgres
uv sync
uv run fastapi dev backend/main.py    # API on :8000

cd frontend && npm install && npm run dev   # UI on :5173
```

## Work in progress

- **Evals** — measuring question quality and how consistent the judges' verdicts are.
- **Guardrails** — prompt-injection defense for the judges, input limits, and filtering out inappropriate interview
  questions.
