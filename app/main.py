"""
orders-api — FastAPI service with OpenTelemetry tracing + structured JSON logging.

Every request gets a trace_id that appears in both the trace (Tempo) and the logs (Loki),
enabling three-way correlation:
  Prometheus shows an error spike
    → find the log line in Loki by trace_id
      → find the full call tree in Tempo by trace_id

Prometheus metrics exposed at GET /metrics:
  http_requests_total           Counter   — labelled by method, endpoint, status
  http_request_duration_seconds Histogram — labelled by method, endpoint
  orders_created_total          Counter   — business-level success counter
  order_errors_total            Counter   — labelled by error_type
"""

import json
import logging
import os
import time
import uuid

import pika
import psycopg2
from fastapi import FastAPI, HTTPException, Request
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.psycopg2 import Psycopg2Instrumentor
from opentelemetry.propagate import inject
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from pydantic import BaseModel
from starlette.responses import Response


# ── OpenTelemetry setup ────────────────────────────────────────────────────────
# Must run before FastAPI app is created so FastAPIInstrumentor can wrap it.
# OTLPSpanExporter reads OTEL_EXPORTER_OTLP_ENDPOINT from env automatically.
# TracerProvider reads OTEL_SERVICE_NAME from env via Resource.create().

def _setup_tracing() -> None:
    resource = Resource.create({SERVICE_NAME: os.environ.get("OTEL_SERVICE_NAME", "orders-api")})
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    Psycopg2Instrumentor().instrument()   # auto-creates a span for every DB query


_setup_tracing()


# ── Structured JSON logging with trace_id injection ───────────────────────────
# Every log line includes the active OTel trace_id so Promtail can index it
# as a Loki label, making logs searchable by trace_id in Grafana.

class _TraceIdFilter(logging.Filter):
    def filter(self, record):
        ctx = trace.get_current_span().get_span_context()
        record.trace_id = format(ctx.trace_id, "032x") if ctx and ctx.is_valid else "0" * 32
        record.span_id  = format(ctx.span_id,  "016x") if ctx and ctx.is_valid else "0" * 16
        return True


class _JsonFormatter(logging.Formatter):
    def format(self, record):
        return json.dumps({
            "timestamp": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level":     record.levelname,
            "logger":    record.name,
            "message":   record.getMessage(),
            "trace_id":  getattr(record, "trace_id", "0" * 32),
            "span_id":   getattr(record, "span_id",  "0" * 16),
        })


_handler = logging.StreamHandler()
_handler.addFilter(_TraceIdFilter())
_handler.setFormatter(_JsonFormatter())
logging.basicConfig(level=logging.INFO, handlers=[_handler], force=True)
logger = logging.getLogger(__name__)


# ── FastAPI app ────────────────────────────────────────────────────────────────
app = FastAPI(title="Orders API")
FastAPIInstrumentor.instrument_app(app)   # auto-creates a span for every HTTP request


# ── Prometheus metric objects ──────────────────────────────────────────────────
REQUEST_COUNT = Counter(
    "http_requests_total",
    "Total HTTP requests",
    ["method", "endpoint", "status"],
)
REQUEST_LATENCY = Histogram(
    "http_request_duration_seconds",
    "Request latency in seconds",
    ["method", "endpoint"],
    buckets=[0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0],
)
ORDERS_CREATED = Counter("orders_created_total", "Total orders successfully created")
ORDER_ERRORS   = Counter("order_errors_total", "Total order errors", ["error_type"])

DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://orders_user:orders_pass@localhost:5432/orders")
RABBITMQ_URL = os.environ.get("RABBITMQ_URL", "amqp://guest:guest@localhost:5672/")

_SKIP_METRICS_PATHS = {"/metrics", "/health", "/ready"}


def get_db_conn():
    return psycopg2.connect(DATABASE_URL)


def get_rmq_channel():
    conn = pika.BlockingConnection(pika.URLParameters(RABBITMQ_URL))
    channel = conn.channel()
    channel.queue_declare(queue="orders", durable=True)
    return conn, channel


# ── Lifecycle ──────────────────────────────────────────────────────────────────

