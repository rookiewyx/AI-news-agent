"""Opt-in OpenTelemetry export with no prompts or source content in spans."""
from contextlib import nullcontext
import os


class Tracing:
    def __init__(self, provider=None):
        self.provider = provider
        self.tracer = provider.get_tracer("frontier-radar") if provider else None

    @classmethod
    def from_env(cls):
        endpoint = os.getenv("RADAR_OTLP_ENDPOINT", "").strip()
        if not endpoint:
            return cls()
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        provider = TracerProvider(resource=Resource.create({"service.name": "frontier-radar"}))
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, timeout=3)))
        return cls(provider)

    def span(self, name, **attributes):
        if self.tracer:
            return self.tracer.start_as_current_span(name, attributes=attributes, record_exception=False,
                                                     set_status_on_exception=False)
        return nullcontext(None)

    def shutdown(self):
        if self.provider:
            self.provider.shutdown()


def trace_fields(span):
    return {"trace_id": f"{span.get_span_context().trace_id:032x}"} if span else {}
