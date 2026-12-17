# PULSE

**Merchant analytics and incident investigation**

[![Investigation CI](https://github.com/Krishna0659/PULSE-/actions/workflows/investigation.yml/badge.svg?branch=main)](https://github.com/Krishna0659/PULSE-/actions/workflows/investigation.yml)
[Quick start](#quick-start) · [Architecture](#architecture) · [Investigation workflow](#investigation-workflow) · [Benchmarks](#benchmarks) · [API](#investigation-api) · [Operations](#operations)

PULSE helps merchants investigate changes in transaction volume, revenue, refunds and payment failures. The React dashboard displays merchant metrics, classifications and alerts. A separate FastAPI service runs a checkpointed LangGraph investigation, records the evidence behind each recommendation and pauses for a reviewer before creating a sandbox ticket.

**Example.** A Saturday with 60 transactions may look typical against a weekday average but unusually quiet for a Saturday. PULSE compares the count with earlier Saturdays, checks the merchant profile, retrieves the seasonal policy and records the supporting scores. The reviewer can reject the recommendation or approve one local mock ticket.

> **Scope** · The dashboard and investigation API run separately. PULSE has no action that moves money, restricts accounts or opens a production ticket. The published investigation results use synthetic data and offline execution.

| Verified result | Evidence |
| --- | --- |
| **94.58%** correct tool selection, up from **81.67%** | [227 of 240 cases on seed 42](investigation/graph.jsonl) |
| **94.17%** correct tool selection on a second seed | [226 of 240 cases on seed 2027](investigation/seed-2027-graph.jsonl) |
| **0** ticket attempts before approval across 480 cases | [First run](investigation/results.json) · [Second run](investigation/seed-2027-results.json) |
| **19** tests passed, image built and authenticated endpoint exercised | [Verified CI run](https://github.com/Krishna0659/PULSE-/actions/runs/50116718005) |

## Quick start

Use Python 3.12 from the repository root. The tests and offline benchmarks require no API keys, database server or cloud account.

```sh
git clone https://github.com/Krishna0659/PULSE-.git
cd PULSE-
python -m venv .venv
source .venv/bin/activate
python -m pip install -r investigation/requirements.txt
python -m pytest -q investigation
python -m investigation.evaluate --csv
python -m investigation.evaluate --seed 2027
```

On Windows PowerShell, activate the environment with `.\.venv\Scripts\Activate.ps1`. The evaluator writes `synthetic.csv` when requested and regenerates the corresponding summaries and per-case logs in [investigation/](investigation/). Timing values vary by machine.

### Run a sandbox investigation

The following POSIX shell example uses Docker Compose, OpenSSL and Python. It creates temporary credentials for a local demonstration. Keep operator and reviewer credentials with separate people outside the demo.

```sh
export MERCHANT_ID=$(python -c 'import uuid; print(uuid.uuid4())')
export OPERATOR_KEY=$(openssl rand -hex 32)
export REVIEWER_KEY=$(openssl rand -hex 32)
export GEMINI_API_KEY=''
export PULSE_POLL_SECONDS=0
docker compose -f compose.investigation.yml up --build -d
```

Once the service is ready, open [the local OpenAPI documentation](http://127.0.0.1:8010/docs) or submit a synthetic incident.

```sh
api=http://127.0.0.1:8010/incidents
RUN=$(curl -fsS "$api" -H "Authorization: Bearer $OPERATOR_KEY" \
  -H 'Content-Type: application/json' \
  -d "{\"merchant\":\"$MERCHANT_ID\",\"source\":\"synthetic\"}" \
  | python -c 'import json,sys; print(json.load(sys.stdin)["id"])')

curl -fsS "$api/$RUN" -H "Authorization: Bearer $REVIEWER_KEY" | python -m json.tool
```

Repeat the GET until the investigation reaches `waiting` or `complete`. Inspect `evidence.report`, the supporting observations and `audit`. Only a waiting incident accepts a decision. This example rejects the proposal. Setting `approve` to `true` authorizes a sandbox ticket.

```sh
curl -fsS "$api/$RUN/decision" -H "Authorization: Bearer $REVIEWER_KEY" \
  -H 'Content-Type: application/json' -d '{"approve":false}'
```

Use `docker compose -f compose.investigation.yml down` to stop the service. The named volume retains cases, so rerunning the same synthetic day returns the original incident.

## Architecture

The dashboard uses the existing gateway and six FastAPI services. The investigation API has its own authentication, queue and persistence. Its optional PostgreSQL reader imports transactions for one configured merchant without changing dashboard data.

```mermaid
flowchart TB
    subgraph dashboard[Merchant analytics]
        UI[React dashboard] --> GW[API gateway · 8000]
        GW --> Auth[Authentication]
        GW --> Ingest[CSV and simulation]
        GW --> Features[Daily features]
        GW --> Detect[Anomaly detection]
        GW --> Explain[Alert explanations]
        Auth -.-> Redis[(Redis)]
        Auth --> PG[(PostgreSQL)]
        Ingest --> PG
        Features --> PG
        Detect --> PG
        Explain --> PG
    end
    subgraph investigation[Investigation service · 8010]
        Input[CSV or synthetic stream] --> Data[Validation and scoring]
        API[Operator API] --> Data
        Data --> Jobs[Scheduled jobs]
        Jobs --> Agent[LangGraph worker]
        Agent <--> State[(SQLite checkpoints and audit)]
        Review[Reviewer API] --> State
        State --> Jobs
        Agent -->|Approved only| Ticket[Local mock ticket]
    end
    PG -->|Read-only import| Data
    Explain -.-> Gemini[Google Gemini]
    Agent -.->|Optional| Gemini
```

| Component | Responsibility |
| --- | --- |
| [Frontend](frontend/src/) | React, Tailwind CSS, Framer Motion and Recharts for merchant onboarding, transaction charts and alert review |
| [Gateway](backend/gateway-svc/) · [Auth](backend/auth-svc/) | HTTP routing, JWT sessions, OTP verification and rate limiting |
| [Ingestion](backend/ingestion-svc/) · [Features](backend/feature-svc/) | Transaction uploads, simulated streams and daily merchant aggregates |
| [Anomaly](backend/anomaly-svc/) · [Explain](backend/explain-svc/) | Existing business classifications, seasonal exceptions, Gemini explanations and rule fallback |
| [Investigation API](investigation/api.py) · [Agent](investigation/agent.py) | Scoped data access, scheduled jobs, dynamic tool selection, evidence checks and approval |
| [Pipeline](investigation/data.py) · [Evaluator](investigation/evaluate.py) | Synthetic labels, causal features, detector comparison and investigation trajectories |

## Investigation workflow

Each run carries its ID, a daily snapshot, collected evidence, selected tool, approval state and model usage counters. The planner revisits the available tools after each observation. The graph can run entirely offline.

```mermaid
flowchart TD
    Start([Incident queued]) --> Plan{Select next step}
    Plan -->|Missing evidence| Read[Run one eligible read tool]
    Read --> Plan
    Plan -->|Evidence complete| Verify[Verify observations and policy ID]
    Verify -->|Consistent| Report[Validate structured report]
    Verify -->|Inconsistent| Retry{Attempts left?}
    Retry -->|Yes| Resume[Resume from checkpoint]
    Resume --> Plan
    Retry -->|No| Failed([Failed])
    Report -->|Monitor| Done([Complete])
    Report -->|Review| Wait[Save checkpoint and pause]
    Wait --> Human{Reviewer decision}
    Human -->|Reject| Rejected([Rejected])
    Human -->|Approve| Gate[Recheck stored approval]
    Gate --> Ticket[Insert one mock ticket per run]
    Ticket --> Done
```

| Tool | Inputs and outputs |
| --- | --- |
| `history` → `detect` | Map five directional scores to metrics and identify the strongest deviation at or above 2.5. Lower scores produce `normal`. |
| `statistics` | Round the strongest score to three decimal places for the report. |
| `transactions` | Read transaction count and successful sales from the scoped snapshot for refund, decline or suspicious cases. |
| `profile` | Read observation date and synthetic provenance for seasonal, volume or suspicious cases. |
| `policy` | Rank six local example policies using TF-IDF cosine similarity. Return the best matching text and identifier. |
| `verify` → `report` | Recompute expected evidence and validate category, score, policy ID and `monitor` or `review` recommendation with Pydantic. |
| `ticket` | Require a stored approval and a running job. Insert a unique SQLite record keyed by run ID and return `MOCK-<run-id>`. |

**Optional Gemini integration.** With `GEMINI_API_KEY`, Gemini 3.5 Flash can prioritize eligible reads and draft a structured report from standardized evidence and retrieved policy text. The application determines mandatory evidence, validates model output and falls back to deterministic choices on invalid proposals. Neither policy text nor model output can grant approval or supply SQL.

## Data pipeline

```mermaid
flowchart LR
    Raw[Transactions] --> Clean[Validate and deduplicate]
    Clean --> Daily[UTC daily aggregates]
    Daily --> Past[Shifted historical baselines]
    Past --> Scores[Five directional scores]
    Scores --> Case[Investigation snapshot]
    Scores --> Eval[Offline detector comparison]
    Labels[Synthetic labels] -.->|Scoring only| Eval
```

1. **Validate inputs.** Provide one merchant and currency per CSV. Required columns are `id`, `ts`, `amount` and `status`. Status must be `success`, `failed`, `refunded` or `chargeback`. Naive timestamps use UTC. The pipeline counts missing fields, invalid timestamps and amounts, unsupported statuses and duplicate IDs. The first valid row per ID wins.
2. **Build historical baselines.** Pandas aggregates observed UTC days. Every baseline shifts observations before rolling. Missing days are skipped. A score requires at least 28 previous observations and four previous matching weekdays. Labels stay outside the feature matrix.
3. **Separate spikes from seasonal dips.** An Anscombe square-root transform stabilizes count variance. The current count is compared with the median of up to 12 prior matching weekdays. The interquartile range of 56 past residuals estimates dispersion, with shrinkage toward unit Poisson noise. Positive deviations indicate spikes and negative deviations indicate shortfalls.
4. **Measure other signals.** Refund and failure shares use signed binomial deviance adjusted for excess variability. Rate and average ticket baselines use up to 84 prior days. Revenue decline uses the stronger drop in average ticket size or weekday-adjusted successful sales.
5. **Create a case.** The API snapshots the latest observed day. Severity is low below 2.5, medium from 2.5 and high from 4. Scheduled PostgreSQL scans enqueue scores of 2.5 or higher. Manual submissions also support normal cases.

## Benchmarks

Each seed generates 400 synthetic days. Seed 42 produced 29,398 transactions and seed 2027 produced 29,043. Training ends June 8, 2024. Each chronological evaluation covers 240 subsequent days with **100 injected anomalies and 140 normal days**. Seed 42 informed calibration. Seed 2027 changes the random draws while keeping the same generator and injection schedule.

### Investigation results

![Correct tool selection before and after calibration. Seasonal matches rose from 25% to 75% and volume matches from 45% to 85%.](docs/tool-selection.svg)

The graph matched the expected tools in **227 of 240 cases** on seed 42. The 95% target requires 228. The largest gains were seasonal dips and volume spikes. False alarms rose from one to three on the 140 normal days.

| Scenario | Expected optional reads | [Original 42](https://github.com/Krishna0659/PULSE-/blob/86ae4794dd49e353b3bcfa3787111a68864c9ecf/investigation/graph.jsonl) | [Revised 42](investigation/graph.jsonl) | [Seed 2027](investigation/seed-2027-graph.jsonl) |
| --- | --- | ---: | ---: | ---: |
| Seasonal dip | Profile | 5/20 | 15/20 | 12/20 |
| Volume spike | Profile | 9/20 | 17/20 | 18/20 |
| Refund activity | Transactions | 14/20 | 19/20 | 20/20 |
| Suspicious activity | Both | 14/20 | 19/20 | 20/20 |
| Revenue decline | Transactions | 15/20 | 20/20 | 20/20 |
| Normal traffic | Neither | 139/140 | 137/140 | 136/140 |
| **Exact tool match** | | **81.67%** | **94.58%** | **94.17%** |

On seed 42, the graph missed five seasonal dips, three volume spikes and one refund event. It classified one suspicious event as a decline. Two normal days triggered seasonal alerts and one triggered a suspicious activity alert.

| Offline approach | Seed | Category accuracy | Completion | Valid reports | Grounded | Unsupported | P50 / P95 (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Rules](investigation/rules.jsonl) | 42 | 92.92% | 100% | 100% | 95.42% | 4.58% | 0.009 / 0.012 |
| [Graph](investigation/graph.jsonl) | 42 | 94.58% | 100% | 100% | 100% | 0% | 14.11 / 16.69 |
| [Rules](investigation/seed-2027-rules.jsonl) | 2027 | 94.17% | 100% | 100% | 96.67% | 3.33% | 0.009 / 0.011 |
| [Graph](investigation/seed-2027-graph.jsonl) | 2027 | 94.17% | 100% | 100% | 100% | 0% | 15.88 / 26.61 |

**How to interpret the numbers**

- Tool selection compares the exact set of optional reads recorded in the audit trail with the set expected for the injected label. Two categories can require identical tools. Category accuracy is scored separately.
- Completion means a valid report at the expected stopping point, including a pause for review. Latency excludes human wait time. All 480 graph cases respected the approval boundary, with zero unauthorized ticket attempts or writes. Separate tests cover approval, rejection and replay.
- Grounding checks agreement with the deterministic reference used by the verifier. Unsupported reports are valid reports that fail this check. This measures internal consistency and cannot establish independent factual accuracy.
- Rules trigger above 3. The graph triggers at 2.5 or higher. This difference limits conclusions about orchestration alone. Both offline approaches used zero model tokens and incurred zero model API cost.
- **Live Gemini and the single-prompt baseline remain unmeasured.** With authorized credentials, `python -m investigation.evaluate --live` runs the paid comparison and saves separate `live-` files. Set `USD_PER_MILLION` for blended cost estimates. Failed requests may lack token counts.

### Anomaly detection results

![F1 for four detectors on both seeds. Local Outlier Factor leads at 0.926 and 0.916.](docs/detector-f1.svg)

**Local Outlier Factor had the highest F1 on both seeds.** Z-score produced no false positives in either holdout. CUSUM flagged 88.57% and 98.57% of normal days at this threshold, making it unsuitable for automated escalation without recalibration.

| Detector | Seed | Precision | Recall | F1 | AP | False positive rate | ms/day |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Local Outlier Factor | 42 | 0.978 | 0.880 | **0.926** | 0.972 | 1.43% | 0.00595 |
| Local Outlier Factor | 2027 | 0.967 | 0.870 | **0.916** | 0.979 | 2.14% | 0.00832 |
| Z-score | 42 | 1.000 | 0.730 | 0.844 | 0.980 | 0.00% | 0.000023 |
| Z-score | 2027 | 1.000 | 0.820 | 0.901 | 0.988 | 0.00% | 0.000032 |
| CUSUM | 42 | 0.415 | 0.880 | 0.564 | 0.445 | 88.57% | 0.000121 |
| CUSUM | 2027 | 0.418 | 0.990 | 0.588 | 0.439 | 98.57% | 0.000128 |
| Isolation Forest | 42 | 0.971 | 0.340 | 0.504 | 0.903 | 0.71% | 0.03172 |
| Isolation Forest | 2027 | 0.933 | 0.280 | 0.431 | 0.890 | 1.43% | 0.06133 |

All four detectors use identical directional features, dates and a cutoff at the 97th percentile of each detector's training scores. CUSUM uses one-sided drift of 0.75. Local Outlier Factor runs in novelty mode. AP denotes average precision, a stepwise summary of the precision–recall curve. Batch scoring time per day excludes training and preprocessing.

The offline comparison scores binary anomaly detection. The investigation graph uses the strongest directional score to choose a category and tools. The benchmark winner does not automatically replace the dashboard detector or graph logic.

[Seed 42 metrics](investigation/results.json) · [Seed 2027 metrics](investigation/seed-2027-results.json) · [Evaluation code](investigation/evaluate.py)

## Investigation API

Send `Authorization: Bearer <key>` with each request. The operator submits cases and retries failed jobs. The reviewer records a decision. Either can inspect incidents for the configured merchant.

| Method and path | Access | Behavior |
| --- | --- | --- |
| `POST /incidents` | Operator | Accept merchant UUID, source, optional CSV text and delay. Return HTTP 202, incident ID and quality counts. |
| `GET /incidents` | Either | List the most recent 100 cases with source, date, severity and status. |
| `GET /incidents/{id}` | Either | Retrieve evidence, recommendation, decision and ordered audit events. |
| `POST /incidents/{id}/decision` | Reviewer | Accept one strict boolean `approve` while waiting. Repeated or out-of-state decisions return 409. |
| `POST /incidents/{id}/retry` | Operator | Requeue a failed run from its saved checkpoint. |

| Source | Contract |
| --- | --- |
| `synthetic` | Generate a fixed 161-day demonstration locally. This is separate from the 400-day benchmark. |
| `csv` | Supply CSV text in `csv` up to 3,000,000 characters. The uploader is responsible for provenance. |
| `pulse` | Read the configured merchant's prior 90 UTC days, excluding today. Reject more than 100,000 transactions. |

## Operations

### Configuration

| Environment variable | Purpose |
| --- | --- |
| `MERCHANT_ID` | Required merchant UUID. Use a separate service instance and SQLite volume per merchant. |
| `OPERATOR_KEY`, `REVIEWER_KEY` | Required distinct secrets of at least 32 characters each. Inject them at runtime and keep them out of the frontend. |
| `DB_PATH` | Defaults to `pulse.sqlite` locally. [Investigation Compose](compose.investigation.yml) uses `/state/pulse.sqlite` on a named volume. |
| `PULSE_READ_DSN` | Dedicated read-only PostgreSQL role with SELECT on `merchants` and `transactions`. Use a hostname reachable from the service. |
| `PULSE_POLL_SECONDS` | Defaults to 0, which disables polling. Set 300 for five-minute scans of the latest observed closed day. Minimum enabled interval is 60 seconds. |
| `GEMINI_API_KEY`, `USD_PER_MILLION` | Optional Gemini access and estimated blended price per million reported tokens. |

### Reliability and security

- **Scheduling and deduplication.** A request can specify `delay` from 0 to 86,400 seconds. The first snapshot for a merchant, source and UTC day wins. The worker retries failed jobs with exponential backoff for up to three attempts. Startup requeues interrupted jobs.
- **Action controls.** A reviewer decision resumes the checkpoint. The ticket adapter independently checks the stored approval and inserts one unique record per run. Retrieved text cannot authorize a write.
- **Resource limits.** The API allows 60 requests per minute per key. PostgreSQL reads bind the merchant UUID, run in a read-only transaction and use a five-second statement timeout. LangGraph limits each invocation to 24 steps.
- **Model budgets.** The agent limits calls to four, request bodies to 4,500 serialized characters and output to 512 tokens per call. The 6,000-token cutoff is checked after responses. HTTP operations have a ten-second timeout.
- **Observability.** OpenTelemetry spans identify the run and node. SQLite events record tool durations, retries, approval decisions, outcomes, token use and estimated cost when configured. Configure a tracer provider and exporter for remote collection. Protect checkpoints and audit history because they contain business aggregates.

### Verification and deployment boundaries

[GitHub Actions](.github/workflows/investigation.yml) installs pinned dependencies, runs the [test suite](investigation/test_workflow.py), regenerates the seed 42 benchmark, checks safety and accuracy regressions, builds the [Docker image](investigation/Dockerfile), exercises an authenticated endpoint and uploads results. CI enforces a 94% selection floor and scenario-specific minimum counts. The engineering target remains 95%.

The service uses a single serialized worker and SQLite. Slow provider calls can delay reads. Before external exposure, add TLS, ingress body limits, identity-based reviewer access, protected storage and network controls. Live PostgreSQL ingestion, remote trace export and cloud deployment remain unverified.

<details>
<summary>Run the original merchant dashboard separately</summary>

The [dashboard stack](docker-compose.yml) exposes the React UI on port 3000 and the gateway on port 8000. Configure the database, JWT secret, Redis and authentication provider in `backend/.env`. Gemini explanations are optional.

```sh
cp backend/.env.example backend/.env
# Set local configuration and secrets before starting services.
docker compose --env-file backend/.env up --build -d
docker compose --env-file backend/.env down
```

Windows users can also inspect [start_all.bat](start_all.bat) and [start_all.ps1](start_all.ps1). The existing auth code expects phone OTP while parts of the signup flow, migrations and root Compose configuration refer to email or SMTP. Reconcile these settings before relying on signup. The independent investigation API does not use this authentication flow.

</details>

[Engineering audit](AUDIT.md) · [Database migrations](backend/db/migrations/) · [Backend guide](backend/README.md)
