# SRE Homelab — Build Plan

> A data-scientist-friendly observability stack on Docker Compose, mirroring a real private-cloud monitoring setup at small scale.

---

## Architecture Overview (Mermaid)

```mermaid
graph TD
    LG[Load Generator<br/>Locust :8089] -->|HTTP| APP

    subgraph App Layer
        APP[orders-api<br/>FastAPI :8000]
        WRK[worker<br/>RabbitMQ consumer]
    end

    subgraph Middleware Layer
        PG[(PostgreSQL<br/>:5432)]
        RMQ[RabbitMQ<br/>:5672 / :15672]
    end

    APP -->|SQL| PG
    APP -->|publish| RMQ
    WRK -->|consume| RMQ
    WRK -->|SQL| PG

    subgraph Exporters
        NE[node-exporter :9100<br/>≈ VM agent]
        CA[cAdvisor :8080<br/>≈ k8s pod metrics]
        PE[postgres-exporter :9187]
    end

    APP -->|scrape /metrics| PROM
    NE -->|scrape| PROM
    CA -->|scrape| PROM
    PE -->|scrape| PROM
    RMQ -->|scrape :15692/metrics| PROM

    subgraph Observability Platform
        PROM[Prometheus :9090]
        AM[Alertmanager :9093]
        LOKI[Loki :3100]
        TEMPO[Tempo :3200]
        OTEL[OTel Collector :4317]
        GF[Grafana :3000]
    end

    PROM -->|fire alerts| AM
    APP -->|OTLP traces| OTEL
    OTEL -->|forward| TEMPO
    APP -->|stdout logs| LOKI
    GF -->|query| PROM
    GF -->|query| LOKI
    GF -->|query| TEMPO

    subgraph Observability Agent
        AGT[obs-agent<br/>Python :8001]
    end

    OR[OpenRouter API<br/>free models — no cost]

    PROM -->|HTTP API — metrics + alerts| AGT
    AM -->|HTTP API — firing alerts| AGT
    AGT -->|tool-use queries| PROM
    AGT -->|LLM inference via OpenAI-compat API| OR
    AGT -->|structured diagnosis :8001/dashboard| GF
```

---

## Directory Layout (final state after all 6 steps)

```
SRE-homelab/
├── docker-compose.yml
├── chaos.sh                        # Step 5 — failure injection scripts
├── README.md                       # Step 6 — guided lab + Mermaid diagram
├── NOTES.md                        # Step 6 — homelab ↔ real company mapping
├── PLAN.md                         # ← this file
├── promql-cheatsheet.md            # Step 6 — 15 PromQL queries explained
│
├── app/
│   ├── Dockerfile
│   ├── main.py                     # FastAPI orders-api (Step 1, enhanced Step 2)
│   ├── worker.py                   # RabbitMQ consumer (Step 1)
│   └── requirements.txt
│
├── prometheus/
│   ├── prometheus.yml              # Step 1
│   └── rules/
│       ├── slo.yml                 # Step 4 — multi-window burn-rate P1/P2
│       ├── infra.yml               # Step 4 — CPU, disk, queue-depth P2
│       └── noisy.yml               # Step 4 — deliberate high-noise static thresholds
│
├── alertmanager/
│   └── alertmanager.yml            # Step 4 — grouping + inhibition rules
│
├── otel-collector/
│   └── config.yml                  # Step 2
│
├── loki/
│   └── loki-config.yml             # Step 2
│
├── promtail/
│   └── promtail-config.yml         # Step 2
│
├── grafana/
│   ├── provisioning/
│   │   ├── datasources/all.yml     # Step 1 (Prometheus); extended Step 2 (Loki, Tempo)
│   │   └── dashboards/all.yml      # Step 3 — dashboard provider config
│   └── dashboards/
│       ├── topology.json           # Step 3 — layered green/amber/red
│       └── slo-budget.json         # Step 3 — error budget + burn rate
│
├── load-generator/
│   ├── locustfile.py               # Step 5
│   └── Dockerfile
│
└── agent/                          # Step 7 — Observability Agent
    ├── Dockerfile
    ├── requirements.txt
    ├── main.py                     # FastAPI; /diagnosis, /anomalies, /health, /dashboard
    ├── poller.py                   # Prometheus HTTP API + Alertmanager polling loop (30 s)
    ├── detector.py                 # Rolling Z-score drift detection per metric
    ├── tools.py                    # LLM tool definitions: query_prometheus, list_alerts, etc.
    ├── llm.py                      # Backend abstraction — Ollama or Groq, same interface
    ├── diagnose.py                 # Calls LLM with tool use; returns structured JSON RCA
    ├── reporter.py                 # Appends diagnoses.jsonl; serves /diagnosis
    └── templates/
        └── dashboard.html          # Manager-facing HTML status page
```

