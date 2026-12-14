"""A small shop that sends real OpenTelemetry traces and logs to Parseable.

Three services run in one Python process: frontend -> checkout -> payment.
Each service has its own OpenTelemetry resource, so Parseable stores them
as three separate services.

Half way through the run, a new payment version (1.4.2) replaces 1.4.1.
The new version waits only 300 ms for the bank gateway.
"""

import base64
import os
import random
import time
from concurrent.futures import ThreadPoolExecutor

from opentelemetry import propagate, trace
from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.logs import SeverityNumber
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import SpanKind, Status, StatusCode

PARSEABLE_URL = os.environ.get("PARSEABLE_URL", "http://localhost:8000")
USERNAME = os.environ.get("P_USERNAME", "admin")
PASSWORD = os.environ.get("P_PASSWORD", "admin")
RUN_SECONDS = int(os.environ.get("RUN_SECONDS", "180"))
DEPLOY_AT_SECONDS = int(os.environ.get("DEPLOY_AT_SECONDS", "90"))
REQUESTS_PER_SECOND = int(os.environ.get("REQUESTS_PER_SECOND", "4"))

BASIC = base64.b64encode(f"{USERNAME}:{PASSWORD}".encode()).decode()


def headers(dataset):
    return {"Authorization": f"Basic {BASIC}", "X-P-Stream": dataset}


class Service:
    """One service: a tracer and a logger that share one resource."""

    def __init__(self, name, version):
        resource = Resource.create(
            {
                "service.name": name,
                "service.version": version,
                "deployment.environment.name": "demo",
            }
        )
        self.tracer_provider = TracerProvider(resource=resource)
        self.tracer_provider.add_span_processor(
            BatchSpanProcessor(
                OTLPSpanExporter(
                    endpoint=f"{PARSEABLE_URL}/v1/traces",
                    headers=headers("shop-traces"),
                )
            )
        )
        self.logger_provider = LoggerProvider(resource=resource)
        self.logger_provider.add_log_record_processor(
            BatchLogRecordProcessor(
                OTLPLogExporter(
                    endpoint=f"{PARSEABLE_URL}/v1/logs",
                    headers=headers("shop-logs"),
                )
            )
        )
        self.tracer = self.tracer_provider.get_tracer(name)
        self.logger = self.logger_provider.get_logger(name)

    def log(self, severity, text, body, **attributes):
        self.logger.emit(
            severity_number=severity,
            severity_text=text,
            body=body,
            attributes=attributes,
        )

    def info(self, body, **attributes):
        self.log(SeverityNumber.INFO, "INFO", body, **attributes)

    def warn(self, body, **attributes):
        self.log(SeverityNumber.WARN, "WARN", body, **attributes)

    def error(self, body, **attributes):
        self.log(SeverityNumber.ERROR, "ERROR", body, **attributes)

    def shutdown(self):
        self.tracer_provider.shutdown()
        self.logger_provider.shutdown()


frontend = Service("frontend", "2.1.0")
checkout = Service("checkout", "3.7.4")
payment_old = Service("payment", "1.4.1")
payment_new = Service("payment", "1.4.2")

GATEWAY_TIMEOUT_MS = {"1.4.1": 2000, "1.4.2": 300}


def payment_charge(service, version, carrier, order_id, amount):
    """The payment service. It calls the bank gateway and waits for an answer."""
    parent = propagate.extract(carrier)
    timeout_ms = GATEWAY_TIMEOUT_MS[version]
    with service.tracer.start_as_current_span(
        "POST /charge",
        context=parent,
        kind=SpanKind.SERVER,
        attributes={"http.request.method": "POST", "http.route": "/charge"},
    ) as span:
        with service.tracer.start_as_current_span(
            "POST bank-gateway /authorize",
            kind=SpanKind.CLIENT,
            attributes={
                "http.request.method": "POST",
                "server.address": "bank-gateway",
                "gateway.timeout_ms": timeout_ms,
            },
        ) as call:
            gateway_ms = random.randint(120, 520)
            time.sleep(min(gateway_ms, timeout_ms) / 1000)
            if gateway_ms > timeout_ms:
                call.set_attribute("error.type", "timeout")
                call.set_status(Status(StatusCode.ERROR, "bank gateway timeout"))
                span.set_attribute("http.response.status_code", 504)
                span.set_status(Status(StatusCode.ERROR, "bank gateway timeout"))
                service.error(
                    f"bank gateway did not answer in {timeout_ms} ms",
                    **{
                        "order.id": order_id,
                        "gateway.timeout_ms": timeout_ms,
                        "error.type": "timeout",
                    },
                )
                return 504
            call.set_attribute("http.response.status_code", 200)
        span.set_attribute("http.response.status_code", 200)
        service.info(
            "payment authorized",
            **{"order.id": order_id, "payment.amount": amount},
        )
        return 200


