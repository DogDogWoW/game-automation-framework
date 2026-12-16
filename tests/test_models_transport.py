import asyncio
from dataclasses import replace
import hashlib
import json
import time

import httpx
import pytest

from game_automation_framework.contracts import validate_model_reply
from game_automation_framework.models import HttpModelService
from game_automation_framework.ports import ModelRequest


_REQUEST = ModelRequest(
    model_request_id="planning-1",
    attempt_id="attempt-1",
    profile_ref="test",
    messages=(
        {"role": "system", "content": "Return a candidate decision"},
        {"role": "user", "content": '{"target":"练习"}'},
    ),
    response_schema={"type": "object"},
    limits={"total_deadline_ms": 1000, "max_output_tokens": 300},
)

_CHAT = {"adapter": "llamacpp_chat", "base_url": "http://127.0.0.1:9999/v1", "model": "qwen"}
_RESPONSES = {
    "adapter": "deepseek_responses",
    "api_kind": "responses",
    "stream": True,
    "base_url": "https://example.invalid",
    "model": "deepseek",
}
_TEXT = '{"kind":"finish"}'


def _run(profile, handler, budget=1, *, request=_REQUEST, profile_ref="test"):
    async def run():
        service = HttpModelService(profile, profile_ref=profile_ref, transport=httpx.MockTransport(handler))
        try:
            reply = await service.generate(request, deadline=time.monotonic() + budget)
            validate_model_reply(reply.as_dict())
            assert reply.model_request_id == request.model_request_id
            assert reply.attempt_id == request.attempt_id
            assert type(reply.elapsed_ms) is int and reply.elapsed_ms >= 0
            return reply
        finally:
            await service.close()

    return asyncio.run(run())


def test_model_chat_payload_and_result():
    def mock(request):
        body = json.loads(request.content)
        assert request.url.path == "/v1/chat/completions"
        assert body["messages"] == list(_REQUEST.messages)
        assert body["max_tokens"] == 300
        assert body["response_format"]["json_schema"]["schema"] == _REQUEST.response_schema
        assert body["chat_template_kwargs"] == {"enable_thinking": False}
        assert body["stream"] is False and "instructions" not in body
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {"content": _TEXT}}],
            "model": "qwen-tested",
            "usage": {"prompt_tokens": 30, "completion_tokens": 6},
        })

    audit = []
    reply = _run(_CHAT, mock, request=replace(_REQUEST, audit_sink=audit.append))
    assert reply.output == json.loads(_TEXT)
    assert reply.error is None and reply.status == "completed"
    assert reply.usage == {"measurement": "reported", "input_tokens": 30, "output_tokens": 6}
    assert reply.first_token_ms is None
    assert reply.metadata["effective_settings"]["reasoning_mode"] == "unverified"
    assert reply.metadata["reported_model"] == "qwen-tested"
    assert reply.metadata["requested_model"] == "qwen"
    assert reply.metadata["version_pinned"] is False
    assert len(audit) == 1 and audit[0]["provider_exchange_ms"] > 0


def _event(kind, **fields):
    return "data: " + json.dumps({"type": kind, **fields}) + "\n\n"


def _sse(data):
    return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=data)


def test_model_responses_completed_stream():
    def mock(request):
        assert request.url.path == "/responses"
        body = json.loads(request.content)
        assert body["reasoning"] == {"effort": "none"}
        assert body["instructions"] == _REQUEST.messages[0]["content"]
        assert body["input"] == _REQUEST.messages[1]["content"]
        assert body["max_output_tokens"] == 300
        assert body["text"]["format"]["schema"] == _REQUEST.response_schema
        assert body["stream"] is True and "messages" not in body
        return _sse(
            ": keepalive\n\n"
            + _event("response.output_text.delta", output_index=0, content_index=0, delta=_TEXT)
            + _event("response.completed", response={
                "status": "completed",
                "model": "deepseek-tested",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": _TEXT}]}],
                "usage": {
                    "input_tokens": 30, "output_tokens": 5,
                    "input_tokens_details": {"cached_tokens": 16},
                },
                "system_fingerprint": "build-9",
            })
        )

    reply = _run(_RESPONSES, mock)
    assert reply.output == json.loads(_TEXT)
    assert reply.usage == {"measurement": "reported", "input_tokens": 30, "output_tokens": 5,
                           "cached_tokens": 16, "uncached_tokens": 14}
    assert type(reply.first_token_ms) is int and 0 <= reply.first_token_ms <= reply.elapsed_ms
    assert reply.metadata["backend_revision"] == "build-9"


