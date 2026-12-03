"""OpenTelemetry tracing for calls, with no conversation content in the spans.

Pipecat traces every turn and service call, but its spans carry content: the STT span holds the transcript
(before verification, the borrower reading out their date of birth and PIN), the LLM span the full prompt and
reply, the TTS span the text. AllowListExporter keeps only the attribute keys listed here and drops the rest
before anything leaves the process, the OpenTelemetry Collector's redaction processor (allowed_keys) done
in-process. An allow-list, not a block-list: when a Pipecat upgrade adds a new content attribute, it is dropped
by default. What was said lives in the transcript store (redacted, retained 180 days, erasable), linked to the
trace by attempt.id; the OpenTelemetry GenAI conventions also leave message content out unless asked for.

On:  TRACING=on, OTEL_EXPORTER_OTLP_ENDPOINT (default http://localhost:4318/v1/traces; Jaeger in docker compose).
"""

import os

from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter
from opentelemetry.trace import Status

ALLOWED = {
    # what ran, and how long it took (Pipecat)
    "gen_ai.provider.name", "gen_ai.request.model", "gen_ai.operation.name", "gen_ai.output.type", "stream",
    "tool_count", "metrics.ttfb", "metrics.character_count", "gen_ai.usage.input_tokens",
    "gen_ai.usage.output_tokens", "vad_enabled", "is_final", "language",
    "conversation.id", "conversation.type", "turn.number", "turn.type", "turn.duration_seconds",
    "turn.was_interrupted", "turn.ended_by_conversation_end", "turn.user_bot_latency_seconds",
    # which call, and what handled it (ours)
    "attempt.id", "call.sid", "agent.version", "agent.model", "agent.prompt", "rules.version", "corpus.version",
    "voice.stack", "voice.turn_mode",
    # what happened in a turn (ours: names and counts, never text)
    "tool.name", "guard.rules", "review.verdict", "review.failed",
    "exception.type",
}


def allowed(attributes):
    return {k: v for k, v in (attributes or {}).items() if k in ALLOWED}


def clean(span):
    """A copy of the span with only allowed attributes, events reduced to their type, and no status message
    (an error's text can echo the request)."""
    events = [type(e)(e.name, allowed(e.attributes), e.timestamp) for e in span.events]
    status = Status(span.status.status_code)
    return ReadableSpan(name=span.name, context=span.context, parent=span.parent, resource=span.resource,
                        attributes=allowed(span.attributes), events=events, links=span.links, kind=span.kind,
                        status=status, start_time=span.start_time, end_time=span.end_time,
                        instrumentation_scope=span.instrumentation_scope)


class AllowListExporter(SpanExporter):
    """Wraps the real exporter; every span is cleaned on the way out."""

    def __init__(self, inner):
        self._inner = inner

    def export(self, spans):
        return self._inner.export([clean(s) for s in spans])

    def shutdown(self):
        self._inner.shutdown()

    def force_flush(self, timeout_millis=30000):
        return self._inner.force_flush(timeout_millis)


_enabled = None


def setup(service="yk-voice-agent"):
    """Turns tracing on when TRACING=on, once per process (OpenTelemetry has one global tracer provider).
    Returns True if spans will be exported."""
    global _enabled
    if _enabled is not None:
        return _enabled
    _enabled = False
    if os.environ.get("TRACING") != "on":
        return False
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from pipecat.utils.tracing.setup import setup_tracing

    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318/v1/traces")
    _enabled = setup_tracing(service, exporter=AllowListExporter(OTLPSpanExporter(endpoint=endpoint)))
    return _enabled


def call_attributes(attempt_id, call_sid, versions):
    """On every span of the call: which attempt (the key to the transcript store) and what handled it."""
    v = versions or {}
    attributes = {"attempt.id": str(attempt_id or ""), "call.sid": call_sid or "",
                  "agent.version": v.get("agent", ""), "agent.model": v.get("model", ""),
                  "agent.prompt": v.get("prompt", ""), "rules.version": v.get("rules", ""),
                  "corpus.version": v.get("corpus", ""), "voice.stack": v.get("stack", ""),
                  "voice.turn_mode": v.get("turns", "")}
    return {k: val for k, val in attributes.items() if val}
