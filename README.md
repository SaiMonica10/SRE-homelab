# SRE Homelab

A data-scientist-friendly observability stack on Docker Compose, mirroring a real private-cloud monitoring setup at small scale. Runs entirely on a laptop — no cloud account, no Kubernetes needed.

---

## Architecture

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
        NE[node-exporter :9100]
        CA[cAdvisor :8080]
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

    OR[OpenRouter API<br/>free models]

    PROM -->|HTTP API| AGT
    AM -->|HTTP API| AGT
    AGT -->|tool-use queries| PROM
    AGT -->|LLM inference| OR
    AGT -->|structured diagnosis| GF
```

---

## Prerequisites

- [Docker Desktop](https://www.docker.com/products/docker-desktop/) with Compose v2
- 4 GB RAM free (full stack uses ~1.8 GB)
- Ports 3000, 3100, 3200, 4317, 4318, 5672, 8000, 8080, 9090, 9100, 9187, 15672, 15692 available

---

## Quick Start

```bash
# clone and start
git clone <repo-url>
cd SRE-homelab
docker compose up -d

# check everything is healthy
docker compose ps
```

Wait ~30 seconds for all health checks to pass, then open the UIs below.

---

## Service URLs

| Service                           | URL                           | Credentials |
| --------------------------------- | ----------------------------- | ----------- |
| **Grafana** (dashboards)          | http://localhost:3000         | -           |
| **orders-api** (interactive docs) | http://localhost:8000/docs    | —           |
| **Prometheus**                    | http://localhost:9090         | —           |
| **RabbitMQ management**           | http://localhost:15672        | -           |
| **cAdvisor** (container metrics)  | http://localhost:8080         | —           |
| **node-exporter** (host metrics)  | http://localhost:9100/metrics | —           |
| **Loki**                          | http://localhost:3100         | —           |
| **Tempo**                         | http://localhost:3200         | —           |

---

## What's Built

### Step 1 — Foundation: app + middleware + metrics

- `orders-api` — FastAPI service that accepts orders, writes to Postgres, publishes to RabbitMQ
- `worker` — RabbitMQ consumer that processes orders and updates Postgres
- Prometheus scraping 5 targets every 15 s (app, node-exporter, cAdvisor, postgres-exporter, RabbitMQ)
- Grafana with Prometheus pre-wired as a datasource

**Try it:** POST an order at http://localhost:8000/docs, then query `http_requests_total` in Prometheus.

### Step 2 — Signals: logs + traces linked by trace ID

- OTel SDK injected into the app — every request emits a span with a `trace_id`
- OTel Collector receives spans and forwards them to Tempo
- Loki stores structured JSON logs; Promtail ships container stdout to Loki
- The `trace_id` is the join key — one ID links the metric spike, the log line, and the call tree

**Try it:** POST one order → find its trace in Grafana → Explore → Tempo. Copy the `trace_id`, then query Loki: `{app="orders-api"} |= "<your-trace-id>"`.

### Step 3 — Dashboards: topology + SLO panels

Two pre-provisioned Grafana dashboards:

- **Topology** — layered green/amber/red health map across App → Queue → Database
- **SLO Budget** — error budget gauge, burn rate panel, p95 latency trend

---

## Three Signals, One Join Key

```
Metrics   → Prometheus   answers: how many errors? how slow?
Logs      → Loki         answers: what exactly happened?
Traces    → Tempo        answers: where did the time go?

trace_id links all three for a single request.
```

---

## Roadmap

| Step | What it adds                                                                              | Status   |
| ---- | ----------------------------------------------------------------------------------------- | -------- |
| 1    | App + metrics scraping                                                                    | ✅ Done  |
| 2    | Logs + traces                                                                             | ✅ Done  |
| 3    | Grafana dashboards                                                                        | ✅ Done  |
| 4    | Burn-rate alerts + Alertmanager                                                           | Upcoming |
| 5    | Load generator (Locust) + chaos scripts                                                   | Upcoming |
| 6    | PromQL cheatsheet + data science bridge (pandas / Prophet)                                | Upcoming |
| 7    | AI observability agent — Z-score drift detection + LLM root-cause analysis via OpenRouter | Upcoming |

---

## Teardown

```bash
# stop and remove containers
docker compose down

# also delete all stored data (metrics history, logs, traces)
docker compose down -v
```
