"""Put the repo root on sys.path and keep every test off the network."""

import socket
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def offline(tmp_path, monkeypatch):
    """Point state, log, and journal at a temp dir and refuse network I/O.

    ``requests`` is the module ``rigby_exec`` imported, so patching its
    methods blocks ``rpc``, ``_jup_get``, and ``_jup_post``. Replacing
    ``socket.socket`` fails the test if a call slips past that mock.
    """
    import rigby_exec as rx

    monkeypatch.setattr(rx, "STATE_FILE", str(tmp_path / "rigby_state.json"))
    monkeypatch.setattr(rx, "LOG_FILE", str(tmp_path / "rigby.log"))
    monkeypatch.setattr(rx, "JOURNAL", str(tmp_path / "trades.jsonl"))
    monkeypatch.setattr(rx, "RPC_URL", "http://rpc.invalid/offline")
    monkeypatch.setattr(rx, "JUP_KEY", "offline-test-key")
    monkeypatch.setattr(rx, "KEYFILE", str(tmp_path / "key.json"))
    monkeypatch.setattr(rx, "_KP", None)

    def refuse(*args, **kwargs):
        raise AssertionError("offline test attempted a network call")

    monkeypatch.setattr(rx.requests, "get", refuse)
    monkeypatch.setattr(rx.requests, "post", refuse)
    monkeypatch.setattr(rx.requests, "request", refuse)
    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    return rx