---

## Step-by-Step Plan

### Step 1 — Foundation: app + middleware + metrics scraping
**Status: ✅ Building now**

**What gets built:**
- `docker-compose.yml` with all Step-1 services, every image pinned
- FastAPI `orders-api` with `/metrics` (counter, histogram, labelled by endpoint + status)
- `worker` consuming from RabbitMQ, updating order status in Postgres
- PostgreSQL with healthcheck; RabbitMQ with the Prometheus plugin enabled
- `postgres-exporter` translating PG internal stats to Prometheus format
- `node-exporter` (stands in for a VM metrics agent)
- `cAdvisor` (stands in for Kubernetes pod-level metrics)
- Prometheus scraping all 5 targets with a 15 s interval
- Grafana with Prometheus pre-wired as a datasource

**Core concept — pull-based scraping:**
Prometheus reaches out every 15 seconds and *pulls* the `/metrics` endpoint from each target. The app exposes its own endpoint; Postgres and RabbitMQ can't do that natively, so we run *exporters* alongside them — small sidecars that translate proprietary stats into the Prometheus text format.

**What to explore in the UI before Step 2:**
| URL | What to look for |
|-----|-----------------|
| `http://localhost:9090/targets` | All 5 targets green (State = UP) |
| `http://localhost:9090` → query `up` | All results = 1 |
| Prometheus → query `http_requests_total` | Increments as you POST orders |
| `http://localhost:3000` Grafana → Explore → Prometheus | Browse raw metrics |
| `http://localhost:15672` (guest/guest) | RabbitMQ management UI, see the `orders` queue |
| `http://localhost:8000/docs` | FastAPI interactive docs — POST a few orders |

---

### Step 2 — Signals: logs + traces linked by trace ID
**Status: 🔜 Next**

**What gets built:** OpenTelemetry SDK injected into the app, OTel Collector, Tempo, Loki, Promtail. Every log line and span carries the same `trace_id`.

**Core concept — the three signals, one join key:**
- **Metrics** answer *how many / how much* (counters, histograms)
- **Logs** answer *what exactly happened* (structured text with context)
- **Traces** answer *where did time go* (tree of spans across services)

The `trace_id` is the join key. Paste it into Loki and you get every log line for that request; paste it into Tempo and you see the full call tree including the DB query and RabbitMQ publish.

**What to explore before Step 3:**
- POST one order → find its trace in Tempo (Grafana → Explore → Tempo)
- Copy the `trace_id` → Loki query: `{app="orders-api"} |= "YOUR_TRACE_ID"`
- See the same failure in all three: a 500 counter spike in Prometheus, an ERROR log in Loki, a failed span in Tempo

---

### Step 3 — Dashboards: layered topology + SLO panels
**Status: 🔜 Upcoming**

**What gets built:** `topology.json` (5 rows, stat panels green/amber/red), `slo-budget.json` (error budget %, burn rate, p95 latency panel).

