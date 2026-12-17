# PULSE investigations and merchant analytics

The investigation API runs beside the existing dashboard. It can open a local mock ticket after a reviewer approves. It has no payment, account restriction or production ticket connector. See [the baseline audit](AUDIT.md) and [measured results](investigation/results.json).

```mermaid
flowchart LR
  React --> Gateway --> Auth
  Gateway --> Ingestion --> PostgreSQL
  Gateway --> Features --> PostgreSQL
  Gateway --> Anomaly --> Features
  Gateway --> Explain --> Anomaly
  PostgreSQL -->|read only| Pipeline
  CSV --> Pipeline
  Simulator --> Pipeline
  Pipeline --> Queue --> LangGraph
  LangGraph <--> SQLite
  LangGraph <--> Gemini
  Reviewer --> API --> Queue
  LangGraph --> MockTickets
```

## Run the investigation service

From the root in a fresh Python 3.12 environment, run the following. The evaluation needs no credentials.

```sh
python -m pip install -r investigation/requirements.txt
python -m pytest -q investigation
python -m investigation.evaluate --csv
```

For a local synthetic demonstration in a POSIX shell use the following. Use separate secret holders for real reviews.

```sh
export MERCHANT_ID=$(python -c 'import uuid;print(uuid.uuid4())')
export OPERATOR_KEY=$(openssl rand -hex 32)
export REVIEWER_KEY=$(openssl rand -hex 32)
docker compose -f compose.investigation.yml up --build -d
# Alternatively run uvicorn investigation.api:factory --factory --port 8010 --no-access-log
api=http://127.0.0.1:8010/incidents
curl -fsS -H "Authorization: Bearer $OPERATOR_KEY" -H 'Content-Type: application/json' \
  -d "{\"merchant\":\"$MERCHANT_ID\",\"source\":\"synthetic\"}" "$api"
curl -fsS -H "Authorization: Bearer $REVIEWER_KEY" "$api"
```

Copy the returned id into RUN and inspect the evidence before deciding. This example rejects the ticket. An approved review uses the boolean true.

```sh
curl -fsS -H "Authorization: Bearer $REVIEWER_KEY" "$api/$RUN"
curl -fsS -H "Authorization: Bearer $REVIEWER_KEY" -H 'Content-Type: application/json' \
  -d '{"approve":false}' "$api/$RUN/decision"
```

| Endpoint | Access and behavior |
| --- | --- |
| POST /incidents | Operator submits merchant UUID, source synthetic, csv or pulse, optional delay of 0–86400 seconds and csv string for CSV. Returns 202, id and quality counts. First snapshot wins per merchant, source and UTC day. |
| GET /incidents | Either credential lists latest 100 jobs. |
| GET /incidents/{id} | Either reads status, severity, source, decision, evidence and event history. |
| POST /incidents/{id}/decision | Reviewer only. Accepts one boolean approve while waiting. Conflicts return 409. |
| POST /incidents/{id}/retry | Operator requeues a failed run from its checkpoint. |

For PULSE import set MERCHANT_ID to an existing merchant and PULSE_READ_DSN to a dedicated PostgreSQL role with SELECT on merchants and transactions only. Use a reachable database hostname. Queries bind the merchant UUID, run read-only in UTC with a five-second statement timeout and reject over 100,000 rows. Set PULSE_POLL_SECONDS to 300 for periodic investigation of the latest observed closed day in the prior 90 days if the strongest score reaches 2.5. Polling defaults off. High severity starts at 4. Missing days are skipped. This scan runs independently of legacy alert classifications.

## Agent graph and tool contracts

```mermaid
flowchart TD
  Incident --> Plan
  Plan -->|choose eligible read| Read[History / detect / statistics / profile / transactions / policy]
  Read --> Plan
  Plan -->|evidence complete| Verify --> Report
  Report -->|monitor| Done
  Report -->|review| Pause[Checkpoint and interrupt]
  Pause -->|reject| Rejected
  Pause -->|approve| Ticket --> Done
```

A typed state holds run id, immutable snapshot, selected tool, evidence, budgets and approval. History maps five scores to named metrics. Detect picks the strongest directional deviation. Statistics rounds its score. Transactions returns daily count and successful sales for refunds, suspicious activity or decline. Profile returns observation day and synthetic flag for seasonal, volume or suspicious cases. These tools read the scoped snapshot built at ingestion. Policy retrieves one of six example instructions with TF-IDF cosine similarity. Verify recomputes evidence before Report emits category, score, policy id and recommendation. Ticket checks durable approval again and inserts a unique mock record by run id.