@pytest.mark.parametrize("suffix,reason", [
    ("", "MODEL_OUTPUT_INVALID"),
    ("data: [DONE]\n\n", "MODEL_OUTPUT_INVALID"),
    (_event("response.incomplete", response={"status": "incomplete"}), "MODEL_OUTPUT_INVALID"),
    (_event("error", message="provider failed"), "MODEL_PROVIDER_FAILURE"),
])
def test_model_sse_does_not_return_partial_decision(suffix, reason):
    data = _event("response.output_text.delta", delta=_TEXT) + suffix
    reply = _run(_RESPONSES, lambda request: _sse(data))
    assert reply.output is None and reply.status != "completed"
    assert reply.error["details"]["reason"] == reason
    if suffix in ("", "data: [DONE]\n\n"):
        assert reply.error["details"]["failure_stage"] == "interrupted"


def test_model_disabled_and_exhausted_budget_skip_http():
    def mock(request):
        pytest.fail("disabled or expired profile must not call HTTP")

    disabled = _run({"adapter": "disabled"}, mock)
    assert disabled.error["code"] == "UNSUPPORTED_CAPABILITY"
    mismatched = _run(_CHAT, mock, profile_ref="another-profile")
    assert mismatched.error["code"] == "UNSUPPORTED_CAPABILITY"
    expired = _run(_CHAT, mock, budget=0)
    assert expired.status == "timeout"
    assert expired.error["code"] == "DEADLINE_EXCEEDED"
    assert expired.error["details"]["submitted"] is False


def test_model_timeout_does_not_restart_attempt():
    calls = 0

    async def mock(request):
        nonlocal calls
        calls += 1
        await asyncio.sleep(10)

    expired = _run(_CHAT, mock, request=replace(
        _REQUEST, limits={**_REQUEST.limits, "total_deadline_ms": 30},
    ))
    assert expired.error["code"] == "DEADLINE_EXCEEDED"
    assert expired.usage == {"measurement": "unknown"}
    assert expired.error["details"]["submitted"] is True
    assert calls == 1


