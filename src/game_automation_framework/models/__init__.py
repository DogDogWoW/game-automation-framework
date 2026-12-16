from __future__ import annotations

import asyncio
import codecs
import hashlib
import io
import json
import os
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from typing import Any

import httpx
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from game_automation_framework.contracts import ApiFault, load_json, validate, validate_model_request
from game_automation_framework.ports import ModelReply, ModelRequest


DEFAULT_MAX_RESPONSE_BYTES = 1_048_576
_RAW_OUTPUT_CHARS = 4096
_ERROR_MESSAGES = {
    "UNSUPPORTED_CAPABILITY": "模型档案或设置不支持",
    "INVALID_ARGUMENT": "模型请求无效",
    "DEADLINE_EXCEEDED": "模型调用超时",
    "INTERNAL_ERROR": "模型输出无效",
    "SOURCE_UNAVAILABLE": "模型供应商调用失败",
    "PRECONDITION_FAILED": "模型调用已取消",
}
_TRANSPORTS = {
    "llamacpp_chat": ("chat_completions", "/chat/completions", False),
    "deepseek_responses": ("responses", "/responses", True),
}


class _InvalidOutput(ValueError):
    pass


class _ResponseLimit(_InvalidOutput):
    pass


class _StreamInterrupted(_InvalidOutput):
    pass


