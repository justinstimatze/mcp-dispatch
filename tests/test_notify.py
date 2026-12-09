"""Notifier tests — the opt-in human-facing alert for parked/idle sessions.

We test the pure decision (_should_notify) and that _notify shells out to the
configured command with a sensible summary/body. We never fire a real
notification: _notify is called directly with subprocess.run monkeypatched, and
the background poll thread only wakes after several seconds (long after these
fast tests finish), with nothing landing in the agent's own inbox meanwhile.
"""

from __future__ import annotations


def _cfg(tmp_path, body):
    cfg = tmp_path / "notify.toml"
    cfg.write_text(body)
    return cfg


def test_important_only_notifies_urgent_or_must_read(server_factory, tmp_path):
    srv = server_factory(
        "alpha",
        config_path=_cfg(tmp_path, 'notify_command = "notify-send"\nnotify_on = "important"\n'),
    )
    assert srv._should_notify({"priority": "urgent"})
    assert srv._should_notify({"must_read": True})
    assert not srv._should_notify({"priority": "normal"})
    assert not srv._should_notify({})


def test_direct_notifies_dms_to_this_agent_only(server_factory, tmp_path):
    # Confirms _should_notify threads AGENT_ID into the shared predicate.
    srv = server_factory(
        "alpha",
        config_path=_cfg(tmp_path, 'notify_command = "notify-send"\nnotify_on = "direct"\n'),
    )
    assert srv._should_notify({"to": "alpha", "priority": "normal"})  # DM to me
    assert not srv._should_notify({"to": "all", "priority": "normal"})  # broadcast
    assert not srv._should_notify({"to": "#eng", "priority": "normal"})  # channel
    assert not srv._should_notify({"to": "beta", "priority": "urgent"})  # someone else's DM
    assert srv._should_notify({"to": "#eng", "must_read": True})  # must_read pierces


def test_all_notifies_everything(server_factory, tmp_path):
    srv = server_factory(
        "alpha", config_path=_cfg(tmp_path, 'notify_command = "notify-send"\nnotify_on = "all"\n')
    )
    assert srv._should_notify({"priority": "normal"})
    assert srv._should_notify({"priority": "urgent"})


def test_none_notifies_nothing(server_factory, tmp_path):
    srv = server_factory(
        "alpha", config_path=_cfg(tmp_path, 'notify_command = "notify-send"\nnotify_on = "none"\n')
    )
    assert not srv._should_notify({"priority": "urgent"})
    assert not srv._should_notify({"must_read": True})


def test_notify_shells_out_with_summary_and_body(server_factory, tmp_path, monkeypatch):
    srv = server_factory(
        "alpha", config_path=_cfg(tmp_path, 'notify_command = "notify-send -a dispatch"\n')
    )
    captured = []
    monkeypatch.setattr(srv.subprocess, "run", lambda argv, **kw: captured.append(argv))
    srv._notify({"from": "bob", "content": "interface change", "priority": "urgent"})
    assert captured, "subprocess.run was not called"
    argv = captured[0]
    assert argv[:3] == ["notify-send", "-a", "dispatch"]  # config args preserved
    joined = " ".join(argv)
    assert "bob" in joined and "interface change" in joined


def test_notifier_disabled_by_default(server):
    # Default config has no notify_command → notifier is a no-op.
    assert server.NOTIFY_COMMAND == ""
    server._start_notifier(server.AGENT_ID)  # must not raise or spawn anything


def test_one_channel_post_is_announced_by_one_session(server_factory, tmp_path, monkeypatch):
    """Every subscriber's inbox gets a copy with the same id; only the first
    notifier to see it may bubble."""
    monkeypatch.setenv("MCP_DISPATCH_STATE_DIR", str(tmp_path / "state"))
    srv = server_factory("alpha", config_path=_cfg(tmp_path, 'notify_command = "notify-send"\n'))
    msg = {"id": "msg-1", "from": "bob", "to": "#eng"}
    assert srv._claim_notice(msg) is True
    assert srv._claim_notice(dict(msg)) is False, "a second copy of the same post stays quiet"
    assert srv._claim_notice({"id": "msg-2"}) is True
    assert srv._claim_notice({}) is True, "no id means no dedup, never a lost bubble"
    assert srv._claim_notice({"id": "../escape"}) is True


def test_an_armed_session_bubbles_only_urgent_mail(server_factory, tmp_path):
    srv = server_factory("alpha", config_path=_cfg(tmp_path, 'notify_command = "notify-send"\n'))
    fresh = [{"id": "a", "priority": "normal"}, {"id": "b", "priority": "urgent"}]
    assert [m["id"] for m in srv._bubble_worthy(fresh, True)] == ["b"]
    assert [m["id"] for m in srv._bubble_worthy(fresh, False)] == ["a", "b"]
    assert [m["id"] for m in srv._bubble_worthy(fresh, None)] == ["a", "b"]


def test_a_poll_with_several_messages_makes_one_bubble(server_factory, tmp_path, monkeypatch):
    srv = server_factory("alpha", config_path=_cfg(tmp_path, 'notify_command = "notify-send"\n'))
    captured = []
    monkeypatch.setattr(srv.subprocess, "run", lambda argv, **kw: captured.append(argv))
    srv._notify_batch(
        [
            {"from": "bob", "content": "first thing", "priority": "normal"},
            {"from": "carol", "content": "second", "priority": "urgent"},
            {"from": "bob", "content": "third", "priority": "normal"},
        ]
    )
    assert len(captured) == 1
    joined = " ".join(captured[0])
    assert "3 messages" in joined and "urgent" in joined
    assert "bob" in joined and "carol" in joined and "first thing" in joined
    srv._notify_batch([])
    assert len(captured) == 1, "an empty poll is silent"
