# Finio Treasury: corporate mutual fund shortlisting (draft)

A decision-support tool for a mutual fund distributor working with corporate treasuries. It is not an investment
adviser, it places no orders, and it guarantees nothing. Rules produce the shortlist; AI only explains it.

**Full documentation:** [docs/Finio_Treasury_Documentation.pdf](docs/Finio_Treasury_Documentation.pdf) covers the user
inputs, engine rules, scoring, role of AI, data storage and the API with sample requests and responses.

## What changed in 2.0 (corporate)
- The retail planner (age, goals, SIP, cash-flow projections) was replaced by a corporate treasury shortlist.
- New cash horizon ladder, regular-plan-only screening and like-for-like scoring that ignores commission.
- New roles with maker-checker review and approval, execution record, monitoring, disclosures and release conditions.
- AI text is checked for figures and guarantee or adviser claims; the company name and PAN are not sent to it.
- Records created by the retail version are not shown in this one.

## Six stages
1. Corporate onboarding (checklist, authorised acknowledgement)
2. Treasury requirement assessment (cash ladder; payments due within 30 days stay in the bank)
3. Product suitability mapping (horizon, risk appetite and permitted categories)
4. Scheme shortlisting (regular growth plans, hard filters, like-for-like score, disclosures)
5. Client approval and execution (qualified review, authorised signatory, ARN-tagged transaction *recorded*)
6. Portfolio monitoring (data changes, review date, runway)

## Setup
Needs macOS or Linux with Python 3.13 and PostgreSQL. Ollama is optional. Create `.env` with at least:

    SOURCE_DATABASE_URL=postgresql+psycopg://USER:PASSWORD@HOST:5432/DBNAME   # fund data, only read
    ENGINE_DATABASE_URL=postgresql+psycopg://localhost/finio                  # records
    API_KEYS=KEY1:user1:preparer:acme,KEY2:user2:reviewer:dist,KEY3:user3:approver:acme
    APP_ENV=local

Use long random keys. `./start.sh` creates the virtual environment and local databases if they are missing.

## Run
    ./start.sh                               # http://localhost:5500
    .venv/bin/python -m pytest tests
    .venv/bin/python scripts/e2e_real.py     # check against live fund data

Fund data is read straight from SOURCE_DATABASE_URL (read-only), cached SNAPSHOT_TTL_SECONDS (600), and each pull is
saved locally so a record can be audited later.

## Configuration (`.env`, never commit it)
| Variable | Meaning |
|---|---|
| `API_KEYS` | `key:user:role:organisation`, comma separated. Roles: `preparer`, `reviewer`, `approver` |
| `DISTRIBUTOR_NAME`, `DISTRIBUTOR_ARN`, `DISTRIBUTOR_EUIN` | Registered identity. Shown as NOT CONFIGURED until set |
| `EMPANELLED_AMCS` | Comma separated AMC names or codes; others are excluded once set |
| `COMMISSION_FILE` | CSV with `amfi_code,trail_pct`. Used for disclosure only, never for ranking |
| `AI_ENABLED`, `AI_MODEL`, `AI_BASE_URL` | Optional local model (Ollama, `qwen2.5:7b-instruct`) |
| `APP_ENV=prod` | Refuses a draft policy, blocks release while any condition is open, hides local demo keys |

Maker-checker: the reviewer cannot be the preparer, and the signatory cannot be the preparer or reviewer.
Preparers and signatories see their organisation's records; reviewers see all. On your own machine (not prod) the page
offers a role switcher so one person can walk through the flow.

## Code
`finio/`: `engine.py` pipeline, `inputs.py` validation, `ladder.py` cash ladder, `universe.py` filters and score,
`policy.py` **draft** rules, `disclosures.py`, `workflow.py` stages and approvals, `snapshot.py` fund data,
`store.py` tables, `api.py`, `ai.py`, `agent.py` chat, `intake.py` Ask Agent, `report.py`, `static/index.html` UI.

## API
Send `X-API-Key` on all data endpoints. Details and samples are in the PDF; `/docs` serves the live schema.

| Method and path | Role | Purpose |
|---|---|---|
| `GET /health`, `/planning-defaults`, `/ui-config` | open | Health, form options, local demo keys |
| `POST /recommendations` | preparer | Create a shortlist |
| `GET /recommendations`, `/recommendations/{id}` | any | List and read records |
| `POST /recommendations/{id}/review` | reviewer | Qualified review |
| `POST /recommendations/{id}/approve` | approver | Client approval |
| `POST /recommendations/{id}/execution` | preparer, approver | Record the transaction |
| `GET /recommendations/{id}/monitor`, `/report` | any | Monitoring check, HTML report |
| `POST /recommendations/{id}/explain`, `/chat` | any | AI summary and questions |
| `POST /intake/turn` | any | Ask Agent step |
| `DELETE /me/data` | any | Erase own drafts |

## Not covered yet
- **Policy is a draft** (`finio/policy.py`): category mapping, limits and weights need compliance approval.
- **Half the scoring weight has no data**: credit quality, liquidity and manager track record are not scored and the
  reviewer must check them. Duration uses 3-year NAV volatility as a stand-in.
- Credit preference "high quality" and "as per policy" behave the same; only "government securities only" filters.
  Monthly operating expenditure is recorded but not used. Redemption need only adds a warning for "same day".
- No commission data, AMC empanelment list or distributor identity is supplied.
- No KYC verification, document upload, e-signature, transaction platform link or scheduled alerts: onboarding is a
  self-declared checklist and monitoring runs when opened.
- Records are never auto-deleted once in review; set up backups and retention (policy says 8 years) before use.
- The regulatory requirements themselves have not been independently verified. Get a legal opinion before use.
