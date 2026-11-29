import logging
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from psycopg.types.json import Jsonb

from ..config import settings
from ..db import fetch_one

log = logging.getLogger(__name__)
_otel = None


def _otel_tracer():
    global _otel
    if _otel is None and settings.otel_endpoint:
        try:
            from opentelemetry import trace
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor

            provider = TracerProvider(resource=Resource.create({"service.name": "warehouse-agent"}))
            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=settings.otel_endpoint)))
            _otel = provider.get_tracer("warehouse-agent")
        except ImportError:
            log.warning("OTEL_ENDPOINT is set but opentelemetry is not installed; spans stay in Postgres only")
            _otel = False
    return _otel or None


@dataclass
class Span:
    id: int
    attributes: dict = field(default_factory=dict)
    status: str = "ok"
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    otel: object = None


class Tracer:
    def __init__(self, run_id: int):
        self.run_id = run_id
        self.root: Span | None = None

    @asynccontextmanager
    async def span(self, kind: str, name: str, parent: Span | None = None, **attributes):
        parent = parent or self.root
        row = await fetch_one(
            "INSERT INTO agent_spans (run_id, parent_id, kind, name, attributes) VALUES (%s, %s, %s, %s, %s) RETURNING id",
            self.run_id, parent.id if parent else None, kind, name, Jsonb(attributes),
        )
        span = Span(row["id"], dict(attributes))
        otel = _otel_tracer()
        if otel:
            from opentelemetry import trace

            context = trace.set_span_in_context(parent.otel) if parent and parent.otel else None
            span.otel = otel.start_span(f"{kind}:{name}", context=context, attributes={"run_id": self.run_id})
        started = time.perf_counter()
        try:
            yield span
        except BaseException as error:
            span.status = "error"
            span.attributes.setdefault("error", repr(error))
            raise
        finally:
            await fetch_one(
                "UPDATE agent_spans SET duration_ms = %s, status = %s, prompt_tokens = %s, completion_tokens = %s, "
                "attributes = %s WHERE id = %s RETURNING id",
                int((time.perf_counter() - started) * 1000), span.status, span.prompt_tokens, span.completion_tokens,
                Jsonb(span.attributes), span.id,
            )
            if span.otel:
                for key, value in span.attributes.items():
                    span.otel.set_attribute(key, value if isinstance(value, (str, int, float, bool)) else str(value))
                if span.prompt_tokens is not None:
                    span.otel.set_attribute("gen_ai.usage.input_tokens", span.prompt_tokens)
                    span.otel.set_attribute("gen_ai.usage.output_tokens", span.completion_tokens or 0)
                span.otel.end()

    async def event(self, kind: str, name: str, status: str = "ok", **attributes) -> None:
        async with self.span(kind, name, **attributes) as span:
            span.status = status
