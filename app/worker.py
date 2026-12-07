"""
worker — consumes 'orders' queue from RabbitMQ and marks each order as processed in Postgres.
Reconnects automatically if RabbitMQ drops the connection (chaos scenario in Step 5).
"""

import json
import logging
import os
import time

import pika
import psycopg2

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)

DATABASE_URL = os.environ.get(
    "DATABASE_URL",
    "postgresql://orders_user:orders_pass@localhost:5432/orders",
)
RABBITMQ_URL = os.environ.get("RABBITMQ_URL", "amqp://guest:guest@localhost:5672/")


def process_order(ch, method, properties, body):
    order = json.loads(body)
    logger.info(f"worker.processing id={order['id']} item={order['item']} qty={order['quantity']}")
    try:
        conn = psycopg2.connect(DATABASE_URL)
        cur = conn.cursor()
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
            conn = pika.BlockingConnection(pika.URLParameters(RABBITMQ_URL))
            channel = conn.channel()
            channel.queue_declare(queue="orders", durable=True)
            channel.basic_qos(prefetch_count=1)  # fair dispatch: don't give this worker a 2nd message until it acks the 1st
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