class _ProviderFailure(Exception):
    def __init__(self, completion: dict | None = None):
        self.completion = completion if isinstance(completion, dict) else {}


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _identity(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() and len(value) <= 256 else None


def flash_peak_microusd(uncached, cached, output):
    """Conservative USD estimate rounded up per call, reasoning included in output."""
    return (300 * uncached + 6 * cached + 1200 * output + 999) // 1000


def _measured_usage(completion: dict, adapter: str, model=None) -> dict:
    usage = completion.get("usage")
    counters = {}
    if isinstance(usage, dict):
        details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details")
        cached = details.get("cached_tokens") if isinstance(details, dict) else None
        if cached is None:
            cached = usage.get("prompt_cache_hit_tokens")
        mapping = ("prompt_tokens", "completion_tokens") if adapter == "llamacpp_chat" else (
            "input_tokens", "output_tokens",
        )
        for key, provider_key in zip(("input_tokens", "output_tokens"), mapping):
            count = usage.get(provider_key)
            if type(count) is int and count >= 0:
                counters[key] = count
        if type(cached) is int and 0 <= cached <= counters.get("input_tokens", -1):
            counters.update(cached_tokens=cached, uncached_tokens=counters["input_tokens"] - cached)
        output = usage.get("output_tokens_details")
        reasoning = output.get("reasoning_tokens") if isinstance(output, dict) else None
        if type(reasoning) is int and 0 <= reasoning <= counters.get("output_tokens", -1):
            counters["reasoning_tokens"] = reasoning
        if (model == "deepseek-flash" and adapter == "deepseek_responses"
                and "output_tokens" in counters and "uncached_tokens" in counters):
            counters["peak_cost_microusd"] = flash_peak_microusd(
                counters["uncached_tokens"], cached, counters["output_tokens"])
    return {"measurement": "reported" if counters else "unknown", **counters}


async def _response_chunks(response: httpx.Response, limit: int) -> AsyncIterator[bytes]:
    # Request identity encoding so decompressing one chunk cannot expand beyond the limit.
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise _InvalidOutput
    received = 0
    async for chunk in response.aiter_bytes():
        received += len(chunk)
        if received > limit:
            raise _ResponseLimit
        yield chunk


async def _sse_data(response: httpx.Response, limit: int) -> AsyncIterator[str]:
    decoder = io.IncrementalNewlineDecoder(codecs.getincrementaldecoder("utf-8-sig")("strict"), True)
    line_parts: list[str] = []
    data_fields: list[str] = []
    async for chunk in _response_chunks(response, limit):
        lines = decoder.decode(chunk).split("\n")
        for piece in lines[:-1]:
            line_parts.append(piece)
            line = "".join(line_parts)
            line_parts.clear()
            if line == "" and data_fields:
                yield "\n".join(data_fields)
                data_fields.clear()
            elif line == "data":
                data_fields.append("")
            elif line.startswith("data:"):
                data_fields.append(line[5:].removeprefix(" "))
        if lines[-1]:
            line_parts.append(lines[-1])
    # A final CR can terminate a blank line. EOF alone cannot commit an event.
    if decoder.decode(b"", final=True) == "\n" and not line_parts and data_fields:
        yield "\n".join(data_fields)


class HttpModelService:
    """Submit one model attempt within the Runtime's remaining deadline."""

    def __init__(
        self, profile: dict, *, profile_ref: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.profile = dict(profile)
        self.profile_ref = profile_ref
        self.client = httpx.AsyncClient(trust_env=False, transport=transport, timeout=None)

    async def close(self) -> None:
        await self.client.aclose()

    async def generate(self, request: ModelRequest, *, deadline: float) -> ModelReply:
        started = time.monotonic()
        profile = self.profile
        adapter = profile.get("adapter", "disabled")
        model = _identity(profile.get("model")) or "unconfigured"
        credential = None
        completion: dict = {}
        first_token_ms = None
        raw_output = ""
        effective: dict = {}
        audit = {"adapter": adapter, "submitted": False}

        def elapsed_ms() -> int:
            return int((time.monotonic() - started) * 1000)

        def collect(delta: str) -> None:
            nonlocal first_token_ms, raw_output
            if delta and first_token_ms is None:
                first_token_ms = elapsed_ms()
            raw_output += delta[:max(0, _RAW_OUTPUT_CHARS - len(raw_output))]

        def result(status: str, code: str | None = None, reason: str | None = None,
                   *, output: dict | None = None) -> ModelReply:
            details = {"reason": reason, "submitted": audit["submitted"]}
            if "failure_stage" in audit:
                details["failure_stage"] = audit["failure_stage"]
            if "http_status" in audit and reason == "MODEL_PROVIDER_FAILURE":
                details["http_status"] = audit["http_status"]
            error = ApiFault(code, _ERROR_MESSAGES[code], details).as_error() if code else None
            metadata = {
                "profile_ref": request.profile_ref, "requested_model": model,
                "effective_settings": effective, "version_pinned": False,
            }
            for field, value in (
                ("reported_model", completion.get("model")),
                ("backend_revision", completion.get("backend_revision") or completion.get("system_fingerprint")),
            ):
                identity = _identity(value)
                if identity and (not credential or credential not in identity):
                    metadata[field] = identity
            reply = ModelReply(
                request.model_request_id, request.attempt_id, status, output, error,
                elapsed_ms(), _measured_usage(completion, adapter, model), metadata, first_token_ms,
            )
            if request.audit_sink is not None:
                record = {**audit, **reply.as_dict()}
                record.pop("output")
                if raw_output:
                    redacted = raw_output.replace(credential, "[REDACTED]") if credential else raw_output
                    record["raw_output"] = redacted[:_RAW_OUTPUT_CHARS]
                evidence_ref = request.audit_sink(record)
                if raw_output and evidence_ref:
                    reply = replace(reply, raw_output_ref=evidence_ref)
            return reply

        def unsupported() -> ModelReply:
            return result("provider_error", "UNSUPPORTED_CAPABILITY", "MODEL_SETTING_UNSUPPORTED")

        def invalid_request() -> ModelReply:
            return result("provider_error", "INVALID_ARGUMENT", "MODEL_REQUEST_INVALID")

        def timeout() -> ModelReply:
            return result("timeout", "DEADLINE_EXCEEDED", "MODEL_DEADLINE_EXCEEDED")

        def invalid_output() -> ModelReply:
            return result("invalid_output", "INTERNAL_ERROR", "MODEL_OUTPUT_INVALID")

        def provider_failure() -> ModelReply:
            return result("provider_error", "SOURCE_UNAVAILABLE", "MODEL_PROVIDER_FAILURE")

        try:
            validate_model_request(request.as_dict())
            user_payload = load_json(request.messages[1]["content"])
            if not request.messages[0]["content"].strip() or not isinstance(user_payload, dict):
                return invalid_request()
            Draft202012Validator.check_schema(request.response_schema)
        except (ApiFault, SchemaError, TypeError, ValueError, RecursionError):
            return invalid_request()

        transport_kind = _TRANSPORTS.get(adapter)
        if transport_kind is None or (self.profile_ref is not None and self.profile_ref != request.profile_ref):
            return unsupported()
        api_kind, route, stream = transport_kind
        reasoning_mode = profile.get("reasoning_mode", "off")
        effort = profile.get("reasoning_effort")
        if "reasoning_effort" in request.limits:
            review = request.limits["reasoning_effort"]
            if (not stream or profile.get("model") != "deepseek-flash" or effort != "low"
                    or review != profile.get("escalation_effort")):
                return invalid_request()
            effort = review
        if effort is not None and (not stream or effort not in ("none", "low", "high", "max")
                                   or "reasoning_mode" in profile and effort != "none"):
            return unsupported()
        output_mode = profile.get("output_mode", "json_schema")
        max_tokens = profile.get("max_output_tokens", 512)
        total_deadline_ms = profile.get("total_deadline_ms", 8_000)
        limit = profile.get("max_response_bytes", DEFAULT_MAX_RESPONSE_BYTES)
        if (
            profile.get("api_kind", api_kind) != api_kind
            or profile.get("stream", stream) is not stream
            or reasoning_mode not in {"off", "default"}
            or output_mode not in {"json_schema", "json_object"}
            or not isinstance(profile.get("base_url"), str)
            or not _identity(profile.get("model"))
            or any(type(value) is not int or value <= 0 for value in (max_tokens, total_deadline_ms, limit))
            or (stream and "temperature" in profile)
        ):
            return unsupported()
        try:
            base_url = httpx.URL(profile["base_url"])
        except (httpx.InvalidURL, ValueError):
            return unsupported()
        if (
            base_url.scheme not in {"http", "https"}
            or not base_url.host
            or base_url.userinfo
            or base_url.query
            or base_url.fragment
        ):
            return unsupported()
        endpoint = base_url.copy_with(raw_path=base_url.raw_path.rstrip(b"/") + route.encode("ascii"))

        credential_env = profile.get("credential_env")
        credential = os.environ.get(credential_env) if credential_env else None
        if credential_env and not credential:
            return provider_failure()
        headers = {
            "Accept": "text/event-stream" if stream else "application/json",
            "Accept-Encoding": "identity",
            "Content-Type": "application/json",
        }
        if credential:
            headers["Authorization"] = f"Bearer {credential}"
        max_tokens = min(max_tokens, request.limits["max_output_tokens"])
        total_deadline_ms = min(total_deadline_ms, request.limits["total_deadline_ms"])
        format_spec = {"type": output_mode}
        if output_mode == "json_schema":
            format_spec.update(name="planner_decision", schema=request.response_schema)
        try:
            if stream:
                body = {
                    "model": model, "instructions": request.messages[0]["content"],
                    "input": request.messages[1]["content"], "text": {"format": format_spec},
                    "max_output_tokens": max_tokens, "stream": True,
                }
                if effort or reasoning_mode == "off":
                    body["reasoning"] = {"effort": effort or "none"}
            else:
                if output_mode == "json_schema":
                    format_spec = {
                        "type": "json_schema",
                        "json_schema": {"name": format_spec["name"], "schema": format_spec["schema"]},
                    }
                body = {
                    "model": model, "messages": list(request.messages),
                    "response_format": format_spec, "max_tokens": max_tokens, "stream": False,
                }
                if reasoning_mode == "off":
                    body["chat_template_kwargs"] = {"enable_thinking": False}
                if "temperature" in profile:
                    body["temperature"] = profile["temperature"]
            body_bytes = _json_bytes(body)
            schema_sha256 = _digest(_json_bytes(request.response_schema))
        except (TypeError, ValueError, RecursionError):
            return invalid_request()

        requested = {
            "model": model, "stream": stream, "reasoning_mode": reasoning_mode,
            "output_mode": output_mode, "max_output_tokens": max_tokens,
        }
        if effort:
            requested.pop("reasoning_mode")
            requested["reasoning_effort"] = effort
        if "temperature" in profile:
            requested["temperature"] = profile["temperature"]
        effective.update(dict.fromkeys(requested, "unverified"))
        effective.update(total_deadline_ms=total_deadline_ms, max_response_bytes=limit)
        audit.update(
            api_kind=api_kind, request_sha256=_digest(body_bytes),
            output_schema_sha256=schema_sha256, requested=requested,
        )

        if stream and model == "deepseek-flash" and profile.get("attempt_cost_upper_bound_microusd"):
            bound = flash_peak_microusd(len(body_bytes) + 1024, 0, max_tokens)
            if bound > profile["attempt_cost_upper_bound_microusd"]:
                return invalid_request()
        expires = min(deadline, started + total_deadline_ms / 1000)
        remaining = expires - time.monotonic()
        if remaining <= 0:
            return timeout()
        try:
            async with asyncio.timeout(remaining):
                audit["submitted"] = True
                exchange = time.perf_counter()
                try:
                    async with self.client.stream(
                        "POST", endpoint, content=body_bytes,
                        headers=headers, follow_redirects=False,
                    ) as response:
                        audit["http_status"] = response.status_code
                        response.raise_for_status()
                        if stream:
                            text, completion = await self._responses(response, limit, collect)
                        else:
                            text, completion, raw_output = await self._chat(response, limit)
                finally:
                    audit["provider_exchange_ms"] = (time.perf_counter() - exchange) * 1000
                effective["stream"] = stream
                candidate = load_json(text) if isinstance(text, str) else None
                if not isinstance(candidate, dict):
                    raise _InvalidOutput
                validate(request.response_schema, candidate)
                if time.monotonic() >= expires:
                    raise TimeoutError
        except asyncio.CancelledError as error:
            try:
                reply = result("cancelled", "PRECONDITION_FAILED", "MODEL_REQUEST_CANCELLED")
                error.model_attempt = reply.as_dict()
            finally:
                raise error
        except (TimeoutError, httpx.TimeoutException):
            return timeout()
        except httpx.HTTPStatusError:
            return provider_failure()
        except _ProviderFailure as error:
            completion = error.completion
            audit["failure_stage"] = "provider_rejection"
            return provider_failure()
        except (_StreamInterrupted, httpx.RemoteProtocolError, httpx.ReadError):
            if 200 <= audit.get("http_status", 0) < 300:
                audit["failure_stage"] = "interrupted"
                return invalid_output()
            audit["failure_stage"] = "transport_error"
            return provider_failure()
        except httpx.HTTPError:
            audit["failure_stage"] = "transport_error"
            return provider_failure()
        except _ResponseLimit:
            audit["failure_stage"] = "response_limit"
            return invalid_output()
        except (ApiFault, ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
            return invalid_output()

        return result("completed", output=candidate)

    async def _chat(self, response: httpx.Response, limit: int) -> tuple[str | None, dict, str]:
        content = bytearray()
        async for chunk in _response_chunks(response, limit):
            content.extend(chunk)
        completion = load_json(content)
        if completion.get("error"):
            raise _ProviderFailure(completion)
        choices = completion.get("choices", [])
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            return None, completion, ""
        choice = choices[0]
        message = choice.get("message")
        if not isinstance(message, dict) or message.get("refusal"):
            return None, completion, ""
        text = message.get("content")
        if not isinstance(text, str):
            return None, completion, ""
        return (text if choice.get("finish_reason") == "stop" else None), completion, text[:_RAW_OUTPUT_CHARS]

    async def _responses(
        self, response: httpx.Response, limit: int, collect: Callable[[str], None],
    ) -> tuple[str | None, dict]:
        if response.headers.get("content-type", "").partition(";")[0].strip().lower() != "text/event-stream":
            raise _InvalidOutput
        parts: list[str] = []
        output_key = None
        async for data in _sse_data(response, limit):
            if data == "[DONE]":
                break
            event = load_json(data)
            kind = event.get("type")
            if kind == "response.output_text.delta":
                key = (event.get("output_index"), event.get("content_index"))
                if output_key is not None and key != output_key:
                    raise _InvalidOutput
                output_key = key
                delta = event["delta"]
                if not isinstance(delta, str):
                    raise _InvalidOutput
                parts.append(delta)
                collect(delta)
            elif kind == "response.completed":
                completion = event["response"]
                if completion.get("status") != "completed":
                    return "", completion
                texts = []
                text_key = None
                for output_index, item in enumerate(completion.get("output", [])):
                    if item.get("type") == "reasoning":
                        continue
                    if item.get("type") != "message" or item.get("status", "completed") != "completed":
                        return "", completion
                    for content_index, content in enumerate(item["content"]):
                        if content["type"] == "refusal":
                            return "", completion
                        if content["type"] == "output_text":
                            texts.append(content["text"])
                            text_key = (output_index, content_index)
                if len(texts) != 1 or (parts and "".join(parts) != texts[0]):
                    return "", completion
                if output_key is not None and any(
                    value is not None and (type(value) is not int or value != index)
                    for value, index in zip(output_key, text_key)
                ):
                    return "", completion
                if not parts and isinstance(texts[0], str):
                    collect(texts[0])
                return texts[0], completion
            elif kind == "response.incomplete":
                return "", event["response"]
            elif kind in {"error", "response.failed"}:
                raise _ProviderFailure(event.get("response"))
        raise _StreamInterrupted
