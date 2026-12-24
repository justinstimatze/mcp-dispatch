"""Optional cheap-model triage for dispatch-wait.

When a wake is about to fire, ask a small model whether any of the due messages
needs the session's attention now. If none does, the waiter keeps waiting and
the messages ride along on the next real wake. Every failure (no key, timeout,
HTTP error, unparseable reply, a message the model skipped) means "wake": the
triage can only ever remove a wake it is confident about.

Works against any OpenAI-compatible /chat/completions endpoint, or, when the
model id starts with "claude-", the Anthropic Messages API (structured output
through a forced tool call; the OpenAI-specific keys are then unused). Standard
library only. Configuration (top level of the config file):

    triage = false                  # default for every agent
    triage_model = "vendor/model"
    triage_base_url = "https://openrouter.ai/api/v1"
    triage_api_key_env = "OPENROUTER_API_KEY"
    triage_api_key_file = "~/.config/openrouter/.env"   # optional dotenv file
    triage_timeout = 10
    triage_max_tokens = 300
    anthropic_key_file = "~/.config/anthropic/.env"     # claude-* models: dotenv
                                    # file with ANTHROPIC_API_KEY (env wins)
    [triage_extra]                  # merged into the request body as-is
    [triage_by_agent]               # per-agent override, like read_within_by_agent
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

import dispatch_common as common

# Keep this byte-identical across calls so provider prefix caching applies;
# everything that varies goes in the user message.
SYSTEM_PROMPT = (
    "You triage messages for a parked coding-agent session that is woken only "
    "when something needs it. Like a busy coworker's inbox, almost everything "
    "can wait for the next natural turn. For each message decide act_now: true "
    "only if the sender is blocked until the recipient answers a question or "
    "approves something addressed to it. act_now is false for status reports, "
    "failures and errors reported for information, completed-work notices, "
    "plans, ideas, FYIs, acknowledgements and thanks. When unsure, answer "
    "false: held mail is never lost, only read later. Return one verdict per "
    "message id."
)

SCHEMA = {
    "type": "object",
    "properties": {
        "verdicts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "act_now": {"type": "boolean"},
                },
                "required": ["id", "act_now"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["verdicts"],
    "additionalProperties": False,
}

TEXT_CHARS = 600


class _EmptyContent(Exception):
    """The model answered with null or empty message content."""


MAX_MESSAGES = 10


def enabled_for(cfg: dict, agent_id: str) -> bool:
    """Per-agent switch: the longest matching key of [triage_by_agent] (a key
    matches the id or "<key>-<pid>") wins, else the top-level `triage`."""
    if not cfg.get("triage_model"):
        return False
    table = cfg.get("triage_by_agent")
    if isinstance(table, dict):
        keys = [k for k in table if agent_id == k or agent_id.startswith(f"{k}-")]
        if keys:
            return bool(table[max(keys, key=len)])
    return bool(common.flat(cfg, "triage"))


def bypasses(m: dict) -> bool:
    """Mail the sender marked as needing the recipient (urgent, must_read, or an
    ask, decision or conflict) always wakes, with no model in the loop."""
    return (
        m.get("priority") == "urgent"
        or bool(m.get("must_read"))
        or m.get("kind") in ("ask", "decision", "conflict")
    )


ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
TOOL_NAME = "record_verdicts"


def _is_anthropic(cfg: dict) -> bool:
    return str(cfg.get("triage_model") or "").startswith("claude-")


def _api_key(cfg: dict) -> str | None:
    if _is_anthropic(cfg):
        name, path = "ANTHROPIC_API_KEY", cfg.get("anthropic_key_file")
    else:
        name = str(cfg.get("triage_api_key_env") or "OPENAI_API_KEY")
        path = cfg.get("triage_api_key_file")
    val = os.environ.get(name)
    if val:
        return val
    if path:
        try:
            for line in Path(os.path.expanduser(str(path))).read_text().splitlines():
                k, _, v = line.strip().removeprefix("export ").partition("=")
                if k.strip() == name and v:
                    return v.strip().strip("\"'")
        except OSError:
            pass
    return None


def _payload(msgs: list[dict]) -> str:
    rows = []
    for m in msgs:
        rows.append(
            {
                "id": str(m.get("id", "")),
                "from": m.get("from"),
                "kind": m.get("kind"),
                "about": m.get("about"),
                "priority": m.get("priority"),
                "text": (m.get("content", "") or "")[:TEXT_CHARS],
            }
        )
    return json.dumps(rows, ensure_ascii=False)


def _log(agent_id: str, record: dict) -> None:
    """Append one decision to triage.jsonl in the state dir. Ids and verdicts
    only, never message text. Best-effort."""
    path = common.state_dir() / "triage.jsonl"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        rec = {"ts": ts, "agent": agent_id, **record}
        with open(path, "a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass


def _ask_anthropic(cfg: dict, key: str, msgs: list[dict], timeout: float, rec: dict) -> dict:
    """Anthropic Messages API; the verdicts come back as a forced tool call."""
    body = {
        "model": cfg["triage_model"],
        "max_tokens": int(cfg.get("triage_max_tokens") or 300),
        # No temperature: current Claude models reject it as deprecated.
        "system": [{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": _payload(msgs)}],
        "tools": [
            {
                "name": TOOL_NAME,
                "description": "Record one act_now verdict per message id.",
                "input_schema": SCHEMA,
            }
        ],
        "tool_choice": {"type": "tool", "name": TOOL_NAME},
    }
    req = urllib.request.Request(
        ANTHROPIC_URL,
        data=json.dumps(body).encode(),
        headers={
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read())
    usage = data.get("usage") or {}
    rec["tokens"] = {
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
    }
    for block in data.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "tool_use":
            inp = block["input"]
            if isinstance(inp, dict):
                return inp
    raise ValueError("no tool_use block in reply")


def _ask_openai(cfg: dict, key: str, msgs: list[dict], timeout: float, rec: dict) -> dict:
    body = {
        "model": cfg["triage_model"],
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": _payload(msgs)},
        ],
        "max_tokens": int(cfg.get("triage_max_tokens") or 300),
        "temperature": 0,
        # API-enforced structured output; no free-text parsing needed.
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "triage", "strict": True, "schema": SCHEMA},
        },
    }
    extra = cfg.get("triage_extra")
    if isinstance(extra, dict):
        body.update(extra)
    base = str(cfg.get("triage_base_url") or "https://api.openai.com/v1").rstrip("/")
    req = urllib.request.Request(
        f"{base}/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )
    content = None
    for attempt in range(2):
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
        usage = data.get("usage") or {}
        rec["tokens"] = {k: usage.get(k) for k in ("prompt_tokens", "completion_tokens")}
        if usage.get("cost") is not None:
            rec["cost"] = usage["cost"]
        content = data["choices"][0]["message"]["content"]
        if isinstance(content, str) and content.strip():
            break
        # Null or empty content: retry once before failing open.
        rec["empty_content_attempts"] = attempt + 1
        content = None
    if content is None:
        raise _EmptyContent("model returned null or empty content after one retry")
    # The schema is the real contract; response_format enforces it API-side.
    parsed = json.loads(content)
    if not isinstance(parsed, dict):
        raise ValueError("reply is not a JSON object")
    return parsed


def needs_action(cfg: dict, agent_id: str, msgs: list[dict]) -> bool:
    """True if the session should wake for msgs. Fails open."""
    msgs = msgs[:MAX_MESSAGES]
    ids = [str(m.get("id", "")) for m in msgs]
    t0 = time.monotonic()
    rec: dict = {"ids": ids, "model": cfg.get("triage_model")}
    verdicts: dict[str, bool] = {}
    try:
        key = _api_key(cfg)
        if not key:
            raise RuntimeError("no api key")
        timeout = float(cfg.get("triage_timeout") or 10)
        if _is_anthropic(cfg):
            parsed = _ask_anthropic(cfg, key, msgs, timeout, rec)
        else:
            parsed = _ask_openai(cfg, key, msgs, timeout, rec)
        for v in parsed["verdicts"]:
            verdicts[str(v["id"])] = bool(v["act_now"])
    except (
        urllib.error.URLError,
        OSError,
        _EmptyContent,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        RuntimeError,
    ) as e:
        rec["error"] = f"{type(e).__name__}: {e}"[:200]
        if isinstance(e, _EmptyContent):
            rec["error"] = f"empty content: {e}"[:200]
    # A message the model did not rule on counts as needing action.
    rec["verdicts"] = {i: verdicts.get(i, True) for i in ids}
    wake = any(rec["verdicts"].values())
    rec["wake"] = wake
    rec["latency_ms"] = int((time.monotonic() - t0) * 1000)
    _log(agent_id, rec)
    return wake


def _triaged_path(agent_id: str) -> Path:
    return common.state_dir() / f"waittriaged-{common.md5_key(agent_id)}.json"


def load_triaged(agent_id: str) -> set[str]:
    try:
        raw = json.loads(_triaged_path(agent_id).read_text())
    except (OSError, json.JSONDecodeError):
        return set()
    ids = raw.get("triaged") if isinstance(raw, dict) else None
    return {str(i) for i in ids} if isinstance(ids, list) else set()


def save_triaged(agent_id: str, ids: set[str]) -> None:
    path = _triaged_path(agent_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"triaged": sorted(ids)}))
        os.replace(tmp, path)
    except OSError:
        pass
