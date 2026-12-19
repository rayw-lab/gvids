"""Every test runs offline in its own data folder.

- GVIDS_HOME and GVIDS_OUT point at a fresh tmp folder, so no test ever touches a real profile or ledger.
- socket connect is patched: only AF_UNIX passes, anything else raises. An offline test that tries the
  network fails loudly instead of silently talking to Google. Tests marked `live` are exempt.
"""
from __future__ import annotations

import socket
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "gvids-home"
    monkeypatch.setenv("GVIDS_HOME", str(home))
    # no test may start a real gflow (or a wrapper around it): a command that does nothing, unless a test
    # sets its own stand-in
    monkeypatch.setenv("GVIDS_GFLOW_CMD", "false")
    monkeypatch.setenv("GVIDS_GFLOWX", "/nonexistent/gflowx.py")
    # nor spend one of Openverse's 10 searches a day: an address nothing answers on
    monkeypatch.setenv("GVIDS_OPENVERSE_URL", "http://127.0.0.1:9/v1/audio/")
    monkeypatch.setenv("GVIDS_OUT", str(home / "out"))
    for k in ("GVIDS_CHROME", "GVIDS_FONT"):
        monkeypatch.delenv(k, raising=False)
    yield home


@pytest.fixture(autouse=True)
def _no_network(request, monkeypatch):
    if request.node.get_closest_marker("live"):
        yield
        return
    real = socket.socket.connect

    def guarded(self, address):
        if self.family == getattr(socket, "AF_UNIX", object()):
            return real(self, address)
        raise RuntimeError(f"offline test tried to connect to {address!r}")

    monkeypatch.setattr(socket.socket, "connect", guarded)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded)
    yield