def checkout_place_order(carrier, order_id, amount, payment, payment_version):
    """The checkout service. It checks the stock, then calls payment."""
    parent = propagate.extract(carrier)
    with checkout.tracer.start_as_current_span(
        "POST /orders",
        context=parent,
        kind=SpanKind.SERVER,
        attributes={"http.request.method": "POST", "http.route": "/orders"},
    ) as span:
        with checkout.tracer.start_as_current_span("inventory lookup"):
            time.sleep(random.randint(20, 80) / 1000)
            if random.random() < 0.10:
                checkout.warn("inventory cache miss", **{"order.id": order_id})

        next_carrier = {}
        propagate.inject(next_carrier)
        status = payment_charge(payment, payment_version, next_carrier, order_id, amount)

        if status != 200:
            span.set_attribute("http.response.status_code", 502)
            span.set_status(Status(StatusCode.ERROR, "payment failed"))
            checkout.error(
                "order failed because payment returned an error",
                **{"order.id": order_id, "payment.status_code": status},
            )
            return 502
        span.set_attribute("http.response.status_code", 201)
        checkout.info("order placed", **{"order.id": order_id})
        return 201


def frontend_buy(order_id, payment, payment_version):
    """The frontend service. One customer clicks the Buy button."""
    amount = round(random.uniform(5, 250), 2)
    with frontend.tracer.start_as_current_span(
        "POST /buy",
        kind=SpanKind.SERVER,
        attributes={"http.request.method": "POST", "http.route": "/buy"},
    ) as span:
        carrier = {}
        propagate.inject(carrier)
        status = checkout_place_order(carrier, order_id, amount, payment, payment_version)
        if status != 201:
            span.set_attribute("http.response.status_code", 500)
            span.set_status(Status(StatusCode.ERROR, "checkout failed"))
            frontend.error("buy request failed", **{"order.id": order_id})
            return 500
        span.set_attribute("http.response.status_code", 200)
        return 200


def main():
    print(f"Sending telemetry to {PARSEABLE_URL} for {RUN_SECONDS} seconds")
    payment_old.info(
        "payment service started",
        **{"config.gateway_timeout_ms": GATEWAY_TIMEOUT_MS["1.4.1"]},
    )

    start = time.time()
    deployed = False
    sent = 0
    failed = 0
    last_report = start
    futures = []

    with ThreadPoolExecutor(max_workers=16) as pool:
        while time.time() - start < RUN_SECONDS:
            elapsed = time.time() - start
            if not deployed and elapsed >= DEPLOY_AT_SECONDS:
                deployed = True
                payment_new.info(
                    "payment service started",
                    **{"config.gateway_timeout_ms": GATEWAY_TIMEOUT_MS["1.4.2"]},
                )
                print(f"[{elapsed:5.0f}s] deployed payment 1.4.2")

            payment, version = (
                (payment_new, "1.4.2") if deployed else (payment_old, "1.4.1")
            )
            sent += 1
            futures.append(pool.submit(frontend_buy, f"ord-{sent:05d}", payment, version))
            time.sleep(1 / REQUESTS_PER_SECOND)

            if time.time() - last_report >= 30:
                last_report = time.time()
                done = [f.result() for f in futures if f.done()]
                failed = sum(1 for status in done if status != 200)
                print(f"[{elapsed:5.0f}s] requests: {len(done)}  failed: {failed}")

    results = [f.result() for f in futures]
    failed = sum(1 for status in results if status != 200)
    print(f"Done. requests: {len(results)}  failed: {failed}")

    for service in (frontend, checkout, payment_old, payment_new):
        service.shutdown()


if __name__ == "__main__":
    main()
