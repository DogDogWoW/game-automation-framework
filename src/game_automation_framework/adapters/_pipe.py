"""Agent API 1.2 framing and local Windows named pipe connection."""

import asyncio
import json
from time import perf_counter
from uuid import uuid4


class NativeError(Exception):
    def __init__(self, error):
        self.error = error
        self.code = error.get("code", "INVALID_RESPONSE")
        super().__init__(error.get("message", self.code))


async def open_pipe(endpoint, limit):
    loop = asyncio.get_running_loop()
    connect = getattr(loop, "create_pipe_connection", None)
    if connect is None:
        raise OSError("Windows Proactor event loop is required for the driver pipe")
    reader = asyncio.StreamReader(limit=limit)
    protocol = asyncio.StreamReaderProtocol(reader)
    transport, _ = await connect(lambda: protocol, endpoint)
    return reader, asyncio.StreamWriter(transport, protocol, reader, loop)


class Connection:
    def __init__(self, reader, writer, on_event, limit):
        self.writer = writer
        self.pending = {}
        self.write_lock = asyncio.Lock()
        self.task = asyncio.create_task(self._read(reader, on_event, limit))

    @property
    def closed(self):
        return self.task.done() or self.writer.is_closing()

    async def call(self, method, params, deadline, metrics=None, *, before_write=None, request_id=None):
        request_id = request_id or uuid4().hex
        if request_id in self.pending:
            raise ValueError("Duplicate in-flight RPC identifier")
        encode_start = perf_counter()
        data = json.dumps({"requestId": request_id, "method": method, "params": params},
                          ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        future = asyncio.get_running_loop().create_future()
        frame = data.encode("utf-8") + b"\n"
        if metrics is not None:
            metrics.update(request_bytes=len(frame), encode_ms=(perf_counter() - encode_start) * 1000)
        self.pending[request_id] = (future, metrics)
        try:
            async with asyncio.timeout_at(deadline):
                async with self.write_lock:
                    if self.closed:
                        raise OSError("driver stream disconnected")
                    if before_write is not None:
                        before_write()
                    if metrics is not None:
                        metrics["_sent_at"] = perf_counter()
                    self.writer.write(frame)
                    await self.writer.drain()
                return await future
        finally:
            if metrics is not None:
                metrics.pop("_sent_at", None)
            self.pending.pop(request_id, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()

    async def _read(self, reader, on_event, limit):
        failure = OSError("driver stream disconnected")
        try:
            while line := await reader.readline():
                if len(line) > limit or not line.endswith(b"\n"):
                    raise ValueError("invalid or oversized NDJSON frame")
                decode_start = perf_counter()
                value = json.loads(line.decode("utf-8"))
                if not isinstance(value, dict):
                    raise ValueError("invalid NDJSON message")
                if "eventSeq" in value:
                    on_event(value, len(line))
                    continue
                pending = self.pending.get(value.get("requestId"))
                if pending is None:
                    continue
                future, metrics = pending
                if future.done():
                    continue
                if metrics is not None:
                    metrics.update(response_bytes=len(line), decode_ms=(perf_counter() - decode_start) * 1000)
                    if (sent_at := metrics.get("_sent_at")) is not None:
                        metrics["in_flight_ms"] = (decode_start - sent_at) * 1000
                if value.get("ok") is True and "result" in value:
                    future.set_result(value["result"])
                elif value.get("ok") is False and isinstance(value.get("error"), dict):
                    future.set_exception(NativeError(value["error"]))
                else:
                    raise ValueError("invalid driver response")
        except (OSError, ValueError, TypeError) as error:
            failure = OSError(str(error))
        finally:
            for future, _ in self.pending.values():
                if not future.done():
                    future.set_exception(failure)
            self.writer.close()

    async def close(self):
        self.writer.transport.abort()
        self.task.cancel()
        await asyncio.gather(self.task, self.writer.wait_closed(), return_exceptions=True)
