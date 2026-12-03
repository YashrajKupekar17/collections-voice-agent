"""Nothing said on a call may reach a span. Uses Pipecat's own attribute functions, so a Pipecat upgrade that
starts recording something new fails here, not in production."""

import json

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pipecat.utils.tracing.service_attributes import (add_llm_span_attributes, add_stt_span_attributes,
                                                      add_tts_span_attributes)

from voice.tracing import AllowListExporter, call_attributes

SECRETS = ["1992-05-05", "411014", "Rahul Sharma", "+919811111111", "5000", "I lost my job"]


def exported_spans(protected=True):
    memory = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(AllowListExporter(memory) if protected else memory))
    tracer = provider.get_tracer("test")
    attrs = call_attributes(42, "CA123", {"agent": "guarded-v1", "model": "gpt-4.1-mini", "prompt": "ab12"})
    with tracer.start_as_current_span("stt", attributes=attrs) as span:
        add_stt_span_attributes(span, service_name="DeepgramSTTService", model="nova-3", operation_name="stt",
                                transcript="It's 1992-05-05, PIN 411014", is_final=True, ttfb=0.2)
    with tracer.start_as_current_span("llm", attributes=attrs) as span:
        messages = [{"role": "system", "content": "The account holder is Rahul Sharma, phone +919811111111."},
                    {"role": "user", "content": "I lost my job"}]
        add_llm_span_attributes(span, service_name="OpenAILLMService", model="gpt-4.1-mini", stream=True,
                                messages=json.dumps(messages), output="Your overdue is 5000 rupees.",
                                system_instructions=messages[0]["content"], ttfb=0.7)
        try:
            raise ValueError("bad request for Rahul Sharma 411014")
        except ValueError as e:
            span.record_exception(e)
    with tracer.start_as_current_span("tts", attributes=attrs) as span:
        add_tts_span_attributes(span, service_name="DeepgramTTSService", model="aura-2", voice_id="thalia",
                                text="Your overdue is 5000 rupees, Rahul Sharma.", ttfb=0.3)
    return memory.get_finished_spans()


def leaked(spans):
    dump = json.dumps([{"a": dict(s.attributes), "e": [dict(e.attributes) for e in s.events],
                        "s": s.status.description} for s in spans], default=str)
    return [s for s in SECRETS if s in dump]


def test_pipecat_spans_carry_content_unless_filtered():
    assert leaked(exported_spans(protected=False)) == SECRETS  # the control: this is what we are stopping
    assert leaked(exported_spans()) == []


def test_timings_models_and_the_attempt_id_still_reach_the_span():
    stt, llm, tts = exported_spans()
    assert stt.attributes["metrics.ttfb"] == 0.2 and llm.attributes["gen_ai.request.model"] == "gpt-4.1-mini"
    assert llm.attributes["attempt.id"] == "42" and tts.attributes["agent.prompt"] == "ab12"
    assert llm.events[0].attributes == {"exception.type": "ValueError"}  # the type, not the message