def test_model_cancel_closes_stream_without_emitting_candidate():
    async def run():
        partial = asyncio.Event()
        closed = asyncio.Event()
        records = []

        def audit(record):
            records.append(record)
            return "evidence:model-cancelled"

        class PendingStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield _event("response.output_text.delta", delta=_TEXT).encode()
                partial.set()
                await asyncio.Future()

            async def aclose(self):
                closed.set()

        service = HttpModelService(_RESPONSES, transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, headers={"Content-Type": "text/event-stream"}, stream=PendingStream(),
            ),
        ))
        try:
            task = asyncio.create_task(
                service.generate(replace(_REQUEST, audit_sink=audit), deadline=time.monotonic() + 2),
            )
            await asyncio.wait_for(partial.wait(), timeout=1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await task
            assert closed.is_set()
            attempt = cancelled.value.model_attempt
            validate_model_reply(attempt)
            assert attempt["usage"] == {"measurement": "unknown"}
            assert attempt["status"] == "cancelled"
            assert attempt["error"]["details"]["reason"] == "MODEL_REQUEST_CANCELLED"
            assert attempt["raw_output_ref"] == "evidence:model-cancelled"
            assert attempt["first_token_ms"] is not None
            assert records[0]["raw_output"] == _TEXT
        finally:
            await service.close()

    asyncio.run(run())

@pytest.mark.parametrize("profile", [_CHAT, _RESPONSES])
def test_model_response_byte_limit_applies_before_parse_and_closes_stream(profile):
    closed = False

    class Oversize(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b" " * 64
            yield b" " * 65
            pytest.fail("response should close without reading remaining bytes")

        async def aclose(self):
            nonlocal closed
            closed = True

    def mock(request):
        assert request.headers["Accept-Encoding"] == "identity"
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Oversize())

    reply = _run({**profile, "max_response_bytes": 128}, mock)
    assert reply.error["details"]["reason"] == "MODEL_OUTPUT_INVALID"
    assert reply.usage == {"measurement": "unknown"}
    assert reply.error["details"]["failure_stage"] == "response_limit"
    assert reply.metadata["effective_settings"]["max_response_bytes"] == 128
    assert closed


def test_model_sse_accepts_chunked_utf8_and_multiline_events():
    candidate = '{"reason":"练习"}'
    payload = (
        ': open\r\n\r\n'
        + _event("response.output_text.delta", delta=candidate).replace("\n", "\r\n")
        + 'data: {"type":"response.completed",\r'
        + 'data: "response":' + json.dumps({
            "status": "completed",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": candidate}]}],
        }, ensure_ascii=False)
        + '}\r\r'
    ).encode()

    class Fragmented(httpx.AsyncByteStream):
        async def __aiter__(self):
            for byte in payload:
                yield bytes([byte])

    reply = _run(_RESPONSES, lambda request: httpx.Response(
        200, headers={"Content-Type": "text/event-stream"}, stream=Fragmented(),
    ))
    assert reply.output == json.loads(candidate)
    assert reply.usage == {"measurement": "unknown"}
    assert reply.first_token_ms is not None


def test_model_sse_read_error_preserves_unknown_usage_and_first_content():
    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _event("response.output_text.delta", delta=_TEXT).encode()
            raise httpx.ReadError("interrupted")

    reply = _run(_RESPONSES, lambda request: httpx.Response(
        200, headers={"Content-Type": "text/event-stream"}, stream=BrokenStream(),
    ))
    assert reply.error["details"]["reason"] == "MODEL_OUTPUT_INVALID"
    assert reply.usage == {"measurement": "unknown"}
    assert reply.error["details"]["failure_stage"] == "interrupted"
    assert 0 <= reply.first_token_ms <= reply.elapsed_ms


def test_model_incomplete_response_keeps_provider_reported_usage():
    usage = {"input_tokens": 50, "output_tokens": 10}
    data = _event("response.incomplete", response={"status": "incomplete", "usage": usage})
    reply = _run(_RESPONSES, lambda request: _sse(data))
    assert reply.error["details"]["reason"] == "MODEL_OUTPUT_INVALID"
    assert reply.usage == {"measurement": "reported", **usage}
    assert reply.attempt_id == _REQUEST.attempt_id


def test_model_json_object_profile_and_actual_request_digest():
    def mock(request):
        nonlocal request_sha256
        request_sha256 = hashlib.sha256(request.content).hexdigest()
        body = json.loads(request.content)
        assert body["response_format"] == {"type": "json_object"}
        assert body["temperature"] == 0.4
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {"content": _TEXT}}],
        })

    request_sha256 = None
    records = []
    reply = _run(
        {**_CHAT, "output_mode": "json_object", "temperature": 0.4}, mock,
        request=replace(_REQUEST, audit_sink=records.append),
    )
    assert records[0]["request_sha256"] == request_sha256
    assert len(records[0]["output_schema_sha256"]) == 64
    assert records[0]["requested"]["temperature"] == 0.4
    assert records[0]["submitted"] is True
    assert reply.metadata["effective_settings"]["temperature"] == "unverified"
    assert reply.usage == {"measurement": "unknown"}


@pytest.mark.parametrize("text", ["{", '{"kind":1}', '{"kind":"finish","kind":"finish"}', "[]"])
def test_model_validates_json_and_schema_before_completing(text):
    records = []

    def audit(record):
        records.append(record)
        return "evidence:model-invalid"

    request = replace(
        _REQUEST, audit_sink=audit, response_schema={
            "type": "object", "required": ["kind"],
            "properties": {"kind": {"const": "finish"}},
        },
    )
    reply = _run(_CHAT, lambda request: httpx.Response(200, json={
        "choices": [{"finish_reason": "stop", "message": {"content": text}}],
        "usage": {"prompt_tokens": -1, "completion_tokens": True},
    }), request=request)
    assert reply.status == "invalid_output" and reply.output is None
    assert reply.error["details"]["reason"] == "MODEL_OUTPUT_INVALID"
    assert reply.raw_output_ref == "evidence:model-invalid"
    assert reply.usage == {"measurement": "unknown"}
    assert records[0]["raw_output"] == text


def test_model_sse_requires_completion_for_the_same_output():
    data = _event("response.output_text.delta", output_index=1, content_index=0, delta=_TEXT)
    data += _event("response.completed", response={
        "status": "completed",
        "output": [{"type": "message", "content": [{"type": "output_text", "text": _TEXT}]}],
    })
    reply = _run(_RESPONSES, lambda request: _sse(data))
    assert reply.status == "invalid_output" and reply.output is None