With GEMINI_API_KEY, Gemini 3.5 Flash can prioritize eligible reads and produce a structured recommendation from standardized metrics and retrieved text. Only allowlisted choices are accepted. Deterministic rules replace invalid or conflicting proposals. Without credentials all selection and reporting are deterministic. The model cannot provide approval or SQL. Treat policy text as untrusted. A model can reorder reads but cannot change the required evidence or override the verified classification.

## Pipeline and evaluation

CSV requires id, ts, amount and status (success, failed, refunded or chargeback) for one merchant and currency. Use ISO timestamps, naive times assume UTC. Keep uploads under three million characters. Missing required fields, invalid timestamps, nonpositive or excessive amounts and invalid statuses are dropped and counted. First valid id wins. CSV provenance is user supplied. Generated synthetic.csv contains seeded synthetic transactions and labels. Never mix these with production data.

Pandas aggregates refund share, count, mean successful ticket, failure/chargeback share and weekday count. Decline takes the stronger drop in average ticket or weekday-adjusted total successful sales. Counts use an Anscombe square-root transform and the median of up to 12 previous matching weekdays. Positive residuals indicate spikes and negative residuals indicate seasonal shortfalls. Dispersion uses the interquartile range of 56 prior residuals, shrunk toward unit Poisson noise. Revenue uses matching weekdays. Ticket size and rate baselines use 84 previous observations. Refund and failure scores use signed binomial deviance adjusted for excess variability. No labels enter features. NumPy seed 42 generated 29,398 transactions over 400 days. Training ends June 8, 2024. The next 240 days include 100 injected anomalies across five categories. All methods use the same features, chronological split and 97th percentile training score threshold. CUSUM uses one-sided drift 0.75. LOF uses novelty mode. AP is average precision, a stepwise PR-area summary. Batch scoring times exclude training and preprocessing.

| Method | Precision | Recall | F1 | AP | False positive rate | ms/day |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Z-score | 1.000 | .730 | .844 | .980 | .000 | .000023 |
| CUSUM | .415 | .880 | .564 | .445 | .886 | .000121 |
| Isolation Forest | .971 | .340 | .504 | .903 | .007 | .03172 |
| LOF | .978 | .880 | .926 | .972 | .014 | .00595 |

The investigation comparison uses the same 240 daily snapshots. Rules use a threshold above 3 and the graph uses 2.5 or higher. Differences cannot be attributed to orchestration alone. Completion means a valid report at the expected stopping point, excluding human wait. Tool selection measures exact agreement of optional reads with the injected label. Grounding checks agreement with the deterministic reference report, including score, policy and recommendation. Unsupported is the fraction of valid reports failing that check. This is a consistency check shared with the graph verifier, not independent factual validation.

| Approach | Completion | Selection | Accuracy | Grounding | Unsupported | Valid | P50 / P95 ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Rules | 100% | n/a | 92.92% | 95.42% | 4.58% | 100% | .009 / .012 |
| Single Gemini prompt | unmeasured | — | — | — | — | — | — |
| Offline graph | 100% | 94.58% | 94.58% | 100% | 0% | 100% | 14.11 / 16.69 |

### Tool selection regression analysis

On the original seed, the offline graph selected the expected optional tools in **227 of 240 cases (94.58%)**, up from 196 (81.67%). The 95% goal requires 228. The graph uses the same eligibility rules and 2.5 cutoff. Improvements come from the evidence used to classify incidents. The earlier benchmark informed development, so we also ran the frozen scoring logic on a second seed.

