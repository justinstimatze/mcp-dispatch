"""Expiry for inboxes whose session is gone.

An inbox's own server is the only thing that ever expired its mail, so a dead
session's inbox kept everything forever and every relay-wide reader re-read it.
"""

from __future__ import annotations

import fcntl
import json
import os
import time


def _plant(dd, agent, mid, **fields):
    """An hour-old message with a one-minute TTL, unless fields say otherwise."""
    inbox = dd / agent
    inbox.mkdir(parents=True, exist_ok=True)
    sent = time.time() - 3600
    msg = {
        "id": mid,
        "from": "bob",
        "to": agent,
        "content": "x" * 500,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(sent)),
        "state": "pending",
        "ttl": 60,
        **fields,
    }
    path = inbox / f"{int(sent * 1000)}-bob-{mid}.json"
    path.write_text(json.dumps(msg))
    return path


def test_a_dead_inbox_is_cleaned_by_its_owners_rules(server):
    dd = server.DISPATCH_DIR
    read = _plant(dd, "gone-111", "m-read", state="read")
    unread = _plant(dd, "gone-111", "m-unread")
    fresh = _plant(dd, "gone-111", "m-fresh", ttl=None)
    assert server._sweep_relay() == 2
    assert not read.exists()
    tomb = json.loads(unread.read_text())
    assert tomb["state"] == "expired"
    assert len(tomb["content"]) == server.TOMBSTONE_PREVIEW
    assert fresh.exists()  # unexpired pending mail waits for an heir


def test_an_old_tombstone_and_then_the_empty_dir_go(server):
    dd = server.DISPATCH_DIR
    _plant(dd, "gone-222", "m-tomb", state="expired", expired_at="2020-01-01T00:00:00Z")
    server._sweep_relay()
    assert not (dd / "gone-222").exists()


def test_a_live_sessions_inbox_is_left_to_its_owner(server):
    dd = server.DISPATCH_DIR
    read = _plant(dd, "here-333", "m-read", state="read")
    pf = dd / ".presence" / "here-333.json"
    pf.parent.mkdir(exist_ok=True)
    pf.write_text(json.dumps({"agent_id": "here-333"}))
    with open(pf, "a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        server._sweep_relay()
        assert read.exists()


def test_the_sweep_runs_once_an_hour_across_sessions(server):
    dd = server.DISPATCH_DIR
    first = _plant(dd, "gone-444", "m-1", state="read")
    assert server._maybe_sweep_relay() == 1
    assert not first.exists()
    second = _plant(dd, "gone-444", "m-2", state="read")
    assert server._maybe_sweep_relay() == 0  # stamped a moment ago
    assert second.exists()
    stamp = dd / ".relay-sweep"
    old = time.time() - server.RELAY_SWEEP_SECONDS - 5
    os.utime(stamp, (old, old))
    assert server._maybe_sweep_relay() == 1


def test_a_sweep_in_progress_elsewhere_is_not_doubled(server):
    dd = server.DISPATCH_DIR
    read = _plant(dd, "gone-555", "m-read", state="read")
    with open(dd / ".relay-sweep", "a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert server._maybe_sweep_relay() == 0
    assert read.exists()


def test_must_read_mail_expires_once_it_has_been_read(server):
    dd = server.DISPATCH_DIR
    unread = _plant(dd, "gone-666", "m-mr-unread", must_read=True)
    read = _plant(dd, "gone-666", "m-mr-read", state="read", must_read=True)
    server._sweep_relay()
    assert json.loads(unread.read_text())["state"] == "pending"
    assert not read.exists()
