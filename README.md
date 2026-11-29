# Finio AI — Mutual Fund Portfolio Recommendation Engine (V1)

Deterministic, auditable engine: validated inputs -> monthly cash-flow ledger -> risk profile -> base/adverse
feasibility (with funding-gap solver) -> category allocation -> fund eligibility/scoring -> constraint checks.
AI never overrides rules; explanations are templated from validated results.

## Layout
- `finio/engine.py` pipeline · `cashflow.py` ledger · `feasibility.py` scenarios + gap solver · `risk.py`
- `universe.py` eligibility + score · `allocation.py` construction + final constraints · `policy.py` **draft** policy bundle
- `snapshot.py` reads the Finio Supabase DB **read-only** and pins a snapshot · `store.py` engine-owned local tables
- `api.py` FastAPI · `report.py` downloadable HTML summary

## Run
    .venv/bin/python scripts/build_snapshot.py     # pin fund data (read-only on source DB) into local Postgres
    .venv/bin/python scripts/demo_run.py           # sample run on real data
    .venv/bin/uvicorn finio.api:app --port 5500    # API (X-API-Key header, see .env API_KEYS)
    .venv/bin/python -m pytest tests               # acceptance suites

## Before production
Policy values are placeholders (`status: draft`); with `APP_ENV=prod` the engine refuses to run until a bundle with
`status: approved` is deployed. Approve: questionnaire, universe, assumptions, adverse scenario, reserve policy,
limits, scoring weights, freshness thresholds, tax treatment, rounding tolerance, lock-in fallback.

## Optional local AI (free, open source, via Ollama)
Adds (1) a plain-language summary and (2) verified gap-closing options. It never changes engine numbers:
every number in the AI text must appear in the facts supplied, and every AI-proposed option is re-run through
the full engine; unverifiable output is dropped and standard text / the engine's own solver is used instead.

    brew install ollama && ollama serve        # or open the Ollama app
    ollama pull qwen2.5:7b-instruct            # ~4.7 GB; fits easily in 18 GB RAM

Env (optional, in `.env`): `AI_MODEL=qwen2.5:7b-instruct`, `AI_BASE_URL=http://localhost:11434`, `AI_ENABLED=false` to switch off.

## Data source
The app reads fund data straight from the source Postgres (SOURCE_DATABASE_URL, read-only). The pull takes ~15s, so it is reused for SNAPSHOT_TTL_SECONDS (default 600). Each pull is saved in the local engine DB so recommendations stay reproducible/auditable; if the source is unreachable the last saved copy is used and a message says so.

## Chat about a recommendation
`POST /recommendations/{id}/chat` ({"message", "history"}) powers the "Ask about this recommendation" card. A local-model agent (Ollama) starts with the inputs and plan in context and may call read-only tools: get_plan_details, get_scheme, why_excluded, what_if (re-runs the real engine, never saved). Numbers in the final answer must appear in the context/tool results, else it retries once and then shows the raw engine findings. Needs Ollama; without it the card says so.