def test_model_preserves_only_bounded_redacted_raw_candidate(monkeypatch):
    secret = "credential-not-for-audit"
    monkeypatch.setenv("TEST_MODEL_KEY", secret)
    records = []
    text = secret + ("x" * 8192)
    reply = _run(
        {**_CHAT, "credential_env": "TEST_MODEL_KEY"},
        lambda request: httpx.Response(200, json={
            "choices": [{"finish_reason": "length", "message": {"content": text}}],
            "model": secret,
        }),
        request=replace(_REQUEST, audit_sink=records.append),
    )
    assert reply.status == "invalid_output"
    assert secret not in json.dumps(reply.as_dict())
    assert 0 < len(records[0]["raw_output"]) <= 4096
    assert records[0]["raw_output"].startswith("[REDACTED]")
    assert secret not in json.dumps(records)


def test_model_provider_error_keeps_http_status_without_response_body():
    reply = _run(_CHAT, lambda request: httpx.Response(503, text="provider secret"))
    assert reply.status == "provider_error" and reply.output is None
    assert reply.error["code"] == "SOURCE_UNAVAILABLE"
    assert reply.error["details"]["http_status"] == 503
    assert "provider secret" not in json.dumps(reply.as_dict())


def test_model_rejects_non_json_user_input_and_invalid_schema_without_http():
    def mock(request):
        pytest.fail("invalid model request must not call HTTP")

    invalid_messages = (_REQUEST.messages[0], {"role": "user", "content": "not JSON"})
    for request in (
        replace(_REQUEST, messages=invalid_messages),
        replace(_REQUEST, response_schema={"type": "unregistered"}),
    ):
        reply = _run(_CHAT, mock, request=request)
        assert reply.error["code"] == "INVALID_ARGUMENT"
        assert reply.error["details"]["submitted"] is False


@pytest.mark.parametrize("effort", ["none", "low", "high", "max"])
def test_flash_usage_and_cost(effort):
    def mock(request):
        assert json.loads(request.content)["reasoning"] == {"effort": effort}
        return _sse(_event("response.completed", response={
            "status": "completed",
            "output": [{"type": "reasoning"}, {"type": "message", "content": [{"type": "output_text", "text": _TEXT}]}],
            "usage": dict(input_tokens=100, output_tokens=10, input_tokens_details=dict(cached_tokens=50),
                          output_tokens_details=dict(reasoning_tokens=4)),
        }))
    reply = _run(dict(_RESPONSES, model="deepseek-flash", reasoning_effort=effort), mock)
    assert reply.usage["peak_cost_microusd"] == 28
    assert reply.usage["uncached_tokens"] == 50 and reply.usage["reasoning_tokens"] == 4


def test_flash_rejects_insufficient_reservation_without_submit():
    def unreachable(_):
        pytest.fail("no submission allowed")
    reply = _run(dict(_RESPONSES, model="deepseek-flash", attempt_cost_upper_bound_microusd=1), unreachable)
    assert reply.status == "provider_error" and not reply.error["details"]["submitted"]


def test_flash_review_is_scoped_to_one_authorized_attempt():
    from game_automation_framework.config import _planner_policy
    from game_automation_framework.contracts import ApiFault

    profile = dict(_RESPONSES, model="deepseek-flash")
    policy = _planner_policy("test", profile)
    assert (policy.reasoning_effort, policy.escalation_effort) == ("low", "max")
    assert _planner_policy("test", dict(_CHAT)).reasoning_effort is None
    for settings, expected in ((dict(reasoning_mode="off"), "none"), (dict(reasoning_effort="low"), "low"),
                               (dict(reasoning_effort="high"), "high"), (dict(reasoning_effort="max"), "max")):
        fixed = _planner_policy("test", dict(_RESPONSES, model="deepseek-flash", **settings))
        assert fixed.reasoning_effort == expected and fixed.escalation_effort == "off"
    with pytest.raises(ApiFault):
        _planner_policy("test", dict(profile, reasoning_effort="none"))
    efforts = []

    def mock(request):
        body = json.loads(request.content)
        assert body["max_output_tokens"] == 300 and body["text"]["format"]["type"] == "json_object"
        efforts.append(body["reasoning"]["effort"])
        return _sse(_event("response.completed", response={
            "status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": _TEXT}]}],
        }))

    review = replace(_REQUEST, limits=dict(_REQUEST.limits, reasoning_effort="max"))
    for req in (_REQUEST, review, _REQUEST):
        assert _run(profile, mock, request=req).status == "completed"
    for other in (_CHAT, dict(profile, escalation_effort="high"), dict(profile, reasoning_effort="none")):
        assert not _run(other, mock, request=review).error["details"]["submitted"]
    assert efforts == ["low", "max", "low"]