**Core concept — SLI / SLO / error budget:**
| Term | Plain meaning | PromQL example |
|------|--------------|----------------|
| SLI | The measurement | `rate(http_requests_total{status=~"5.."}[5m]) / rate(http_requests_total[5m])` |
| SLO | The target | 99.5% of requests must succeed |
| Error budget | Headroom before SLO breach | `(1 − 0.995) × 3600s = 18 s of errors per hour` |
| Burn rate | How fast budget is consumed | current error rate ÷ acceptable error rate |

**What to explore before Step 4:**
- Run load generator in `normal` mode → all rows green
- POST a request to a bad endpoint → App row flickers amber, upper rows stay green
- Understand the PromQL behind each panel (explained inline in the dashboard JSON)

---

### Step 4 — Alerts: burn-rate rules + alert fatigue demo
**Status: 🔜 Upcoming**

**What gets built:** `slo.yml` (multi-window P1/P2 burn-rate alerts per Google SRE Workbook), `infra.yml` (CPU, disk, queue-depth P2), `noisy.yml` (5 deliberately chatty static-threshold alerts), `alertmanager.yml` with grouping + inhibition.

**Core concept — why multi-window burn rate beats a simple threshold:**
A single `error_rate > 1%` alert fires for a 1-minute blip and also for a slow death that will drain your budget in 6 hours. Multi-window burn rate distinguishes these:

| Window pair | Burn multiplier | Meaning | Severity |
|-------------|----------------|---------|----------|
| 1 h + 5 min | > 14.4× | Budget gone in 2 h | P1 — page now |
| 6 h + 30 min | > 6× | Budget gone in 1 day | P2 — ticket |

**Inhibition:** when `PostgresDown` fires, Alertmanager automatically suppresses `AppHighErrorRate`. The root cause silences its symptoms — this is the alert correlation your manager wants.

**What to explore before Step 5:**
- `http://localhost:9093` — Alertmanager UI; watch noisy alerts fire every minute
- Stop Postgres → only `PostgresDown` fires, not `AppHighErrorRate`
- Compare firing alert count before and after adding inhibition rules

---

### Step 5 — Load generator + chaos scripts
**Status: 🔜 Upcoming**

**What gets built:** Locust (`locustfile.py`) with three modes via `LOAD_MODE` env var, `chaos.sh` with four failure functions.

**Chaos functions and expected alerts:**

| Function | What it breaks | Layer | Expected P1 alert | Expected P2 alert |
|----------|---------------|-------|-------------------|-------------------|
| `break_postgres` | Stops postgres container | DB | `SLOErrorBurnRate` | `PostgresDown` → inhibits `AppHighErrorRate` |
| `kill_worker` | Stops worker | Middleware | — | `RabbitMQQueueDepth` |
| `cpu_stress` | stress-ng inside the host | Host/VM | — | `HostHighCPU` |
| `add_latency` | tc netem 500 ms on app container | App | `SLOLatencyBurnRate` | — |

For each function, the script prints which alerts *should* fire and shows how to trace back to the root cause on the topology dashboard.

---

### Step 6 — Learning materials + data science bridge
**Status: 🔜 Upcoming**

**What gets built:** `README.md` (Mermaid diagram, run instructions, 6-exercise guided lab), `NOTES.md` (homelab ↔ real company mapping table), `promql-cheatsheet.md` (15 queries from simple to advanced), "next steps" section in README covering:

- Prometheus HTTP API → pandas (`requests` library + `pd.DataFrame`)
- Recording rules to pre-aggregate metrics into exportable time series
- Sketch of a Prophet/ARIMA forecast on `node_cpu_seconds_total`
- Exporting Prometheus metrics to CSV for offline analysis

---

### Step 7 — Observability Agent: drift detection + LLM-assisted root cause analysis
**Status: 🔜 Upcoming**

**Goal:** A self-contained Python agent service (zero cost) that monitors the full stack, detects metric drift statistically, and uses a free LLM via OpenRouter to reason across layers and produce a manager-readable diagnosis — all inside Docker Compose.

