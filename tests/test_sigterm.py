"""SIGTERM ends the server even while its stdin is still open.

A parent can die while a child it spawned keeps the stdio pipe open, and the
server then ran on, reparented to init, until something sent SIGKILL.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def test_sigterm_exits_with_stdin_open_and_stdout_closed(tmp_path):
    env = dict(
        os.environ,
        MCP_DISPATCH_DIR=str(tmp_path / "relay"),
        MCP_DISPATCH_AGENT_ID="sigterm-1",
        MCP_DISPATCH_CONFIG=str(tmp_path / "none.toml"),
        MCP_DISPATCH_NO_AUTO_ARM="1",
    )
    proc = subprocess.Popen(
        [sys.executable, str(REPO / "server.py")],
        cwd=REPO,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
    )
    try:
        presence = tmp_path / "relay" / ".presence" / "sigterm-1.json"
        deadline = time.time() + 10
        while not presence.exists() and time.time() < deadline:
            time.sleep(0.05)
        assert presence.exists(), "server never claimed its identity"
        time.sleep(2)  # past startup, into the MCP stdio loop
        proc.stdout.close()  # the client stopped reading; stdin stays open
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        proc.stdin.close()