| Expected tool set by scenario | [Original seed 42](https://github.com/Krishna0659/PULSE-/blob/86ae4794dd49e353b3bcfa3787111a68864c9ecf/investigation/results.json) | Revised 42 | [Fresh 2027](investigation/seed-2027-results.json) |
| --- | ---: | ---: | ---: |
| Seasonal dip → profile | 5/20 | 15/20 | 12/20 |
| Volume spike → profile | 9/20 | 17/20 | 18/20 |
| Refund → transactions | 14/20 | 19/20 | 20/20 |
| Decline → transactions | 15/20 | 20/20 | 20/20 |
| Suspicious → both | 14/20 | 19/20 | 20/20 |
| Normal → neither | 139/140 | 137/140 | 136/140 |

Seed 42 had five missed dips, three missed spikes, one missed refund, one suspicious case classified as decline and three false alarms (previously one). CUSUM showed a separate regression with an 88.57% false-positive rate at the benchmark threshold. Avoid using it for automatic escalation without recalibration. The graph uses directional scores directly.

Run `python -m investigation.evaluate --seed 2027` to reproduce the [second case log](investigation/seed-2027-graph.jsonl). Tool selection reached 226/240 (94.17%). This seed changes draws but retains the same synthetic generator and injection schedule. Neither run establishes performance on real traffic.

All cases respected the expected approval boundary with zero ticket attempts or writes before approval. Separate tests exercise approval, replay, injection and recovery. Both offline modes consumed zero model tokens and incurred zero model API cost. See [graph cases](investigation/graph.jsonl) and [rule cases](investigation/rules.jsonl). To run the paid comparison with authorized credentials use `python -m investigation.evaluate --live`. This writes separate live-prefixed files. Set USD_PER_MILLION to a blended token rate for approximate cost. Failed requests may lack usage data.

## Security, operations and limits

* One service process and SQLite volume per merchant. Keep the volume private and encrypted at rest. Use distinct random secrets of at least 32 characters from a secret manager. Rotate by restarting. Never put them in React. The API limits each key to 60 requests per minute. Use TLS, ingress body limits, identity-based reviewer authentication and network controls before external exposure.
* LangGraph caps execution at 24 steps per invocation. Four provider calls, 4,500 serialized characters per request, 512 output tokens and a 6,000 reported-token cutoff constrain use. The cutoff is checked after responses. HTTP timeout is ten seconds per operation. Failed jobs back off exponentially and stop after three attempts. Startup recovers running jobs. The single worker serializes access during execution and can delay reads.
* OpenTelemetry spans carry node and run id. Configure a tracer provider and exporter in the host for remote collection. SQLite events include tool durations in ms, retries, decisions, token usage, estimated cost when configured, and outcome. Protect checkpoints and audit records. They contain business aggregates. Avoid automatic request-body or full graph tracing.
* CI tests and benchmarks the new service and builds its container. No production deployment is implied. Live Gemini, real merchant PostgreSQL import, remote tracing and legacy UI integration require separate environment validation. The dashboard is unchanged. Legacy signup, phone OTP and SMTP settings disagree across the source tree. Review [audit findings](AUDIT.md) before deploying the legacy stack.

## Original merchant dashboard

**AI-powered Merchant Health Monitoring Platform**

Pulse watches the *shape* of trading behaviour — velocity, ticket size, repeat-customer rate, refund rate — rather than just daily totals. It flags a turn weeks before it shows on a standard dashboard, distinguishing a real breakout from a fraud ring when both look like revenue growth. 

It recommends, never moves money: every alert requires a human decision.

---

## 🎯 What it Serves

Independent merchants who self-onboard to monitor their own business health. They are non-technical operators — shopkeepers, SME founders, D2C sellers — who upload or stream transaction data and rely on Pulse to tell them when something is wrong, why, and what to do.

### Key Principles
- **Verdict over data**: Every output is a decision aid, not a raw metric.
- **Explainability is the product**: The *why* is as important as the *what*.
- **Recommend, never act**: Pulse proposes; humans decide.
- **Early, not reactive**: Signal weeks before a dashboard would show it.
- **Trust through transparency**: Every score has an audit trail a user can open and follow.

---

## 🏗️ Architecture

Pulse is built on a robust, asynchronous microservice architecture using React, Python FastAPI, PostgreSQL, and Redis.

```mermaid
graph TD
    Client([Client Browser]) --> |HTTP / React| FE[Frontend Application]
    FE --> |REST API| GW[API Gateway Service]
    
    GW --> Auth[Auth Service]
    GW --> Ingest[Ingestion Service]
    GW --> Feature[Feature Service]
    GW --> Anomaly[Anomaly Service]
    GW --> Explain[Explain Service]
    
    Ingest --> DB[(PostgreSQL)]
    Auth --> DB
    Feature --> DB
    Anomaly --> DB
    Explain --> DB
    
    Auth -.-> |Sessions| Cache[(Redis Cache)]
```

---

## 🧭 How it Works

Pulse abstracts away complex machine learning models into simple, actionable insights. Here is the lifecycle of a merchant's data inside Pulse:

```mermaid
sequenceDiagram
    participant M as Merchant
    participant P as Pulse Platform
    participant ML as Anomaly Engine
    participant AI as Gemini LLM
    
    M->>P: 1. Sign up & Verify (OTP 2FA)
    M->>P: 2. Upload CSV / Start Live Simulation
    P->>P: 3. Compute Statistical Features
    P->>ML: 4. Analyze Data (IsolationForest, Z-Scores)
    ML-->>P: 5. Classify (Healthy, Viral, Fraud, Distress, Seasonal)
    P->>AI: 6. Generate Plain-English Explanation
    AI-->>P: 7. Verdict & Recommended Action
    P-->>M: 8. Dashboard Alert & Audit Trail
```

---

## 🚀 Getting Started

You can run Pulse either using **Docker Compose** (recommended for Linux/Mac) or natively using the included startup scripts (recommended for Windows).

### Important: Required Services
Before starting, you must configure two external services in `backend/.env`:
1. **Redis**: Pulse uses Redis for rate limiting and JWT token validation. If you cannot run Redis locally via Docker, create a free database at [Upstash](https://upstash.com/) and paste the `rediss://...` URL into your `.env` file as `REDIS_URL`.
2. **Twilio Verify**: Pulse uses Twilio Verify for phone number OTPs. Create a free Twilio account, configure a Verify Service, and paste your `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, and `TWILIO_VERIFY_SERVICE_SID` in `.env`. *(If you leave these blank, the backend will print fallback OTPs into the server console for local testing).*

---

### Option A: Windows Native Startup (Recommended for Windows)

If you have Python and Node.js installed on Windows, you can start everything with a single click.

1. **Clone the repository:**
   ```cmd
   git clone https://github.com/Krishna0659/PULSE-.git
   cd PULSE-
   ```
2. **Set up environment variables:**
   Copy `backend/.env.example` to `backend/.env` and fill in your Gemini API Key, Twilio Verify credentials, and Redis URL.
3. **Run the startup script:**
   Double-click `start_all.bat` in the root folder, or run it from the command prompt:
   ```cmd
   .\start_all.bat
   ```
   *This script will attempt to start a local Redis Docker container. If Docker is not running, ensure you configured Upstash in your `.env`!*

---

### Option B: Docker Compose (Recommended for Mac/Linux)

The easiest way to run the entire Pulse stack in isolated containers.

### Prerequisites
- [Docker](https://docs.docker.com/get-docker/) & Docker Compose installed
- Make sure ports `3000` (Frontend), `8000-8005` (Backend services), `5432` (PostgreSQL), and `6379` (Redis) are available on your host machine.

### Quick Start

1. **Clone the repository:**
   ```bash
   git clone https://github.com/Krishna0659/PULSE-.git
   cd PULSE-
   ```

2. **Set up environment variables:**
   Copy the example environment files for the backend.
   ```bash
   cd backend
   cp .env.example .env
   ```
   > **Note:** Make sure to open the `.env` file and add your `GEMINI_API_KEY` to enable the Explain Service!

3. **Start the stack using Docker Compose:**
   Navigate back to the project root and spin up the containers:
   ```bash
   cd ..
   docker compose --env-file backend/.env up --build -d
   ```
   *This process might take a few minutes the first time as it builds the Docker images.*

4. **Access the application:**
   - **Frontend UI:** [http://localhost:3000](http://localhost:3000)
   - **API Gateway:** [http://localhost:8000](http://localhost:8000)

5. **Stop the stack:**
   When you're finished, you can gracefully stop the containers:
   ```bash
   docker-compose down
   ```

---

## 📂 Repository Structure

- `/frontend` - React, Tailwind CSS, Framer Motion, Recharts
- `/backend` - Python FastAPI Microservices
  - `/auth-svc` - Authentication, Phone OTP, Session Management
  - `/ingestion-svc` - CSV Parsing & Transaction Simulation
  - `/feature-svc` - Feature engineering & metric computation
  - `/anomaly-svc` - ML Classification (IsolationForest, CUSUM)
  - `/explain-svc` - LLM-powered explanations (Google Gemini)
  - `/gateway-svc` - Unified API Gateway routing requests
- `docker-compose.yml` - Container orchestration for local development
