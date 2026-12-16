"""Open Agent API streams on the local IPv4 loopback interface."""

import asyncio
import re

from ..contracts import ApiFault
from .driver import DriverAdapter


def create_backend(targets, evidence, **options):
    ports = {}
    for target in targets:
        endpoint = target["endpoint"]
        match = re.fullmatch(r"127\.0\.0\.1:([1-9][0-9]{0,4})", endpoint)
        if not match or int(match[1]) > 65535:
            raise ApiFault("INVALID_ARGUMENT", "loopback-tcp endpoint must be 127.0.0.1:<port>")
        ports[endpoint] = int(match[1])

    async def open_stream(target, limit):
        return await asyncio.open_connection("127.0.0.1", ports[target["endpoint"]], limit=limit)

    return DriverAdapter(targets, evidence, open_stream=open_stream, **options)
