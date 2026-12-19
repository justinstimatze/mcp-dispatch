"""Anthropic Messages backend of triage.py, with the HTTP call stubbed."""

import io
import json
import urllib.error

import pytest

import triage

MSGS = [
    {"id": "a1", "from": "x", "content": "FYI done"},
    {"id": "b2", "from": "y", "content": "ok to merge?"},
]


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_DISPATCH_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    seen = {}

    def install(reply=None, exc=None):
        def fake(req, timeout=None):
            seen["req"], seen["timeout"] = req, timeout
            if exc:
                raise exc
            return _Resp(json.dumps(reply).encode())

        monkeypatch.setattr(triage.urllib.request, "urlopen", fake)

    return seen, install, tmp_path


def _log(tmp_path):
    return [json.loads(ln) for ln in (tmp_path / "triage.jsonl").read_text().splitlines()]


CFG = {"triage_model": "claude-haiku-5-5", "triage_timeout": 7, "triage_max_tokens": 123}


def test_request_shape_and_tool_use_parsing(env):
    seen, install, tmp = env
    install(
        {
            "content": [
                {
                    "type": "tool_use",
                    "name": triage.TOOL_NAME,
                    "input": {
                        "verdicts": [{"id": "a1", "act_now": False}, {"id": "b2", "act_now": False}]
                    },
                }
            ],
            "usage": {"input_tokens": 90, "output_tokens": 20},
        }
    )
    assert triage.needs_action(CFG, "ag", MSGS) is False
    req = seen["req"]
    assert req.full_url == "https://api.anthropic.com/v1/messages"
    h = {k.lower(): v for k, v in req.header_items()}
    assert h["x-api-key"] == "sk-test" and h["anthropic-version"] == "2023-06-01"
    body = json.loads(req.data)
    assert body["model"] == "claude-haiku-5-5"
    assert "temperature" not in body and body["max_tokens"] == 123 and seen["timeout"] == 7
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert body["tools"][0]["input_schema"] == triage.SCHEMA
    assert body["tool_choice"] == {"type": "tool", "name": body["tools"][0]["name"]}
    assert "response_format" not in body
    rec = _log(tmp)[0]
    assert rec["model"] == "claude-haiku-5-5" and rec["wake"] is False
    assert rec["tokens"] == {"input_tokens": 90, "output_tokens": 20}


def test_act_now_wakes(env):
    _, install, _ = env
    install(
        {
            "content": [
                {
                    "type": "tool_use",
                    "input": {
                        "verdicts": [{"id": "a1", "act_now": False}, {"id": "b2", "act_now": True}]
                    },
                }
            ],
            "usage": {},
        }
    )
    assert triage.needs_action(CFG, "ag", MSGS) is True


@pytest.mark.parametrize(
    "kw",
    [
        {"exc": urllib.error.URLError("down")},
        {"exc": TimeoutError("slow")},
        {"reply": {"content": [{"type": "text", "text": "hi"}], "usage": {}}},
        {"reply": {"content": [{"type": "tool_use", "input": {"nope": 1}}], "usage": {}}},
        {
            "reply": {
                "content": [
                    {"type": "tool_use", "input": {"verdicts": [{"id": "a1", "act_now": False}]}}
                ]
            }
        },
    ],
)
def test_fails_open(env, kw):
    _, install, tmp = env
    install(**kw)
    assert triage.needs_action(CFG, "ag", MSGS) is True  # error, or b2 unruled


def test_missing_key_fails_open_and_file_fallback(env, monkeypatch, tmp_path):
    _, install, tmp = env
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    install(
        {
            "content": [
                {
                    "type": "tool_use",
                    "input": {
                        "verdicts": [{"id": "a1", "act_now": False}, {"id": "b2", "act_now": False}]
                    },
                }
            ],
            "usage": {},
        }
    )
    assert triage.needs_action(CFG, "ag", MSGS) is True
    assert "no api key" in _log(tmp)[0]["error"]
    kf = tmp_path / "k.env"
    kf.write_text("OTHER=1\nexport ANTHROPIC_API_KEY='sk-file'\n")
    assert triage._api_key({**CFG, "anthropic_key_file": str(kf)}) == "sk-file"
    assert triage.needs_action({**CFG, "anthropic_key_file": str(kf)}, "ag", MSGS) is False


def test_non_claude_model_keeps_openrouter_key_lookup(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a")
    monkeypatch.setenv("OR_KEY", "o")
    cfg = {"triage_model": "vendor/m", "triage_api_key_env": "OR_KEY"}
    assert triage._api_key(cfg) == "o" and not triage._is_anthropic(cfg)
