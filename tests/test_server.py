"""Test del server HTTP: POST di configurazione, origine e body."""

from __future__ import annotations

import http.client
import json
import threading
import unittest

from ex540.config import ConfigStore
from ex540.server import MAX_BODY_BYTES, DashboardServer


class FakeReader:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def publish(self, event: dict) -> None:
        self.events.append(event)

    def snapshot(self) -> dict:
        return {"state": "off", "reading": None}


class FakeRouter:
    def apply_config(self) -> str | None:
        return None

    def status(self) -> dict:
        return {"mode": "off"}


class FakeCamera:
    def snapshot(self) -> dict:
        return {"state": "off"}


class FakeHub:
    def __init__(self) -> None:
        self.applied = 0

    def apply_config(self) -> None:
        self.applied += 1

    def snapshot(self) -> dict:
        return {"mode": "none"}


class ServerPostTest(unittest.TestCase):
    def setUp(self) -> None:
        self.store = ConfigStore(None)
        self.reader = FakeReader()
        self.router = FakeRouter()
        self.camera = FakeCamera()
        self.hub = FakeHub()
        self.server = DashboardServer(
            ("127.0.0.1", 0),
            self.reader,
            self.store,
            self.router,
            self.camera,
            self.hub,
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self.thread.start()
        self.addCleanup(self._stop)

    def _stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2.0)

    def post(self, body: str, headers: dict[str, str] | None = None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            connection.request("POST", "/api/config", body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def test_valid_post_updates_config_and_notifies_clients(self) -> None:
        payload = json.dumps({"limits": {"min": 1, "max": 2}, "output": {"mode": "off"}})

        status, body = self.post(payload, {"Content-Type": "application/json"})

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["config"]["limits"]["max"], 2.0)
        self.assertEqual(self.store.get().limits.max, 2.0)
        self.assertEqual(self.hub.applied, 1)
        self.assertTrue(any(event.get("type") == "config" for event in self.reader.events))

    def test_cross_origin_post_is_refused(self) -> None:
        payload = json.dumps({"limits": {"min": 1, "max": 2}, "output": {"mode": "off"}})

        status, _ = self.post(
            payload,
            {"Content-Type": "application/json", "Origin": "http://evil.example"},
        )

        self.assertEqual(status, 403)
        self.assertEqual(self.store.get().limits.max, 20.0)
        self.assertEqual(self.hub.applied, 0)

    def test_oversized_body_is_refused_and_connection_closed(self) -> None:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            connection.putrequest("POST", "/api/config")
            connection.putheader("Content-Length", str(MAX_BODY_BYTES + 1))
            connection.endheaders()
            response = connection.getresponse()
            response.read()
            self.assertEqual(response.status, 413)
        finally:
            connection.close()
        self.assertEqual(self.hub.applied, 0)


if __name__ == "__main__":
    unittest.main()
