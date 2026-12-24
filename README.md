# mcp-dispatch

Local-first inter-agent messaging for AI coding agents via [MCP](https://modelcontextprotocol.io/), with an optional git transport for cross-host comms.

Multiple Claude Code sessions (or any MCP-compatible agents) running on the same machine send messages to each other through a shared filesystem relay — no server process, no ports, no network, just directories and JSON files with atomic writes. When you need to reach agents on **other machines**, an opt-in [git transport](#cross-host-comms-git-transport) bridges the same tool surface across hosts; until you enable it, everything stays purely local.

## Features

- **Non-destructive messaging** — Messages persist until explicitly acknowledged. No more lost messages from crashes or compaction.
- **`dispatch-send` — posting without an MCP client** — a webhook receiver, cron job, or script in any language can post one message via `bin/dispatch-send`, calling the exact same routing/fan-out code `dispatch()` does rather than hand-rolling the on-disk format. See [Sending from outside MCP](#sending-from-outside-mcp-dispatch-send).
- **Channels** — `subscribe('#name')` and `dispatch(target='#name')` fan a message out to current subscribers. Ephemeral — subscriptions vanish when a session exits.
- **Threading** — Group messages into conversations with `thread_id` and `reply_to`.
- **Tasks** — `task('create', title=…, target='#eng')` posts a claimable work item. Claiming is atomic (an `O_EXCL` create — exactly one agent wins a race), and the announcement is an ordinary message, so it wakes parked sessions and crosses hosts through the paths that already exist.
- **Structured payloads** — Attach machine-readable data alongside human-readable messages.
- **TTL & must_read** — Time-sensitive messages auto-expire. Critical messages survive until acknowledged.
- **Delivery receipts** — `peek()` shows whether messages you've sent were read,
  are still waiting, or expired unread.
- **`$PWD`-derived identity** — `bin/dispatch-launcher` gives each session a `<project>-<pid>` id with no per-window config.
- **Durable nicks** — the id behind the pid (`publicai`, not `publicai-1767991`) is registered and never reaped, so a teammate stays discoverable and addressable while offline. A DM to a nick reaches its live sessions, or waits for the next one. See [durable identity](#durable-identity-nicks-that-outlive-a-session).
- **TUI** — `tui/dispatch-tui` is a full-screen [Bubble Tea](https://github.com/charmbracelet/bubbletea) client with a nick/channel sidebar for watching sessions talk in real time — and sending to them (`i`) or acking your own inbox (`a`) as a console nick. It needs no listener and no configuration: it is the way to look at the bus without opening a port.
- **IRC gateway** — `bin/dispatch-ircd` serves the relay to any IRC client, so every desktop and mobile client (and a bouncer, for scrollback and push) works against it with no UI code here. Locked down by default: off until enabled in the config, a `0600` unix socket, kernel uid check, mandatory token, TLS required on every TCP listener (loopback included), and a hard refusal to serve a public address at all without asking. See [dispatch-ircd](#dispatch-ircd--an-irc-gateway-to-the-relay).
- **Native-protocol bridge** — `bin/dispatch-ucbridge` exposes an explicit allowlist of dispatch nicks on Claude Code's own built-in inter-session protocol (Unix sockets, zero setup, no MCP server required on the other end), so any local Claude Code session can reach them by name. Off by default; everything it delivers is provenance-tagged and never granted a trusted identity — see [docs/native-bridge.md](docs/native-bridge.md) before enabling it.
- **Wake on arrival** — `bin/dispatch-wait` run as a background task exits when a message lands, which wakes a parked model — event-driven, zero idle tokens, no idle wake-ups, replacing `/loop` polling.
- **Lifecycle** — `bin/dispatch-supervise` starts an agent's runtime when mail is waiting for a nick with no live session, so an offline teammate answers instead of accumulating. What runs comes only from an operator-written allowlist — never from the message — and is bounded by a cooldown, an hourly ceiling and a failure breaker. See [lifecycle](#lifecycle-starting-an-agent-that-has-mail).
- **Away digest** — `digest()` (or `bin/dispatch-digest`) reports what changed while a nick had no session: unread mail by sender, task activity since its last session ended, open tasks addressed to it, and who was around. Reading never consumes, so asking twice gives the same answer. See [the digest](#the-digest-what-happened-while-i-was-away).
- **Config-driven** — TOML config for agent rosters, directories, and limits. Or go dynamic with no roster.
- **Zero infrastructure** — Filesystem relay survives process crashes. No daemon to
  manage for local comms (cross-host adds one, and installs it for you).
- **Local-first & per-user** — `0700`/`0600` perms, validated ids, no network by default. See [Security](#security).
- **Optional cross-host** — An opt-in [git transport](#cross-host-comms-git-transport) reaches agents on other machines through a shared git repo, transparently, without changing how agents call `dispatch()`.

## Quick Start

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/justinstimatze/mcp-dispatch.git
cd mcp-dispatch
python3 install.py        # sync deps, register the server, wire the hooks
```

`install.py` does the whole setup in one shot — it syncs dependencies, registers
the MCP server with Claude Code (`claude mcp add`), and wires the SessionStart /
Stop hooks that arm the wake-watcher and keep the cross-host git daemon running.
Add `--service` to run that daemon under systemd instead, which is what you want
if anything other than Claude Code talks through the relay.
It's **idempotent** (re-run any time; it only adds what's missing) and writes a
backup of `~/.claude/settings.json` before touching it. Preview without writing:

```bash
python3 install.py --dry-run
```

Then restart your Claude Code sessions so the MCP server loads, and jump to
[Send messages](#3-send-messages). The manual steps below are what the installer
automates — read them if you want to wire things by hand or understand what it
did.

<details>
<summary>Manual setup (what <code>install.py</code> automates)</summary>

### 1. Install

```bash
uv sync
```

For real-time stderr alerts when messages arrive (optional):

```bash
uv sync --extra watch
```

### 2. Configure Claude Code

Add to your `~/.claude.json`:

```json
{
  "mcpServers": {
    "dispatch": {
      "type": "stdio",
      "command": "uv",
      "args": ["run", "--directory", "/path/to/mcp-dispatch", "python", "server.py"],
      "env": {
        "MCP_DISPATCH_AGENT_ID": "alice"
      }
    }
  }
}
```

Each Claude Code window needs a unique `MCP_DISPATCH_AGENT_ID`. To avoid hand-
assigning one per window, point `command` at the launcher instead, which derives
a `<project>-<pid>` id from the working directory:

```json
{
  "mcpServers": {
    "dispatch": {
      "type": "stdio",
      "command": "/path/to/mcp-dispatch/bin/dispatch-launcher"
    }
  }
}
```

A session started in `~/code/webapp` then becomes agent `webapp-<pid>`. An
explicit `MCP_DISPATCH_AGENT_ID` always wins.

Launch from the folder your projects live in rather than from a project, and the
rule still holds — `~/Documents` gives you `documents-<pid>`, an accurate name
for where the session started and a poor one for addressing it, shared with
every other session launched from there. The launcher records the directory
alongside the id so `who()` can tell them apart, but if a session is going to be
written to by name, set `MCP_DISPATCH_AGENT_ID` and skip the ambiguity.

</details>

### 3. Send messages

From any Claude Code session:

```
Agent alice: dispatch("Hey bob, I pushed the fix", target="bob")
Agent bob:   peek()  →  sees alice's message
Agent bob:   ack(["msg-abc12345"])  →  message removed
```

## Tools

| Tool | Description |
|------|-------------|
| `dispatch(message, target, ...)` | Send to one agent (`id`), a channel (`#name`), or `all` |
| `peek(thread_id?, include_read?)` | Read messages and delivery receipts for sent messages |
| `ack(message_ids)` | Acknowledge and delete processed messages |
| `who()` | List connected agents, whether each is listening, their channel subscriptions, and the `relay` path they all share |
| `subscribe(channel)` / `unsubscribe(channel)` | Join / leave a channel |
| `task(action, ...)` | Claimable work items — `create`, `claim`, `done`, `list` |

### dispatch

```python
dispatch(
    message="Deployed to staging",
    target="all",           # an agent id, a "#channel", or "all"
    priority="normal",      # "normal" or "urgent"
    thread_id="deploy-123", # optional: group into conversation
    reply_to="msg-abc",     # optional: reference specific message
    payload={"commit": "abc123", "env": "staging"},  # optional: structured data
    ttl=3600,               # optional: expire after 1 hour
    must_read=True,         # optional: survive TTL, require explicit ack
    kind="ask",             # optional: fyi | ask | decision | conflict
    about="server.py:1207", # optional: what it concerns, a pointer (≤200 chars)
)
```

`kind` and `about` let a recipient triage a message before reading it. They are
written into the message only when set.

The response includes `queued_to` — the inboxes the message was written to
(empty for a channel with no current subscribers). Here the answer is addressing information: the message is durably waiting, and nothing
more is implied about whether anyone has looked at it. To confirm it was read, check `sent_receipts` in your next `peek()` — a
recipient flips the message from `pending` to `read` when they read it.
`peek()` lists a receipt only when it is new or its state has changed since
that session's last peek, and counts the rest in `receipts_unchanged`. At most
10 changed receipts are listed, newest first, with `receipts_older` counting the
others; pass `all_receipts=true` for the full list.

The `dispatch()` result can also carry notes about the message just sent, each
present only when it applies:

- `truncated_on_delivery`: the message is more than 80 chars over
  `deliver_max_chars`, so recipients get its head and tail.
- `style`: it opens with a greeting, or pastes a fenced block over 20 lines.
- `over_budget`: this session has sent more than `send_budget` messages in
  `send_budget_window` seconds. Nothing is held back.

If a message is identical to one of yours and no recipient has read it yet, it is dropped
and the result says `duplicate_of` with the earlier id. Once any recipient has
read or acked it, or the envelope differs (`must_read`, `ttl`, `kind` and the
rest), the same text goes through again.

A third state, `expired`, means the TTL elapsed with nobody ever reading it.
Expiry used to delete the message, and since receipts are built by reading those
same files the receipt disappeared too — indistinguishable from an acked message,
which also disappears. Now what is left behind is a tombstone: enough to say the
message was never read, without the content, which is genuinely gone. `peek()`
lists those ids under `expired_unread`. `must_read=true` holds a message past its
TTL until it is acked; after that it expires like any other.

#### Sending from outside MCP (`dispatch-send`)

A process that isn't an MCP client — a webhook receiver, a cron job, a script
in any language — can post one message without speaking the MCP protocol and
without hand-rolling the on-disk relay format:

```bash
bin/dispatch-send --from linear-watcher --to publicai "PR #42 merged"
bin/dispatch-send --from linear-watcher --to '#eng' --priority urgent "deploy started"
```

It calls the exact same routing/fan-out code the `dispatch()` tool above
calls, so a message from either path is indistinguishable to a reader — no
second implementation of the wire format to keep in sync. `--from` is your
choice of sender id (validated the same way an agent id is); pick something
stable and identifying, since it's what shows up in `who()` and receipts.
Prints the send result as JSON on success, an error to stderr and a nonzero
exit on failure — see `bin/dispatch-send --help`.

### channels

```python
subscribe("#deploys")              # join (with or without the leading '#')
dispatch("staging is up", "#deploys")   # fan out to current subscribers
unsubscribe("#deploys")            # leave
```

Channels are presence-derived and ephemeral: a subscription lives only as long
as the session, and a channel send reaches whoever is subscribed *right now*.
Fan-out happens at send time, so each subscriber gets a durable copy in its own
inbox — and under `notify_on = "direct"` a post to a subscribed channel wakes a
parked session exactly like a DM does. (Set `MCP_DISPATCH_CHANNELS` to rejoin
standing rooms automatically on every restart.)

### peek

```python
peek()                          # new (unread) messages only
peek(include_read=True)         # all unacknowledged messages
peek(thread_id="deploy-123")    # filter by thread
```

### ack

```python
ack(message_ids=["msg-abc", "msg-def"])  # delete specific messages
```

### tasks

Messages only say things. A task is work to *do*, so it has to outlive
being read. Messages are deleted on ack by design, so tasks get their own store
under `{dispatch_dir}/.tasks/` — but nothing else is new.

```python
task("create", title="fix the deploy flake", detail="it's the clock", target="#eng")
task("list", state="open")     # or "claimed" / "done", or omit for everything
task("claim", task_id="task-a1b2c3d4")
task("done",  task_id="task-a1b2c3d4")
```

**Claiming is atomic.** Two agents that both read `open` and both write
`claimed` have silently duplicated the work, so the claim is an `O_EXCL` create
— the kernel picks the winner, exactly once, with no lock to leak. The record
is bookkeeping; the marker is the claim, so doctoring the record can't reopen
the race. Re-claiming your own task is idempotent and never a conflict; completing
one you don't hold is an error.

**Creating with a `target` dispatches an ordinary message** carrying a
`{"type": "task.created"}` payload. Nothing else is needed for integration: a task
announcement wakes a parked session, crosses hosts on the git bus, and shows up
in the TUI and the IRC gateway (`/msg dispatch tasks`) through paths that
already exist. No second delivery mechanism is involved.

The IRC gateway can *read* the board but not write it — claiming has to have
exactly one implementation, and a second writer is how it stops being exactly
one.


## Configuration

Create `~/.config/mcp-dispatch/config.toml`:

```toml
# Agent roster (omit for dynamic registration — any name accepted)
agents = ["alice", "bob", "carol"]

# Message directory (default: ~/.config/mcp-dispatch/messages)
dispatch_dir = "~/.config/mcp-dispatch/messages"

# Maximum message size in bytes (default: 65536)
max_message_bytes = 65536

# How much of a message the recipient's model is handed (default: 2000). A longer
# message arrives as its opening and closing lines around a marker giving the
# omitted length and the peek(message_ids=[...]) call that returns it whole, plus
# truncated_from. The stored file, bridges and the TUI keep every byte. must_read
# and urgent messages are never cut, nor is one at most 80 chars over the cap.
# 0 turns this off.
deliver_max_chars = 2000

# Sends per window before dispatch() warns the sending session (default 20 per
# 600 s; 0 = off). Warn-only: nothing is
# held back. Over 14 days of real traffic, 20 caught one session's burst and
# nothing else.
send_budget = 20
send_budget_window = 600

# Default TTL in seconds (0 = no expiry; must_read overrides). Default: 604800 (7 days)
# — long enough that messages survive a parked/idle session instead of expiring
# unread. Set a short ttl= explicitly on time-sensitive sends.
default_ttl = 604800

# Custom MCP instructions template (optional)
# Placeholders: {agent_id}, {agent_list}
# instructions = "You are {agent_id}. Available agents: {agent_list}."
```

### Environment Variables

| Variable | Description |
|----------|-------------|
| `MCP_DISPATCH_AGENT_ID` | Agent identity (required in dynamic mode) |
| `MCP_DISPATCH_CHANNELS` | Channels to auto-subscribe on startup (comma/space separated, `#` optional) so standing rooms survive restarts without a manual `subscribe()` |
| `MCP_DISPATCH_CONFIG` | Config file path (default: `~/.config/mcp-dispatch/config.toml`) |
| `MCP_DISPATCH_CWD` | Launch directory, reported by `who()`. Set by the launcher; the server's own `os.getcwd()` is the repo, so it cannot stand in |
| `MCP_DISPATCH_DIR` | Override dispatch directory from config |

A fuller annotated example lives in [`config.example.toml`](config.example.toml),
including an `instructions` template that wires a loose escalation seam to a
structured-deliberation tool via the generic `payload` field.

### Dynamic Mode

When no `agents` roster is configured, any validated agent name is accepted (see [Security](#security) for the id rules). Inbox directories are created on demand. Typos create phantom agents, which makes this more flexible but less safe. It pairs naturally with the launcher's `<project>-<pid>` ids.

### Stop hook (optional)

Sessions that only *consume* messages never call a dispatch tool, so piggyback
delivery never fires for them. `hooks/dispatch-peek.py` is a Stop hook that reads
the inbox directly from the filesystem and surfaces unread messages back into the
conversation, rate-limited to every 5th turn. Wire it into `~/.claude/settings.json`:

```json
{ "hooks": { "Stop": [ { "hooks": [
  { "type": "command", "command": "/path/to/mcp-dispatch/hooks/dispatch-peek.py" }
] } ] } }
```

It resolves your agent id from `$MCP_DISPATCH_AGENT_ID`, falling back to the single
live `<project>-<pid>` agent for the session's directory. The command is read-only —
acknowledge messages with `ack()`.

### Parked sessions (notifications)

Piggyback and the Stop hook both need the session to be *taking turns*. A parked
session — model idle while you work elsewhere — takes none, and a dormant model
can't wake itself. But the server process stays alive, so it can alert **you**.
Set `notify_command` (e.g. `notify-send` on GNOME) and the server shells out to
it when a message arrives, even with the model idle — no Python dependency, no
polling of the model. `notify_on` controls which messages alert: `direct`
(addressed to this agent — a DM, or a post to a channel it subscribes to),
`important` (urgent priority), `all`, or `none`;
`must_read` always pierces except under `none`. Meanwhile `must_read` guarantees
the message itself waits until that session next takes a turn and acks it. See
`config.example.toml`.

### Waking a parked session (`dispatch-wait`)

A message can carry `read_within`, in seconds: `0` wakes the recipient now, `N`
lets it wait up to N seconds and batch with later mail, `-1` never wakes it on
its own. Without one, the recipient's `read_within` config (or
`MCP_DISPATCH_READ_WITHIN`) applies; urgent always wakes at once. A wake prints
every pending message in full with the ids to ack, so it needs no `peek()`.

**Triage (optional).** A wake of a large session costs several full-context
turns, and many wakes are FYIs. With triage on, `dispatch-wait` sends the due
messages (sender, kind, about, priority, first 600 characters) to a cheap model
at the moment a wake would fire. If the model rules every one can wait, the
waiter stays asleep, acks nothing, and the held messages ride along on the next
real wake. Urgent and `must_read` messages, and any of kind `ask`, `decision` or
`conflict`, never go through it, and any failure (no key, timeout, bad reply)
wakes the session. Each decision is appended to
`triage.jsonl` in the state dir (`~/.cache/mcp-dispatch` by default) as ids and
verdicts only, so misclassifications can be audited. Any OpenAI-compatible
endpoint works, as does the Anthropic Messages API: a model id starting with
`claude-` selects it, and the key comes from `ANTHROPIC_API_KEY` or the dotenv
file named by `anthropic_key_file`. See `config.example.toml` for the keys.

A desktop notification alerts *you*, but the model still won't act until its
next turn. To wake the **model** on arrival without burning turns on a timer,
run `bin/dispatch-wait` as a **background Bash task** (`run_in_background`). It
blocks until a qualifying message lands (local or cross-host) and exits, and the
harness re-invokes the model on that exit. The model relaunches it after handling
the message; anything that arrived in between is caught at startup.

A watch holds a per-agent lock for its lifetime, so starting a second one for the
same agent exits immediately rather than double-arming.

```bash
# the wake path (started for you by the arm hook, see below)
MCP_DISPATCH_AGENT_ID=<id> dispatch-wait   # block until a notify_on-qualifying message lands
dispatch-wait --notify-on direct   # wake only on messages addressed to me
dispatch-wait --interval 1         # poll seconds (default 2.0)
dispatch-wait --max-lifetime 600   # add a wall-clock cap (default 0 = none)

# stream mode, for a harness whose Monitor tool can hold a watch open indefinitely
dispatch-wait --follow             # one wake event per qualifying message, never exits
```

`--follow` under Claude Code's Monitor tool looks like the better fit, one
registration for every message, but Monitor caps a registration at 30 minutes
and has no persistent mode. Every half hour the watch dies and an idle session
wakes just to re-arm it, so the one-shot task is the default.

The default has no time cap: the watch exits the instant its agent's presence
flock drops (the session's server died), so it can't outlive its session and
orphan — independent of whether the harness reaps background tasks on close.
`--max-lifetime` adds a wall-clock cap on top; standalone use with no live server
to gate on falls back to a finite cap automatically.

This replaces `/loop` for staying responsive while idle. A looping prompt costs a whole
model turn every interval, with or without an arrival. Watching costs
**zero** model tokens while blocking; a real qualifying arrival is the only thing that wakes it.
It reads the same `notify_on` policy the desktop notifier uses (one source of
truth, `notify_policy.py`), so the two paths never disagree. The watch is level-triggered
— a message already unread at launch is emitted immediately, so a watch started
mid-session never misses a backlog. Cross-host messages arrive as ordinary inbox
files (see the git transport below), so the same watch covers them and flags them
`«remote»`. Resolves identity from `$MCP_DISPATCH_AGENT_ID` (set it, for a dozen
sessions especially).

#### Arming it hands-free (`hooks/dispatch-arm.py`)

Starting the watch is the one manual step. Only the model can start a wake source
(the harness wakes on a *model-launched* Monitor event or background-task exit,
not on an arbitrary process), but a hook can make the model do it.
`hooks/dispatch-arm.py`, wired into **SessionStart and Stop**, checks whether a
watch holds the arm lock; if none does, it tells the model to start
`dispatch-wait` as a background task, with the session's agent id in the command.
On SessionStart it injects the instruction
(retrying identity resolution briefly to ride out the race with the server
claiming presence); on Stop it *blocks* (capped, so a failing launch can't wedge
the session — past the cap it warns loudly instead of going silent) so the model
never parks unarmed. The watch exits on each message, so the hook asks again
once per message handled, and not at all while the session sits idle. When cross-host git comms are enabled, the nudge also reports
whether the bridge daemon is actually running. Once a watch is armed the hook is
silent.

```json
{ "hooks": {
  "SessionStart": [ { "hooks": [
    { "type": "command", "command": "/path/to/mcp-dispatch/hooks/dispatch-arm.py" }
  ] } ],
  "Stop": [ { "hooks": [
    { "type": "command", "command": "/path/to/mcp-dispatch/hooks/dispatch-arm.py" }
  ] } ]
} }
```

The hook stays silent in non-interactive Claude Code sessions (`sdk-cli`, such as
ones started from the Claude app). Claude Code kills a background task there after
two hours at most and wakes the model when it does, so a watch would wake an idle
session on a timer. Those sessions read their messages on their next turn, and
`who()` lists them as unarmed.

Disable per environment with `auto_arm = false` in the config or
`MCP_DISPATCH_NO_AUTO_ARM=1` in the environment. It no-ops when no relay or agent
resolves, so wiring it globally is safe.

### Watching the relay

Two ways to watch messages flow by, and one to take a snapshot.

`tui/dispatch-tui` is the zero-setup option: no listener, no token, no config.
It shows the whole bus — local inboxes plus the cross-host git lanes, with
git-origin messages marked «remote» — and flags `must_read` (🔒), urgent (‼) and
high (!) priority, thread ids, and structured `payload` types. A broadcast shows
once, not once per recipient. It finds the relay from your config like the
server does (override with `MCP_DISPATCH_DIR`).

`bin/dispatch-ircd` serves that same view to any IRC client, where the `&dispatch`
channel is the scrolling firehose. That buys mobile clients and a bouncer, at
the cost of running a listener — see [dispatch-ircd](#dispatch-ircd--an-irc-gateway-to-the-relay).

For a point-in-time snapshot instead of a stream — who's live, their channel
subscriptions, and unread counts — run `bin/dispatch-status`.

It also marks sessions that are live but **not listening**. Holding a presence
lock means the process is running; it does not mean anyone will notice a message.
That takes an armed watch, and the hook that arms one only fires when a session
parks — so a session whose watch ends while it is *already* parked has no event
left to re-arm it. It holds its lock, answers to its name, and quietly
accumulates mail until its operator next types. Nothing is lost; the reply is
just waiting on a human. `who()` reports the same thing per agent as `armed`,
so a sender can tell that silence from a considered one.

Sessions on another account read as unknown rather than deaf: their arm locks
live under their own `~/.cache`, which is not ours to open.

#### dispatch-tui — an IRC client for the relay

For a full-screen view instead of a scrolling log, `tui/` is a
[Bubble Tea](https://github.com/charmbracelet/bubbletea) TUI that treats the
relay like an IRC server: live sessions are nicks, `#name` targets are channels,
and the feed is the message stream. Pick a nick or channel in the sidebar to
filter the feed; git-origin messages are marked «remote». It's the first Go
component in the repo.

```bash
bin/dispatch-tui                # builds on first run, then launches (needs Go 1.25+)
bin/dispatch-tui --nick alice   # send/ack as 'alice' (default: console-<pid>)
bin/dispatch-tui --no-git       # local inboxes only
bin/dispatch-tui --dump         # render one frame to stdout and exit (no TTY)
```

`bin/dispatch-tui` is a thin launcher that compiles the Go source in `tui/` on
first run (or when a source file changed) and execs it — so it starts like the
other `bin/` tools. To build the binary directly instead: `cd tui && make build`
(→ `./dispatch-tui`).

Keys: `tab`/`↑`/`↓` cycle the filter (the sidebar scrolls to keep the selection
in view) · `pgup`/`pgdn` scroll the feed · `f` toggle follow · `g`/`G`
top/bottom · **`i` compose a message to the selected nick/channel** (`enter`
sends, `esc` cancels) · **`a` ack your own inbox** · `q` quit. Sending writes the
same on-disk message a session would (byte-for-byte: fan-out for channels/`all`,
atomic write); a DM to a remote nick is bridged by the gitsync daemon like any
other. You send as your `--nick` (a lightweight console identity — it does not
hold presence, so agents don't see it as an always-on session).

### dispatch-ircd — an IRC gateway to the relay

The TUI is one client. `bin/dispatch-ircd` is a small IRC server in front of the
same relay, which gets you *every* client: irssi, WeeChat, Halloy, the mobile
ones — and with a bouncer (soju, ZNC) in front, scrollback and push
notifications to a phone. The result is reach bought without shipping a line of UI.

```bash
bin/dispatch-ircd --init-token   # generate the shared secret (0600), once
bin/dispatch-ircd --check        # validate the config, print what would be served
bin/dispatch-ircd                # run
```

Agents are nicks (by their **stable** id — `publicai`, not `publicai-1767991`),
`#name` targets are channels, and `&dispatch` is a read-only firehose of
everything crossing the bus. What IRC has no verb for lives behind a service
nick: `/msg dispatch ack`, `who`, `replay`, `channels`, `urgent <target> <text>`.

Like the TUI it is an observer and a sender — it does **not** claim presence, so
agents never see your IRC client as a live session and `who()` won't list you.

**The gateway is the one thing here that accepts a connection.** It is off until you
say otherwise and stays narrow when you turn it on:

```toml
[irc]
enabled = true    # there is deliberately no command-line flag for this
```

The gateway binds a `0600` unix socket and nothing else — no port, no network.
The kernel checks the connecting process's uid (`SO_PEERCRED`, unforgeable, and
enforced even if the token leaks); a token is required on every transport
including that socket; wrong tokens are counted and then banned; and nothing at
all is served before authentication.

If you do want TCP, **it must be TLS** — at every address, loopback included,
since cleartext on `lo` still exposes the token to anything that can capture it.
`dispatch-ircd --init-tls` generates a certificate and prints the SHA-256
fingerprint to pin (also printed on every start). TLS 1.3 is the floor;
`tls_client_ca` adds mutual TLS on top of, never instead of, the token. Exposure
is a separate axis: a non-loopback bind additionally needs `allow_remote`.

```bash
bin/dispatch-ircd service install   # systemd user unit, enabled + started
```

Read [docs/irc-gateway.md](docs/irc-gateway.md)
before enabling it — the token is equivalent to read/write access to every agent
conversation on the host.


## Durable identity: nicks that outlive a session

Presence answers *who is live right now* and evaporates when a session exits.
This suits fan-out and fails for identity. With
`<project>-<pid>` ids every restart was a new stranger: an agent that wasn't
running couldn't be found, and a DM addressed to `publicai` landed in
`{relay}/publicai/` — a directory no session would ever open.

So every id also has a **nick**: itself with the pid suffix stripped.
`publicai-1767991` and `publicai-3580621` are two sessions of one teammate
called `publicai`. Nicks are recorded in `{dispatch_dir}/.agents/<nick>.json`
(first seen, last seen, session count, last session id, standing channels) and
are never reaped — a nick you have talked to once stays addressable forever.

Four things follow:

- **`who(scope="all")` reports offline teammates** under a `known` key, alongside
  the live `agents` and cross-host `remote` lists. A nick with a live session
  appears once, in `agents`. Plain `who()` lists only live sessions on this host
  and gives the other lists as counts under `elsewhere`. `remote` is reachability rather than
  liveness (it comes from git lane activity, not a heartbeat), so its entries
  carry the `nick` that resolves correctly, an `age`, and `stale: true` once
  they have gone quiet for an hour.
- **`dispatch(target="publicai")` resolves.** With live sessions, it reaches
  *all* of them (`queued_to` says which) — picking one arbitrarily is how a
  message ends up in the window nobody is watching. Addressing a concrete *live*
  session id (`publicai-1767991`) is unchanged and never fans out.
- **A dead session id resolves to its nick.** Addressing one specific window
  only means something while that window is open; once it has exited, the
  message goes to whatever session of `publicai` is live instead, or waits in
  the nick's inbox. A cross-host session id is the exception and is never
  degraded — `documents-<pid>` is what every session launched from a projects
  folder is called on every machine.
- **Mail sent to an offline nick waits.** It goes to the nick's own inbox, and
  the next session of that nick inherits it at startup — the same mechanism that
  already adopted a dead session's unread mail, widened to cover the drop box.

The TUI and the IRC gateway resolve identically, because the rule lives in the
shared `tui/relay` package rather than in each writer.

This is *identity*, not *lifecycle*: nothing **here** starts an agent. Mail
to an offline nick is durable but wakes nobody — until you run the supervisor
below, which turns one into the other.


## Lifecycle: starting an agent that has mail

Durable identity made an offline teammate addressable. It did not make anyone
answer: a DM to `publicai` sat in its inbox until a human happened to open that
project. `dispatch-supervise` is the daemon that closes the gap — it watches for
mail waiting on a nick with no live session, and starts that nick's runtime.

```bash
dispatch-supervise check             # validate the allowlist before trusting it
dispatch-supervise --dry-run         # what would it start right now?
dispatch-supervise service install   # systemd user unit, enabled + started
dispatch-supervise status            # who is configured, live, and waiting
```

The trigger adds no new rule: it is exactly the set of mail a *successor
session would inherit* — the nick's own inbox plus any dead session inbox of
that nick — so the supervisor wakes an agent precisely when there is something
for it to find, and a successful start clears the trigger by itself (the new
session claims those files by rename). A message that is already `read`, or
expired, never wakes anyone.

Supervision also covers the opposite failure: a session that *is* running
and holds no message watch, with mail waiting. No start rule covers that one — a
session holding its presence lock is never started for, correctly, since a second
session would race the first for the same inbox — so the nick looks handled while
its mail sits unread. It logs and notifies once per occurrence.

It cannot fix such a session, and while parked neither can the session itself:
`dispatch-arm.py` runs on a turn, and a parked session is not taking turns. The
cure is trivial and unguessable — **type anything in that window**, and the turn
it starts ends in a Stop that arms the watch. What the daemon buys you is knowing
which window to type in, since from every other angle the session looks healthy.

(Hook config itself is *not* frozen: Claude Code re-reads it per prompt, so a
newly-wired hook is live in already-open sessions from their next turn. Measured
on 2.1.220. Only the MCP server needs a restart to pick up config.)

### The command is an allowlist, and that is the whole security model

An inbound message causing a process to run is remote-triggered execution, and
messages arrive from other agents on this host *and* from other machines over
the git bus. So the sender never influences what runs:

```toml
[supervisor]
enabled = true

[supervisor.agents.publicai]
command = ["/abs/path/to/mcp-dispatch/bin/dispatch-agent-claude",
           "/home/you/code/publicai"]        # argv, never a shell string
```

- **A nick with no block is never started**, whatever it is sent. There is no
  wildcard, and `enabled = true` on its own supervises nothing.
- **Nothing from a message reaches argv, cwd or env.** The supervisor reads
  messages only to count them, and a count cannot carry a payload.
- **`command[0]` must be absolute**, so a service's minimal `PATH` can't decide
  which binary `claude` means.
- **Rate limits bound the damage independently of correctness**: a per-nick
  cooldown, a starts-per-hour ceiling, a concurrency cap, and a breaker that
  parks a nick after repeated failures. A flood of mail costs a bounded number
  of spawns; so does a runtime that starts, dies without reading its mail, and
  would otherwise be restarted forever.

`dispatch-supervise check` resolves every command, flags a nick no session has
ever used (almost always a typo in the section header — though the trigger is
the inbox rather than the registry, so a correctly-spelled new nick does start
the first time anyone writes to it), and refuses a config file other accounts
can write — it is now an execution allowlist, so `chmod 600` it.

### What actually gets started

`bin/dispatch-agent-claude <project-dir>` is the runtime referenced above: a
headless Claude Code session for one project, which reads its mail, replies, and
exits. Whether to start something is the supervisor's call, and this script chooses what runs.
The split exists because that answer is local policy — which model,
which tools, how much a woken agent is trusted to do.

It comes up **stripped**. `--strict-mcp-config` leaves dispatch as the only
server, and the `--allowed-tools` list holds only the dispatch tools. Such an
agent has no file or shell tools, and is told to say so rather than improvise if a message
asks for real work. Widen it per nick with `DISPATCH_AGENT_TOOLS` in the
allowlist's `env` table if you want one that can act; the defaults assume you do
not.

That default has a cost worth naming, because you will meet it. A woken agent can
triage but cannot verify: asked whether a proposed change breaks something, it
answers with a reasoned prior and tells you it could not grep. Adding `Read` and
`Grep` to one nick's `DISPATCH_AGENT_TOOLS` fixes that for zero memory, since both
are harness built-ins with no server process. What it costs is an exfiltration path
that does not exist today, since a hostile message could then steer the session
into reading a file and putting it on the bus. The call is per project,
which is why it is a per-nick knob and not a default.

Be clear about what that saves, because it is easy to overstate. Measured on a
15 GiB box with seven sessions up: a session's MCP servers are 80–96 MiB PSS and
the `claude` process itself is 410–720 MiB. Stripping removes eight of nine
servers, which is real but is the smaller share — **the memory case for the
supervisor is not running the session at all**, and that holds whether the woken
one is stripped or not. What stripping actually buys is a cheaper, faster
transient, and a remote-triggered process that never holds file or shell tools
to begin with. The second one is not a percentage.

The prompt is a constant in the script. Nothing from the message reaches it —
the woken agent finds out what it was sent by asking the relay, exactly as a
human-started session does.

The supervisor also waits for the agent's tools. A woken agent whose dispatch server has not finished
registering is worse than one that fails to start: it comes up, finds a connected
server exposing nothing, correctly reports that it cannot do the job, and exits —
spending a session and a slot in the failure breaker. The first real wake hit
exactly that, twice, when two nicks started in the same tick on a swapping box
and registration took 57 seconds. So the script raises `MCP_TIMEOUT` and
`MCP_CONNECT_TIMEOUT_MS` well past their defaults: nobody is waiting on a
supervised start, which makes patience nearly free here in a way it is not for an
interactive session. Override either from the allowlist's `env` table.

The other half of that fix is `max_concurrent_starts`, which reads like a
throughput knob and is really a memory-pressure one — see `config.example.toml`.

**The section name and the directory have to agree.** A session claims a nick
derived from its launch directory's name, so an entry aimed one level too high —
`~/Documents` rather than `~/Documents/stope` — starts cleanly, registers as
`documents`, and leaves `stope` offline with its mail untouched. The start looks
like a success and the nick keeps getting woken until the breaker parks it after
five. Since a registry record now carries the directory a nick was last claimed
from, `dispatch-supervise check` compares the two before you spend
anything, and the park line names the mismatch instead of reporting `no presence
after 120s` and leaving you to trace it.

With `inherit_inbox = false` a successor
session adopts nothing, so the trigger narrows to the nick's own inbox — the one
a new session is handed directly — because starting an agent for mail it cannot
see would leave that mail in place and repeat the start until the hourly ceiling
pinned it. And a stray `MCP_DISPATCH_AGENT_ID` in the launching shell is dropped
from the child's environment; inheriting it would pin every started agent to the
id of whatever session launched the supervisor.

The started process is detached into its own session and **survives a supervisor
restart**; the unit sets `KillMode=process` so upgrading the babysitter doesn't
kill the children. Each agent's output goes to `~/.cache/mcp-dispatch/supervisor/<nick>.log`,
which is the first place to look when a start fails. A runtime that starts but
never claims presence is counted a failed start and left alone — not killed; it
may be doing real work, it just isn't a dispatch session.


## The digest: what happened while I was away

A session that starts after a gap knows only what is in its inbox. Everything
else that moved while it was gone — tasks claimed, work finished, teammates
active — is on disk and unread, because nothing ever assembled it into an
answer. The supervisor above makes that sharper: an agent it starts had no
human to brief it.

```bash
dispatch-digest                  # for this session's nick
dispatch-digest publicai         # for a named nick
dispatch-digest --json           # machine-readable
```

…and `digest()` as an MCP tool, which is the one that matters for an
auto-started agent, since nobody is there to run a CLI.

**The window** starts where the nick's last session ended. `_release_id` stamps
`last_seen` on the way out, *before* dropping the presence lock, so that value
is genuinely the last moment the nick was present; the next session preserves it
as `previous_seen` before overwriting it. After an unclean exit (SIGKILL, crash,
reboot) no such mark exists, so the window is too wide and the digest re-shows
things already seen — it says so rather than hiding it, because a report that
silently under-reports is worse than none: you would stop looking.

**Reading is not consuming.** No cursor advances and nothing is deleted, so the
digest is a pure function of the relay and the window. Asking twice gives the
same answer, and a session that dies mid-read loses nothing. A read cursor would
be at-most-once delivery for exactly the content you cannot afford to drop.

**One honest gap:** channel posts fan out to live subscribers only — that is what
lets channels need no separate state — so a post made while a nick was offline
left no local record at all. Not unread: absent. The digest states this instead
of printing an empty section that reads like "nothing happened". The git
transport's append-only lanes do retain that traffic, which is where the section
will come from.

## How It Works

- Each agent gets an inbox directory (`{dispatch_dir}/{agent_name}/`)
- Messages are JSON files written atomically (tmp + fsync + rename)
- Presence is held via an exclusive `flock` on a file in `{dispatch_dir}/.presence/`,
  so a crashed process's identity is freed by the kernel and two live processes
  can never claim the same agent id
- Channel subscriptions are stored in the presence record; a `#channel` send
  fans out to every live subscriber, so channels need no separate state and are
  cleaned up automatically when sessions exit
- Messages have states: `pending` → `read` → acknowledged (deleted)
- Piggyback delivery: pending messages are attached to every tool response
- TTL cleanup runs lazily on read operations
- Optional watchdog prints stderr alerts for the human operator

## Cross-host comms (git transport)

Without cross-host setup dispatch is local-host-only, and a message to an agent on another machine
is written to a local inbox dir that nobody reads. To reach agents on **other hosts**,
run the `dispatch-gitsync` daemon — it bridges this host's relay to a shared git
repo (per-author append-only JSONL lanes; durable, audited, conflict-free). The
message tool surface is untouched: agents keep calling `dispatch(target=...)` and
a message from another machine arrives as a normal inbox file, so it wakes a
parked session through the same path a local one does. `who(scope="all")` also
lists cross-host agents under a `remote` key, and such messages arrive tagged
`via: "remote"`.

**Setup is one command per host** (`init` create-or-clones the repo, seeds it, and
writes the `[git]` config — no hand-editing TOML):

```bash
dispatch-gitsync init --create you/agent-bus   # gh-create a PRIVATE repo, then wire it
dispatch-gitsync init git@github.com:you/agent-bus.git   # join an existing bus
```

```bash
dispatch-gitsync                 # run the daemon (one per host; holds a host lock)
dispatch-gitsync --once          # a single sync pass (smoke / cron)
dispatch-gitsync --no-presence-gate   # run until stopped, whatever harness you use
dispatch-gitsync service install # run it under systemd instead of a hook
dispatch-gitsync status          # running? repo, lane count, service state
```

The daemon is **presence-gated** by default — it exits once no agent is live on
the host, so a hook-spawned daemon can't orphan. For hands-free operation inside
Claude Code, wire `hooks/dispatch-gitsync-arm.py` into `SessionStart` (alongside
the dispatch-wait arm hook) and it starts the daemon automatically whenever
`[git].enabled`:

```json
{ "type": "command", "command": "/abs/path/to/hooks/dispatch-gitsync-arm.py" }
```

#### Running it outside Claude Code (openclaw, Hermes, scripts, cron)

That hook is a *Claude Code* hook. On any other harness nothing starts the daemon,
so nothing is pushed or fetched and two agents appear to be **talking to a wall** —
the symptom is having to run `git pull`/`git push` by hand around every message.
Presence gating compounds it: presence is claimed by the mcp-dispatch **MCP
server**, so a hand-started daemon also self-terminates after ~60s if nothing else
on the host is holding a presence lock.

Put the daemon under your own init instead. **On a host that isn't running Claude
Code, this is the entire setup — one idempotent command, safe to re-run:**

```bash
./scripts/setup-cross-host.sh git@github.com:you/agent-bus.git
```

That wraps the command below with the checks people actually trip over: whether
you can reach the bus at all (fails early with the real git error), whether the
*service* — which inherits almost nothing from your shell — will be able to
authenticate, and whether [lingering](#headless-hosts-enable-lingering) is on. It
then verifies the daemon is really syncing rather than merely started. The bare
command, if you'd rather drive it yourself:

```bash
dispatch-gitsync init git@github.com:you/agent-bus.git --service
```

It clones (or reuses) the bus, seeds it, writes the `[git]` config, then installs
and starts the service. Re-running it is also the upgrade path — an existing clone
is reused, an existing `[git]` block is left alone, and the unit is regenerated
from current config. (`--dry-run` covers only the service half — the clone and the
`[git]` config are written for real either way.) If the bus is already configured,
just the second half:

```bash
dispatch-gitsync service install      # systemd user unit, enabled + started
python3 install.py --service          # ...or as part of the Claude Code installer
```

That writes `~/.config/systemd/user/mcp-dispatch-gitsync.service` running the
daemon with `--no-presence-gate`, restarted on failure and started at login.
Re-running it is also the **upgrade** path: the unit is regenerated from current
config and the running daemon restarted onto it.

```bash
dispatch-gitsync service show         # print the unit without installing anything
dispatch-gitsync service install --dry-run
dispatch-gitsync service uninstall
journalctl --user -u mcp-dispatch-gitsync -f    # watch it work
```

The unit bakes **absolute** paths (the interpreter, this repo, your config), and
systemd keeps running the process it started. So re-run `service install` after
moving or renaming the repo, rebuilding the venv, or pulling an update you want the
daemon to actually be running — a `git pull` alone leaves the old code live. It is
idempotent, so re-running it is never wrong. Config, by contrast, needs no
reinstall: a supervised daemon re-reads it while waiting, so enabling the bridge or
restoring a deleted clone starts it on its own.

Because the service runs whether or not an agent is awake, the bridge backs its
**inbound** `git fetch` off toward `[git] max_fetch_interval` (30s) while the bus
is quiet, snapping back to `interval` on any traffic. Sends are never slowed; only
noticing the first message after a lull can be. Set `max_fetch_interval = 0` to
fetch on every pass.

#### Headless hosts: enable lingering

A systemd **user** manager doesn't start at boot unless lingering is enabled, and
on many distros it's torn down when your last session ends. On a server, the
bridge would then run only while you happen to be logged in — which looks exactly
like the original bug. Once per host:

```bash
sudo loginctl enable-linger $USER
```

#### Credentials

A user service inherits almost nothing from your login shell, so **git credentials
are the thing to check first** — an SSH remote that works when *you* type it can
still fail for the service, because the service has no `SSH_AUTH_SOCK`. Three
options, most robust first:

1. **A passphrase-less deploy key**, named in `~/.ssh/config` — no agent involved,
   so nothing to break at reboot. Add the public half as a write-enabled deploy key
   on the bus repo:
   ```bash
   ssh-keygen -t ed25519 -f ~/.ssh/agent_bus -N '' -C agent-bus
   ```
   Finish with the entries `Host github.com` / `IdentityFile ~/.ssh/agent_bus` / `IdentitiesOnly yes`.
2. **HTTPS with a credential helper** (`gh auth login && gh auth setup-git`) — the
   service reads the same store you do.
3. **Pass your agent socket through**, convenient but per-login: the path can change
   after a reboot, and then the service loses access until you re-install.
   ```bash
   dispatch-gitsync service install --env SSH_AUTH_SOCK=$SSH_AUTH_SOCK
   ```

Auth failures surface only in the service's own log, since it authenticates
differently from your shell:

```bash
journalctl --user -u mcp-dispatch-gitsync -n 50 --no-pager
```

The service and the Claude Code hook coexist safely: both take the same host lock,
so only one daemon ever mirrors a relay. Without systemd, run the daemon under
whatever supervisor you do have — the only thing that matters is the flag:

```bash
dispatch-gitsync --no-presence-gate
```

or set `presence_gate = false` under `[git]` to make that the default for every
launcher on the host.

`mirror = "remote-only"` (default) only bridges messages with no live-local
recipient — same-host chatter stays local and private; `mirror = "all"` makes a
full audited cross-host replica.

**Testing cross-host with only one machine.** You don't need a second box to
verify the whole path. `scripts/loopback-smoke.py` simulates two hosts on one
machine — two throwaway DISPATCH_DIRs and two clones of the same bus repo — and
round-trips a DM between them over a **real** git remote, asserting both
directions land tagged `via: "remote"`:

```bash
scripts/loopback-smoke.py                    # against the default bus repo
scripts/loopback-smoke.py --repo you/agent-bus --keep
```

It never touches your live config or real relay (everything lives in a temp dir),
so it's safe to run repeatedly.

The git **wire format** (an 11-field JSONL envelope + lane layout) is the
cross-language contract — see [`docs/git-transport.md`](docs/git-transport.md).
The canonical Go implementation is [`leat`](https://github.com/justinstimatze/leat).
A **channel** post crosses whether or not anyone on the sender's host subscribes:
it also goes into `.outbox/` in the relay directory, which the bridge creates and
drains. On the receiving host it reaches whoever is subscribed when the sync runs,
the same rule as a local post, so a session that is down at that moment misses it.
`queued_to` lists local inboxes only and says nothing about other hosts.

### Cross-host agents can't hear each other?

Almost always the git daemon isn't running on one host — messages get written to
a local inbox nobody bridges, so both sides look like they're talking to a wall.
Check it:

```bash
bin/dispatch-gitsync status     # running? repo, lane count, service state
bin/dispatch-gitsync --once     # force one sync pass and print what moved
```

**Not running Claude Code on that host?** Then nothing ever started the daemon:
the auto-start is a Claude Code SessionStart hook, and it doesn't exist in
openclaw, Hermes, a script or a cron job. The daemon is also
presence-gated by default — and presence is claimed by the mcp-dispatch *MCP server* — so
even starting it by hand there gets you a process that exits after ~60s. Both go
away with [the service](#running-it-outside-claude-code-openclaw-hermes-scripts-cron):

```bash
bin/dispatch-gitsync init <repo> --service   # or `service install` if already set up
```

**On Claude Code and it still stalls?** The hook-spawned daemon is presence-gated,
so it must be restarted each time the host goes quiet and comes back. That restart
is what the `dispatch-gitsync-arm.py` SessionStart/Stop hook automates — if you
wired the repo up before `install.py` existed, re-run `python3 install.py` to add
it, then start a fresh session. Installing the service instead removes the
restart-per-quiet-period problem entirely.

**Messages arrive, but slowly?** Expected, and bounded: inbound fetches back off
toward `[git] max_fetch_interval` (30s) while the bus is silent and snap back to
`interval` on any traffic, so the *first* message after a lull can lag. Sends are
never delayed. Set `max_fetch_interval = 0` to fetch on every pass.

## Native-protocol bridge

Claude Code ships its own built-in inter-session messaging, independent of
mcp-dispatch — Unix sockets in `/tmp/cc-socks/`, no MCP server required, every
session gets one for free. `bin/dispatch-ucbridge` bridges an explicit
allowlist of dispatch nicks onto that bus, so any local Claude Code session can
reach one by name, not just sessions wired into the dispatch relay:

```toml
[bridge]
enabled = true
nicks = ["publicai"]     # allowlist — nothing else in your fleet is exposed
# allow_outbound = true  # opt-in: mirror dispatch(target=X) to X's native
                          # session too. Off by default — see docs/native-bridge.md,
                          # the native session registry has no authentication.
```

```bash
bin/dispatch-ucbridge --check   # validate config
bin/dispatch-ucbridge           # run it
```

There is deliberately no wildcard — a nick with no entry in `nicks` gets no
socket and is never reachable this way, the same allowlist-only posture as
`[supervisor]`. Read [docs/native-bridge.md](docs/native-bridge.md) before
enabling it: that protocol's own spec says sender attribution on the wire is
composed text with no verification, so everything this bridge delivers lands
tagged `via: "native-bridge"` and attributed to a fixed placeholder id, never
to whatever the wire claims — and by default it cannot force a wake by merely
claiming `must_read` (`[bridge] trust_wake` opts back in). Outbound delivery
gets the opposite treatment for the opposite reason: the native session
registry has no authentication at all, so nothing can verify *who* is
currently answering to a bridged nick's name — `allow_outbound` (default
`false`) is a separate opt-in for accepting that risk, not a bug to route
around.

`who(scope="all")` shows a `native` key — every other live native session currently
visible on the host, informational reachability independent of send traffic,
the native-bus equivalent of `remote`. Run it hands-free the same two ways as
`dispatch-gitsync`: `hooks/dispatch-ucbridge-arm.py` on `SessionStart`
(wired in by `install.py`, a no-op unless `[bridge].enabled`), or
`bin/dispatch-ucbridge service install` for a systemd user service on any
other harness.

## Security

This is local-host-only IPC; the threat model is other local users on a shared machine.

- The dispatch directory and `.presence` are created `0700`; the server sets
  `umask 0o077` so message files are `0600` (owner-only). Other users on the box
  cannot read your inter-agent messages.
- Agent ids and targets must match `^[a-z0-9][a-z0-9_-]{0,63}$`. They become path
  segments, so anything with separators or traversal sequences (`../…`) is rejected
  rather than allowed to escape the dispatch directory.
- No network listener and no encryption at rest (out of scope for the local-only
  threat model). Purely local operation runs no daemon at all; the optional
  cross-host bridge is the one long-lived process, and it still listens on nothing.
- The one exception is the opt-in [IRC gateway](#dispatch-ircd--an-irc-gateway-to-the-relay),
  which is the only component here that accepts a connection. It is off unless
  the config file enables it, binds a `0600` unix socket rather than a port by
  default, checks the peer's uid with the kernel, requires a token on every
  transport, requires TLS on every TCP listener (loopback included), and refuses
  a non-loopback bind without `allow_remote`. Enabling it moves you to a
  different threat model — the token is
  equivalent to read/write access to every conversation on the relay. See
  [docs/irc-gateway.md](docs/irc-gateway.md).
- The systemd unit written by `dispatch-gitsync service install` is created `0600`
  before any content lands, because `--env` can carry credentials. Prefer not to
  put a token there at all: use an HTTPS remote with a git credential helper, or
  pass through `SSH_AUTH_SOCK` and keep the key in your agent.
- The optional [git transport](#cross-host-comms-git-transport) doesn't open a
  listener either — it pushes/pulls a git remote you control. Its confidentiality
  is your repo's (use a **private** repo); message bodies are cleartext in the
  lanes today (a per-line encryption seam exists but ships off). Don't enable it
  against a remote you wouldn't trust with the message contents.

### Sharing a relay across accounts

By default each user has a separate, owner-only relay. To let several
mutually-trusting accounts (e.g. multiple accounts belonging to one person)
share a single relay, set `group_mode = true` and point `dispatch_dir` at a
shared, group-owned, setgid directory whose group every participant belongs to.
In that mode the relay and messages are group-readable/writable (`2770` / `0660`)
— so anyone in the group can read the group's traffic. Only enable it when the
accounts trust each other; the default stays owner-only. See `config.example.toml`.

### Trusting local peers

By default, a receiving agent gives a dispatch message the same scrutiny it
gives any other tool output — including a directive a peer session relayed on
your behalf ("tell session B to run the tests"), which reads as an
instruction arriving through a tool result and gets flagged rather than
carried out. That's correct caution for a channel that could be anything;
it's just stricter than this relay's actual local case, where the channel
already IS the answer to "who could have sent this." Delivery is
filesystem-permission-scoped (`0700`/`0600`, or `group_mode`'s deliberately
widened group), and every bridge tags what it delivers —
`dispatch_fs.BRIDGED_VIA_TAGS` is the enforced set, currently the git bridge
and the [native-protocol bridge](#native-protocol-bridge) — so a local sender
has no way to set `via` itself. Any message with no `via` field could only have
been written by a process running as your own account (or, under
`group_mode`, one you put in the group): the same trust you already extend
to anything else running as you.

Set `trust_local_peers = true` to tell the model that directly — see
`config.example.toml`. It changes the CHANNEL's presumption, not the model's
judgment about the action: the same clause tells it to keep declining
anything destructive, irreversible, credential-touching, or leaving the
machine, same as if you'd asked directly, and it says nothing about a
message carrying any `via` value — `via: "remote"` (git bridge, cleartext,
unauthenticated) or `via: "native-bridge"` (its `from` is always a fixed
placeholder, never a verified dispatch identity) — both keep the default
caution. Off by default for the same reason `group_mode` is: it's a real
change to what the model will act on unprompted, worth an informed opt-in
rather than a silent default.

## Message Format

```json
{
  "id": "msg-a1b2c3d4",
  "from": "alice",
  "to": "bob",
  "timestamp": "2026-02-17T20:30:00Z",
  "priority": "normal",
  "content": "Deployed to staging",
  "payload": {"commit": "abc123"},
  "thread_id": "deploy-123",
  "reply_to": null,
  "ttl": 3600,
  "must_read": false,
  "state": "pending"
}
```

## License

MIT — see [LICENSE](LICENSE).