**LLM Backend — OpenRouter (free models, OpenAI-compatible API):**

OpenRouter exposes free models (`:free` suffix) under the same API contract as OpenAI, so the `openai` Python SDK works out of the box with just a `base_url` swap. No new library needed.

| Model | Strengths | Tool use |
|-------|-----------|---------|
| `meta-llama/llama-3.1-8b-instruct:free` | Best free tool-use support, fast | Yes |
| `google/gemma-2-9b-it:free` | Strong reasoning, good at structured output | Yes |
| `mistralai/mistral-7b-instruct:free` | Concise, low hallucination rate | Yes |

Default: `meta-llama/llama-3.1-8b-instruct:free`. Override via `OPENROUTER_MODEL` env var — no code changes.

**Required env var:** `OPENROUTER_API_KEY=<your key>` (set in `.env`, gitignored).

**Components:**

| File | Responsibility |
|------|---------------|
| `poller.py` | Queries Prometheus HTTP API + Alertmanager every 30 s; stores snapshots in a rolling deque |
| `detector.py` | Computes Z-score per metric against a 30-min rolling baseline; emits `Anomaly` event when drift > 3σ |
| `tools.py` | LLM tool definitions: `query_prometheus(promql)`, `list_active_alerts()`, `get_metric_history(metric, window)` |
| `llm.py` | OpenRouter client — wraps `openai` SDK with `base_url=https://openrouter.ai/api/v1`; handles tool-use loop |
| `diagnose.py` | On anomaly/alert: calls LLM with tool use; LLM pulls correlated metrics and returns structured JSON RCA |
| `reporter.py` | Appends to `diagnoses.jsonl`; exposes latest via `/diagnosis` |
| `main.py` | FastAPI; serves `/diagnosis`, `/anomalies`, `/health`, `/dashboard` (HTML) |
| `templates/dashboard.html` | Manager-facing status page: layer health badges + latest RCA in plain English |

**Core concept — two-stage detection:**
```
Stage 1 (local, instant):  poller → detector → Anomaly event
                           Z-score > 3σ from 30-min rolling baseline
                           catches slow drifts before Prometheus rules fire

Stage 2 (LLM, deep):       Anomaly/Alert → diagnose.py → OpenRouter (free model)
                           LLM calls query_prometheus() to pull correlated metrics
                           across all layers, then returns:
                           {
                             "likely_cause":    "PostgreSQL connection pool saturated",
                             "affected_layer":  "middleware",
                             "evidence":        ["pg_stat_activity_count +4.2σ", "p95 latency +340ms"],
                             "remediation":     ["docker compose restart postgres", "review pool size"]
                           }
```

**Why Z-score beats fixed alert thresholds:**
Prometheus rules fire on hardcoded values (`error_rate > 1%`). A slow drift — CPU climbing from 20% to 60% over 20 minutes — never crosses the threshold until it is already a problem. Rolling Z-score catches statistically unusual behaviour relative to recent normal, surfacing issues earlier with fewer false positives. This is the same technique used in production AIOps platforms (Moogsoft, Dynatrace Davis), applied with scipy and numpy at zero cost.

**OpenRouter tool-use flow (example):**
```
anomaly detected: pg_stat_activity_count is 4.2σ above 30-min baseline

  → openai.ChatCompletion(
        base_url = "https://openrouter.ai/api/v1",
        model    = "meta-llama/llama-3.1-8b-instruct:free",
        tools    = [query_prometheus, list_active_alerts, get_metric_history]
    )

  → LLM calls:  query_prometheus("pg_stat_activity_count[10m]")
  → LLM calls:  query_prometheus("http_request_duration_seconds{quantile='0.95'}[10m]")
  → LLM calls:  list_active_alerts()
  → LLM stops, returns:
      {
        "likely_cause":   "PostgreSQL connection pool saturated",
        "affected_layer": "middleware",
        "evidence":       ["97/100 connections active", "p95 latency +340ms"],
        "remediation":    ["docker compose restart postgres", "reduce pool size"]
      }
  → dashboard:  RED badge on Middleware row + plain-English summary
```