@app.on_event("startup")
async def startup():
    """Create the orders table, retrying until Postgres accepts connections."""
    for attempt in range(20):
        try:
            conn = get_db_conn()
            cur  = conn.cursor()
            cur.execute("""
                CREATE TABLE IF NOT EXISTS orders (
                    id          UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
                    item        TEXT        NOT NULL,
                    quantity    INTEGER     NOT NULL,
                    status      TEXT        DEFAULT 'pending',
                    created_at  TIMESTAMP   DEFAULT NOW()
                )
            """)
            conn.commit()
            cur.close()
            conn.close()
            logger.info("Database schema ready")
            return
        except Exception as exc:
            logger.warning(f"DB not ready (attempt {attempt + 1}/20): {exc}")
            time.sleep(2)
    logger.error("Could not connect to Postgres after 20 attempts — continuing anyway")


# ── Middleware ─────────────────────────────────────────────────────────────────

@app.middleware("http")
async def metrics_middleware(request: Request, call_next):
    """Record Prometheus request count and latency for every business endpoint."""
    if request.url.path in _SKIP_METRICS_PATHS:
        return await call_next(request)
    start    = time.perf_counter()
    response = await call_next(request)
    duration = time.perf_counter() - start
    REQUEST_COUNT.labels(request.method, request.url.path, response.status_code).inc()
    REQUEST_LATENCY.labels(request.method, request.url.path).observe(duration)
    return response


# ── Observability endpoints ────────────────────────────────────────────────────

@app.get("/metrics")
def metrics():
    """Prometheus scrape endpoint — Prometheus calls this every 15 s."""
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/ready")
def ready():
    try:
        conn = get_db_conn()
        conn.close()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"DB unavailable: {exc}")
    return {"status": "ready"}


# ── Business endpoints ─────────────────────────────────────────────────────────

class OrderIn(BaseModel):
    item: str
    quantity: int


@app.post("/orders", status_code=201)
def create_order(body: OrderIn):
    order_id = str(uuid.uuid4())
    try:
        conn = get_db_conn()
        cur  = conn.cursor()
        cur.execute(
            "INSERT INTO orders (id, item, quantity) VALUES (%s, %s, %s)",
            (order_id, body.item, body.quantity),
        )
        conn.commit()
        cur.close()
        conn.close()

        rmq_conn, channel = get_rmq_channel()
        # Inject the current W3C trace context into the message headers so the
        # worker can extract it and continue the same distributed trace in Tempo.
        headers: dict = {}
        inject(headers)
        channel.basic_publish(
            exchange="",
            routing_key="orders",
            body=json.dumps({"id": order_id, "item": body.item, "quantity": body.quantity}),
            properties=pika.BasicProperties(delivery_mode=2, headers=headers),
        )
        rmq_conn.close()

        ORDERS_CREATED.inc()
        logger.info(f"order.created id={order_id} item={body.item} qty={body.quantity}")
        return {"id": order_id, "item": body.item, "quantity": body.quantity, "status": "pending"}

    except psycopg2.Error as exc:
        ORDER_ERRORS.labels("db_error").inc()
        logger.error(f"order.db_error id={order_id} error={exc}")
        raise HTTPException(status_code=503, detail="Database error")

    except pika.exceptions.AMQPError as exc:
        ORDER_ERRORS.labels("rmq_error").inc()
        logger.error(f"order.rmq_error id={order_id} error={exc}")
        raise HTTPException(status_code=503, detail="Messaging error")


@app.get("/orders/{order_id}")
def get_order(order_id: str):
    try:
        conn = get_db_conn()
        cur  = conn.cursor()
        cur.execute(
            "SELECT id, item, quantity, status, created_at FROM orders WHERE id = %s",
            (order_id,),
        )
        row = cur.fetchone()
        cur.close()
        conn.close()
        if not row:
            raise HTTPException(status_code=404, detail="Order not found")
        return {"id": str(row[0]), "item": row[1], "quantity": row[2],
                "status": row[3], "created_at": str(row[4])}
    except HTTPException:
        raise
    except psycopg2.Error as exc:
        ORDER_ERRORS.labels("db_error").inc()
        logger.error(f"order.fetch_error id={order_id} error={exc}")
        raise HTTPException(status_code=503, detail="Database error")


@app.get("/orders")
def list_orders():
    try:
        conn = get_db_conn()
        cur  = conn.cursor()
        cur.execute(
            "SELECT id, item, quantity, status, created_at "
            "FROM orders ORDER BY created_at DESC LIMIT 50"
        )
        rows = cur.fetchall()
        cur.close()
        conn.close()
        return [{"id": str(r[0]), "item": r[1], "quantity": r[2],
                 "status": r[3], "created_at": str(r[4])} for r in rows]
    except psycopg2.Error as exc:
        ORDER_ERRORS.labels("db_error").inc()
        raise HTTPException(status_code=503, detail="Database error")
