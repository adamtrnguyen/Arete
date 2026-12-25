"""One adapter serves concurrent requests over one HTTP client.

The HTTP server shares one adapter across its requests, so a request that times out must
not break the connections of the requests still in flight beside it. These tests drive the
real ``httpx.AsyncClient`` over an in-memory ``httpx.AsyncBaseTransport`` so they stay
completely offline (zero TCP sockets) while exercising real concurrent request
cancellation and lifecycle teardown.
"""

import asyncio
import contextlib
import json

import httpx
import pytest
import pytest_asyncio

from arete.domain.models import OutcomeUnknown
from arete.infrastructure.adapters import anki_connect_client
from arete.infrastructure.adapters.anki_connect import AnkiConnectAdapter

READERS = 4


class _CoordinatedTransport(httpx.AsyncBaseTransport):
    """Holds every ``deckNames`` reply until released; blocks ``addNote`` until cancelled."""

    def __init__(self) -> None:
        """Nothing has arrived yet."""
        self.arrived: list[str] = []
        self.readers_in = asyncio.Event()
        self.add_in = asyncio.Event()
        self.add_dropped = asyncio.Event()  # the client cancelled the addNote request
        self.release = asyncio.Event()
        self.closed = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        action = json.loads(request.content)["action"]
        self.arrived.append(action)
        if action == "addNote":
            self.add_in.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                self.add_dropped.set()
                raise
        if self.arrived.count("deckNames") == READERS:
            self.readers_in.set()
        await self.release.wait()
        return httpx.Response(200, json={"result": ["Default"], "error": None})

    async def aclose(self) -> None:
        self.closed = True


@pytest_asyncio.fixture
async def served(monkeypatch):
    clients: list[httpx.AsyncClient] = []
    transport = _CoordinatedTransport()

    class RecordingClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            kwargs["transport"] = transport
            super().__init__(**kwargs)
            clients.append(self)

    monkeypatch.setattr(anki_connect_client.httpx, "AsyncClient", RecordingClient)
    monkeypatch.setattr(anki_connect_client, "_RETRY_DELAY", 0.0)
    adapter = AnkiConnectAdapter(url="http://mock-anki:8765")
    yield adapter, transport, clients
    await adapter.close()


def _time_out_the_add(adapter: AnkiConnectAdapter, server: _CoordinatedTransport) -> None:
    """``addNote`` times out as ``asyncio.wait_for`` does: its request is cancelled."""
    send = adapter.client._http_request

    async def http(payload: dict):
        if payload["action"] != "addNote":
            return await send(payload)
        request = asyncio.ensure_future(send(payload))
        await server.add_in.wait()
        request.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await request
        raise TimeoutError

    adapter.client._http_request = http  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_a_timeout_does_not_break_the_requests_in_flight_beside_it(served):
    adapter, server, clients = served
    _time_out_the_add(adapter, server)

    readers = [asyncio.ensure_future(adapter._invoke("deckNames")) for _ in range(READERS)]
    await asyncio.wait_for(server.readers_in.wait(), 5)
    with pytest.raises(OutcomeUnknown):
        await adapter._invoke("addNote", note={"deckName": "D"})
    server.release.set()
    results = await asyncio.wait_for(asyncio.gather(*readers, return_exceptions=True), 5)

    assert results == [["Default"]] * READERS
    # The timed-out request's own request was cancelled, and no client was replaced.
    await asyncio.wait_for(server.add_dropped.wait(), 5)
    assert len(clients) == 1 and adapter.client._client is clients[0]
    assert not clients[0].is_closed


@pytest.mark.asyncio
async def test_close_releases_the_client_after_a_timeout(served):
    adapter, server, clients = served
    _time_out_the_add(adapter, server)

    reader = asyncio.ensure_future(adapter._invoke("deckNames"))
    with pytest.raises(OutcomeUnknown):
        await adapter._invoke("addNote", note={"deckName": "D"})
    server.release.set()
    assert await asyncio.wait_for(reader, 5) == ["Default"]
    await adapter.close()

    assert adapter.client._client is None
    assert len(clients) == 1
    assert all(client.is_closed for client in clients)
    assert server.closed is True
