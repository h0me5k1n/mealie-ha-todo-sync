"""Retries against a real local HTTP server, so urllib3's retry logic runs for real.

The other HA client tests mock Session.get/post, which bypasses the transport
adapters where retries happen.
"""

from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

import ha_client
from ha_client import HAClient


class _ScriptedHA:
    """Answers each request with the next status in a script, then 200."""

    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.paths = []
        lock = threading.Lock()
        scripted = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self):
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                with lock:
                    scripted.paths.append(self.path)
                    status = scripted.statuses.pop(0) if scripted.statuses else 200
                body = json.dumps({"items": [{"summary": "a"}]} if status == 200 else {}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = _answer
            do_POST = _answer

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    monkeypatch.setattr(ha_client, "RETRY_BACKOFF_FACTOR", 0)


@pytest.fixture
def scripted_ha():
    servers = []

    def make(statuses):
        server = _ScriptedHA(statuses)
        servers.append(server)
        return server

    yield make
    for server in servers:
        server.close()


def _closed_port_url():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return f"http://127.0.0.1:{port}"


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_read_retries_server_errors_then_succeeds(scripted_ha, status):
    ha = scripted_ha([status, status])
    items = HAClient(ha.url, "token").get_destination_items("todo.shopping_list")
    assert items == [{"summary": "a"}]
    assert len(ha.paths) == 3


def test_read_gives_up_after_retry_attempts_with_http_error(scripted_ha):
    ha = scripted_ha([503] * 10)
    with pytest.raises(requests.HTTPError) as exc_info:
        HAClient(ha.url, "token").get_shopping_list_items("todo.mealie", "Mealie")
    assert exc_info.value.response.status_code == 503
    assert len(ha.paths) == 1 + ha_client.RETRY_ATTEMPTS


def test_ping_retries_server_errors(scripted_ha):
    ha = scripted_ha([502])
    HAClient(ha.url, "token").ping()
    assert len(ha.paths) == 2


def test_client_errors_are_not_retried(scripted_ha):
    ha = scripted_ha([400])
    with pytest.raises(requests.HTTPError):
        HAClient(ha.url, "token").get_shopping_list_items("todo.mealie", "Mealie")
    assert len(ha.paths) == 1


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.add_item("todo.shopping_list", "Milk"),
        lambda c: c.remove_item("todo.shopping_list", "Milk"),
        lambda c: c.mark_item_complete("todo.mealie", "Milk"),
    ],
    ids=["add_item", "remove_item", "mark_item_complete"],
)
def test_writes_are_not_retried_after_server_error(scripted_ha, call):
    ha = scripted_ha([500])
    with pytest.raises(requests.HTTPError):
        call(HAClient(ha.url, "token"))
    assert len(ha.paths) == 1


def test_refresh_entity_is_retried_as_a_read(scripted_ha):
    ha = scripted_ha([500])
    HAClient(ha.url, "token").refresh_entity("todo.mealie")
    assert len(ha.paths) == 2


def test_connection_refused_is_retried_then_raises():
    client = HAClient(_closed_port_url(), "token")
    adapter = client._session.get_adapter(f"{client._base}/api/")
    assert adapter.max_retries.connect == ha_client.RETRY_ATTEMPTS
    with pytest.raises(requests.ConnectionError):
        client.ping()


def test_write_paths_retry_connection_failures_only():
    client = HAClient("http://ha.local:8123/", "token")
    for path in ha_client._WRITE_PATHS:
        retry = client._session.get_adapter(f"http://ha.local:8123{path}").max_retries
        assert retry.connect == ha_client.RETRY_ATTEMPTS
        assert retry.status == 0
        assert retry.read == 0
    get_items = client._session.get_adapter(
        "http://ha.local:8123/api/services/todo/get_items?return_response"
    ).max_retries
    assert get_items.status == ha_client.RETRY_ATTEMPTS
    assert 500 in get_items.status_forcelist