**Manager Demo Script:**
```bash
# 1. Start the full stack
docker compose up -d

# 2. Let baseline settle (2 min of normal load)
docker compose run --rm load-generator locust --headless -u 20 -r 2 --run-time 2m

# 3. Inject a failure
./chaos.sh break_postgres

# 4. Watch the agent detect and diagnose — before Prometheus alert fires
watch -n 5 "curl -s http://localhost:8001/diagnosis | jq ."

# 5. Open the manager dashboard
start http://localhost:8001/dashboard
```

**Expected dashboard output after `break_postgres`:**
```
System Status:  RED — Middleware layer

Likely Cause:   PostgreSQL connection pool saturated
Affected Layer: middleware
Detected:       34 s before Prometheus alert fired

Evidence:
  - pg_stat_activity_count: 4.2σ above 30-min baseline (97 connections, limit 100)
  - http_request_duration_seconds p95: +340 ms vs baseline
  - orders_created_total rate: dropped 80% in last 60 s

Remediation:
  1. docker compose restart postgres
  2. Reduce max_connections or increase pool size in app config
  3. Check pg_hba.conf for connection leaks
```

**What to explore after Step 7:**
| URL | What to look for |
|-----|-----------------|
| `http://localhost:8001/dashboard` | Manager-facing HTML: layer status badges + latest RCA |
| `http://localhost:8001/diagnosis` | Full structured JSON diagnosis |
| `http://localhost:8001/anomalies` | All drift events detected in the last hour |
| Run `chaos.sh break_postgres` | Agent surfaces root cause ~30 s before Prometheus fires |
| Run `chaos.sh add_latency` | Agent traces latency spike to network layer, not DB |
| Run `chaos.sh kill_worker` | Agent detects queue depth drift, correlates with worker absence |
| Change `OPENROUTER_MODEL` env var | Swap free models (llama3.1, gemma2, mistral) and compare diagnosis quality |

---

## RAM Budget (8 GB host)

| Service | Approx. RSS |
|---------|-------------|
| orders-api + worker | ~150 MB |
| PostgreSQL | ~200 MB |
| RabbitMQ | ~200 MB |
| Prometheus | ~300 MB |
| Grafana | ~200 MB |
| Loki | ~150 MB |
| Tempo | ~200 MB |
| OTel Collector | ~80 MB |
| node-exporter + cAdvisor | ~80 MB |
| postgres-exporter | ~30 MB |
| Locust | ~100 MB |
| obs-agent (FastAPI + detector) | ~120 MB |
| **Total** | **~1.82 GB** |

> LLM inference is handled by OpenRouter (external API, free models) — no local GPU or extra RAM required.

---

## Pinned Image Versions

| Service | Image |
|---------|-------|
| App base | `python:3.12-slim` |
| PostgreSQL | `postgres:16.3` |
| RabbitMQ | `rabbitmq:3.13-management` |
| Prometheus | `prom/prometheus:v2.52.0` |
| Grafana | `grafana/grafana:11.0.0` |
| Loki | `grafana/loki:3.0.0` |
| Promtail | `grafana/promtail:3.0.0` |
| Tempo | `grafana/tempo:2.4.2` |
| OTel Collector | `otel/opentelemetry-collector-contrib:0.102.0` |
| Alertmanager | `prom/alertmanager:v0.27.0` |
| node-exporter | `prom/node-exporter:v1.8.1` |
| cAdvisor | `gcr.io/cadvisor/cadvisor:v0.49.1` |
| postgres-exporter | `prometheuscommunity/postgres-exporter:v0.15.0` |
| Locust | `locustio/locust:2.29.0` |
