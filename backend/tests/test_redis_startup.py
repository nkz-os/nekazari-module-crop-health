"""Redis may be late or silent: the service keeps its client and its probes keep answering."""
import asyncio
import time

import httpx
import pytest
from httpx import ASGITransport

from app import main
from app.config import get_settings
from app.services import redis_state as rs

STARTUP_PROBE_TIMEOUT_S = 1.0  # the shortest of the three probes that ask /health


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def app_only_needs_redis(monkeypatch):
    monkeypatch.setattr(main, "ensure_signature_enforced", lambda: None)
    monkeypatch.setattr(main, "_redis_state", None)  # restored afterwards


class RedisServer:
    """Answers the few commands used here over the real protocol; ``silent`` accepts and never answers."""

    def __init__(self):
        self.silent = False
        self._server = None
        self._writers = []

    async def start(self, port=0):
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", port)
        return self._server.sockets[0].getsockname()[1]

    async def stop(self):
        for w in self._writers:
            w.close()
        if self._server:
            self._server.close()

    async def _serve(self, reader, writer):
        self._writers.append(writer)
        try:
            while line := await reader.readline():
                args = []
                for _ in range(int(line[1:])):
                    size = int((await reader.readline())[1:])
                    args.append((await reader.readexactly(size + 2))[:-2])
                if not self.silent:
                    writer.write(b"+PONG\r\n" if args[0].upper() == b"PING" else b"+OK\r\n")
                    await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass


@pytest.fixture
async def server(monkeypatch):
    s = RedisServer()
    port = await s.start()
    monkeypatch.setattr(get_settings(), "redis_url", f"redis://127.0.0.1:{port}/0")
    monkeypatch.setattr(get_settings(), "redis_password", "")
    s.port = port
    yield s
    await s.stop()


async def _health():
    async with httpx.AsyncClient(transport=ASGITransport(app=main.app), base_url="http://t") as c:
        answer = await c.get("/health")
    assert answer.status_code == 200
    return answer.json()


@pytest.mark.anyio
async def test_a_redis_that_arrives_late_is_used_without_a_restart(server):
    await server.stop()
    async with main.lifespan(main.app):
        assert await main.get_redis_state().set_json("k", {}, 10) is False
        assert (await _health())["redis"] == "error"
        await server.start(server.port)
        assert await main.get_redis_state().set_json("k", {}, 10) is True
        assert (await _health())["redis"] == "connected"


@pytest.mark.anyio
@pytest.mark.parametrize("silent_from_the_start", [True, False])
async def test_a_silent_redis_neither_hangs_the_probes_nor_the_commands(server, monkeypatch, silent_from_the_start):
    monkeypatch.setattr(rs, "SOCKET_TIMEOUT_S", 1.5)
    server.silent = silent_from_the_start
    async with main.lifespan(main.app):
        server.silent = True
        started = time.monotonic()
        assert (await asyncio.wait_for(_health(), 5))["redis"] == "error"
        assert time.monotonic() - started < STARTUP_PROBE_TIMEOUT_S
        assert await asyncio.wait_for(main.get_redis_state().set_json("k", {}, 10), 5) is False
        server.silent = False
        assert await main.get_redis_state().set_json("k", {}, 10) is True


@pytest.mark.anyio
async def test_a_wrong_redis_url_stops_the_start(monkeypatch):
    monkeypatch.setattr(get_settings(), "redis_url", "not-a-url")
    with pytest.raises(ValueError):
        async with main.lifespan(main.app):
            pass
