"""
worker — consumes 'orders' queue from RabbitMQ and marks each order as processed in Postgres.

Continues the distributed trace started by orders-api by extracting the W3C traceparent
header injected into the RabbitMQ message. In Tempo, the full call tree is visible:
  HTTP POST /orders → INSERT (DB span) → RabbitMQ publish → process_order (worker span) → UPDATE (DB span)

Reconnects automatically if RabbitMQ drops the connection (chaos scenario in Step 5).
"""

import json
import logging
import os
import time

import pika
import psycopg2
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.psycopg2 import Psycopg2Instrumentor
from opentelemetry.propagate import extract
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor


# ── OpenTelemetry setup ────────────────────────────────────────────────────────

def _setup_tracing() -> None:
    resource = Resource.create({SERVICE_NAME: os.environ.get("OTEL_SERVICE_NAME", "worker")})
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    Psycopg2Instrumentor().instrument()


_setup_tracing()
tracer = trace.get_tracer(__name__)


# ── Structured JSON logging with trace_id injection ───────────────────────────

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

DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://orders_user:orders_pass@localhost:5432/orders")
RABBITMQ_URL = os.environ.get("RABBITMQ_URL", "amqp://guest:guest@localhost:5672/")


def process_order(ch, method, properties, body):
    order = json.loads(body)
    # Extract the trace context injected by orders-api so this span is a child
    # of the original HTTP request span — the full distributed trace appears in Tempo.
    ctx = extract(properties.headers or {})
    with tracer.start_as_current_span("process_order", context=ctx):
        logger.info(f"worker.processing id={order['id']} item={order['item']} qty={order['quantity']}")
        try:
            conn = psycopg2.connect(DATABASE_URL)
            cur  = conn.cursor()
            cur.execute(
                "UPDATE orders SET status = 'processed' WHERE id = %s",
                (order["id"],),
            )
            conn.commit()
            cur.close()
            conn.close()
            ch.basic_ack(delivery_tag=method.delivery_tag)
            logger.info(f"worker.done id={order['id']}")
        except Exception as exc:
            logger.error(f"worker.failed id={order['id']} error={exc}")
            # requeue=True puts the message back; prevents data loss when DB is temporarily down
            ch.basic_nack(delivery_tag=method.delivery_tag, requeue=True)
            time.sleep(1)


def main():
    while True:
        try:
            conn    = pika.BlockingConnection(pika.URLParameters(RABBITMQ_URL))
            channel = conn.channel()
            channel.queue_declare(queue="orders", durable=True)
            channel.basic_qos(prefetch_count=1)
            channel.basic_consume(queue="orders", on_message_callback=process_order)
            logger.info("worker.ready consuming from 'orders' queue")
            channel.start_consuming()
        except pika.exceptions.AMQPConnectionError as exc:
            logger.error(f"worker.reconnecting error={exc} retrying_in=5s")
            time.sleep(5)
        except KeyboardInterrupt:
            break


if __name__ == "__main__":
    main()
