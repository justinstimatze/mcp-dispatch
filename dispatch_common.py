"""Shared, side-effect-free plumbing for the dispatch hooks *and* bin/ scripts.

Config resolution (top-level-over-``[dispatch]``-table), the dispatch/state dir
lookups, the md5 lock-key, and the flock probe/acquire primitives were each
copy-pasted across ``hooks/dispatch-arm.py``, ``hooks/dispatch-gitsync-arm.py``,
``bin/dispatch-wait`` and ``bin/dispatch-gitsync`` — four near-copies that had
already drifted once (gitsync-arm silently ignored ``[dispatch].auto_arm``). This
module is the single source all four import, so they can't diverge again. It
lives at the repo root beside the other shared modules (``notify_policy``,
``dispatch_fs``) the bin scripts already import.

Stdlib plus ``dispatch_fs``, which is itself stdlib-only. Identity resolution
needs the nick rule, and the alternative — every caller re-deriving it — is the
drift this module exists to end: ``bin/dispatch-wait`` had its own regex copy
that no longer matched the launcher's.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shlex

# Runs only the operator's own notify_command, as an argv list with shell=False.
import subprocess  # nosec B404
import time
from pathlib import Path

import dispatch_fs


def truthy(val: str | None) -> bool:
    return (val or "").strip().lower() in {"1", "true", "yes", "on"}


def load_config() -> dict:
    """Raw parse of the config TOML (empty dict if absent/unreadable)."""
    cfg = os.environ.get("MCP_DISPATCH_CONFIG") or os.path.expanduser(
        "~/.config/mcp-dispatch/config.toml"
    )
    if not os.path.exists(cfg):
        return {}
    try:
        import tomllib

        with open(cfg, "rb") as f:
            return tomllib.load(f)
    except Exception:
        return {}


def flat(cfg: dict, key: str):
    """A top-level key wins over the same key in a ``[dispatch]`` table — the repo
    convention shared by dispatch-wait / dispatch-peek."""
    val = cfg.get(key)
    if val is not None:
        return val
    sub = cfg.get("dispatch")
    return sub.get(key) if isinstance(sub, dict) else None


def dispatch_dir(cfg: dict) -> Path:
    raw = (
        os.environ.get("MCP_DISPATCH_DIR")
        or os.environ.get("DISPATCH_DIR")
        or flat(cfg, "dispatch_dir")
        or "~/.config/mcp-dispatch/messages"
    )
    return Path(os.path.expanduser(str(raw)))


def state_dir() -> Path:
    raw = os.environ.get("MCP_DISPATCH_STATE_DIR") or "~/.cache/mcp-dispatch"
    return Path(os.path.expanduser(raw))


def auto_arm_disabled(cfg: dict) -> bool:
    """True if auto-arm is opted out — via ``MCP_DISPATCH_NO_AUTO_ARM`` or
    ``auto_arm = false`` at either the top level OR under ``[dispatch]`` (both
    hooks now honor both, which fixes the historical gitsync-arm drift)."""
    if truthy(os.environ.get("MCP_DISPATCH_NO_AUTO_ARM")):
        return True
    return flat(cfg, "auto_arm") is False


def background_tasks_capped() -> bool:
    """True in a session whose harness kills background tasks on a timer.

    Claude Code stops a background Bash command in a non-interactive (`sdk-cli`)
    session after 30 minutes by default and 2 hours at most, and re-invokes the
    model when it does. A watch there ends on the clock instead of on a message,
    so asking for the next one wakes an idle session every two hours for as long
    as it lives, past the prompt cache's one-hour lifetime, so most of those wakes
    rewrite the whole conversation to the cache. Interactive (`cli`) sessions have
    no such limit.

    Such a session is never asked to hold a watch. Its mail stays in the inbox and
    is read on its next turn, and who() reports it as unarmed."""
    return os.environ.get("CLAUDE_CODE_ENTRYPOINT") == "sdk-cli"


def md5_key(text: str) -> str:
    return hashlib.md5(text.encode(), usedforsecurity=False).hexdigest()[:8]


def arm_block_count(agent_id: str, state: Path | None = None) -> int:
    """How many consecutive times the Stop hook has blocked this id trying to
    arm it (hooks/dispatch-arm.py owns writing this; this is the read side for
    who() to explain an unarmed session instead of just naming it).

    0 means the Stop hook has never fired for this id at all — most often
    because the session hasn't completed a first turn since it started, not
    because arming failed. A count at or past the hook's cap means it kept
    failing and the hook gave up (and already fired a desktop warning).

    ``state`` mirrors ``armed()``'s own override param: a session that published
    a non-default state_dir writes its counter there too, and reading the
    default location for it would silently report 0 (looks fresh) for a session
    that's actually wedged."""
    f = (state or state_dir()) / f"armblock-{md5_key(agent_id)}.txt"
    try:
        return int(f.read_text())
    except (OSError, ValueError):
        return 0


def notify(summary: str, body: str = "", cfg: dict | None = None) -> bool:
    """Fire the operator's ``notify_command``, if they set one. False if not.

    Argv list, never a shell, and ``--`` stops a body beginning with a hyphen
    from being read as options. Best-effort by design: a desktop that isn't
    there must never be able to fail a caller doing real work.

    (``server.py`` keeps its own call — it notifies per message from a background
    thread against a constant resolved at import, and re-reading config on that
    path would buy nothing.)
    """
    conf = load_config() if cfg is None else cfg
    cmd = str(flat(conf, "notify_command") or "").strip()
    if not cmd:
        return False
    try:
        subprocess.run(  # nosec B603 - argv from local trusted config, shell=False
            [*shlex.split(cmd), "--", summary, body],
            timeout=5,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return True


def process_chain(pid: int | None = None, depth: int = 8) -> list[int]:
    """A process's ancestry, nearest parent first.

    Two sessions opened in the same project directory derive the same nick and
    are indistinguishable by name, by directory, and by anything else in the
    presence record — but they hang off different `claude` processes, and a hook
    running inside one of them hangs off the same one. That shared ancestor is
    the only thing on the box that says which session a hook belongs to.

    Returns [] where /proc is absent or unreadable, so every caller has to treat
    ancestry as a tie-breaker it may not get rather than a fact it can rely on.
    """
    out: list[int] = []
    cur = os.getpid() if pid is None else pid
    for _ in range(depth):
        try:
            stat = Path(f"/proc/{cur}/stat").read_text()
        except OSError:
            break
        # comm sits in parens and may contain spaces and parens of its own, so
        # split after the LAST ')' — the field-counting version reads a `tmux:
        # server` process's ancestry as garbage.
        fields = stat.rpartition(")")[2].split()
        if len(fields) < 2:
            break
        try:
            cur = int(fields[1])  # ppid
        except ValueError:
            break
        if cur <= 1:
            break
        out.append(cur)
    return out


def pick_by_ancestry(candidates: dict[str, list[int]], mine: list[int] | None = None) -> str | None:
    """Of several equally-named sessions, the one sharing our nearest ancestor.

    Unrelated sessions still meet at the terminal, the desktop shell and init,
    so proximity is what carries the answer: the sibling under our own `claude`
    intersects our chain far sooner than a stranger under someone else's. Ties
    and empty chains return None — declining to guess, because arming the wrong
    session is worse than arming none.
    """
    ours = process_chain() if mine is None else mine
    if not ours:
        return None
    rank = {pid: i for i, pid in enumerate(ours)}
    scored: list[tuple[int, str]] = []
    for aid, chain in candidates.items():
        near = [rank[p] for p in chain or [] if p in rank]
        if near:
            scored.append((min(near), aid))
    if not scored:
        return None
    scored.sort()
    if len(scored) > 1 and scored[0][0] == scored[1][0]:
        return None  # equidistant: no evidence, so no answer
    return scored[0][1]


def resolve_agent_id(dispatch_dir: Path, cwd: str) -> str | None:
    """Which live session belongs to the process asking.

    ``MCP_DISPATCH_AGENT_ID`` when set; otherwise the live presence records whose
    id starts with the nick this directory produces, narrowed by ancestry when
    more than one matches. None means genuinely undecidable — a caller that arms,
    peeks or waits on a guess would attach itself to a stranger's session.

    Both the arm hook and the waiter used to carry their own copy of this, and
    the copies were where the bugs were: one re-derived the nick with a regex
    that drifted from the launcher's, and both dropped every candidate the
    moment a project had two windows open.
    """
    explicit = (os.environ.get("MCP_DISPATCH_AGENT_ID") or "").strip().lower()
    if explicit:
        return explicit

    prefix = dispatch_fs.nick_for_dir(cwd)
    if not prefix:
        return None
    matches: dict[str, list[int]] = {}
    for pf in (dispatch_dir / ".presence").glob("*.json"):
        try:
            data = json.loads(pf.read_text())
        except (json.JSONDecodeError, OSError):
            continue
        aid = str(data.get("agent_id", ""))
        if not (aid.startswith(f"{prefix}-") and flock_held(pf)):
            continue
        # Walked now rather than read from a stored field. The record's pid is
        # the server process, and the held flock is what proves it is still that
        # process — so the ancestry is current, needs nothing written at startup,
        # and answers for sessions that were already running when this shipped.
        try:
            matches[aid] = process_chain(int(data.get("pid")))
        except (TypeError, ValueError):
            matches[aid] = []
    if len(matches) == 1:
        return next(iter(matches))
    # Two windows on one project is ordinary and it used to disarm both: the
    # prefix matched twice, this gave up, and neither session could ever be told
    # it was deaf. They hang off different `claude` processes, and so does the
    # hook or waiter asking — that is the tie-break.
    return pick_by_ancestry(matches)


def arm_lock(agent_id: str, state: Path | None = None) -> Path:
    """The lock a live ``dispatch-wait`` holds while a session is armed.

    ``state`` overrides the local cache directory, for a reader asking about a
    session that is not its own: the lock lives under the *watcher's* HOME, so
    resolving it against ours would answer about a file that was never going to
    exist there. Sessions record their own state directory in the presence file.
    """
    return (state or state_dir()) / f"wait-{md5_key(agent_id)}.lock"


# How long after a one-shot watch wakes its session that session counts as
# handling the message rather than deaf. The watch exits on the wake, so for the
# whole reply the arm lock is free and armed() says False; without this, who()
# told senders not to expect a reply from exactly the session writing one.
HANDLING_WINDOW = 900.0


def wake_record(agent_id: str, state: Path | None = None) -> Path:
    """Written by a one-shot ``dispatch-wait`` when it wakes its session.

    Holds the ids it reported, so a relaunch before the model has read them does
    not exit on the same messages again, and its mtime is when the wake
    happened, which is what ``handling()`` reads."""
    return (state or state_dir()) / f"waitwoke-{md5_key(agent_id)}.json"


def handling(agent_id: str, state: Path | None = None, within: float = HANDLING_WINDOW) -> bool:
    """True if a watch woke this session within ``within`` seconds."""
    try:
        return time.time() - wake_record(agent_id, state).stat().st_mtime < within
    except OSError:
        return False


def handling_for(rec: dict) -> bool:
    """``handling()`` for a presence record, against the session's own state dir."""
    aid = str(rec.get("agent_id") or "")
    if not aid:
        return False
    raw = rec.get("state_dir")
    return handling(aid, Path(str(raw)) if raw else None)


def armed(agent_id: str, state: Path | None = None) -> bool | None:
    """Whether a watch is holding this session's arm lock — the difference
    between a session that is running and one that will hear you.

    None means unprobeable, not unarmed. Another uid's cache directory is not
    ours to read, and calling a session deaf on the strength of a permission
    error would be a confident wrong answer where "can't tell" is the true one.
    """
    lock = arm_lock(agent_id, state)
    try:
        lock.open().close()
    except FileNotFoundError:
        return False  # no watch has ever armed this id
    except OSError:
        return None  # someone else's cache, or otherwise not ours to read
    return flock_held(lock)


def armed_for(rec: dict, presence_file: Path) -> bool | None:
    """``armed()`` for a presence record — the reader's side of the same fact.

    A session with no watch still receives mail; nothing wakes it to read it, so
    it answers whenever its operator next types. That is a different state from
    being offline and it deserves a different word.

    Sessions publish their own state directory. Ones started before that field
    existed get our directory instead, but only when the presence file is ours to
    begin with: another uid's session resolved against our cache finds no lock
    and would be reported deaf, which is the one wrong answer worth going out of
    the way to avoid.
    """
    aid = str(rec.get("agent_id") or "")
    if not aid:
        return None
    raw = rec.get("state_dir")
    if raw:
        return armed(aid, Path(str(raw)))
    try:
        if presence_file.stat().st_uid != os.getuid():
            return None
    except OSError:
        return None
    return armed(aid)


ARM_NUDGE_INTERVAL = 600  # seconds between repeats of the same unarmed notice


def waiter_path() -> Path:
    """``bin/dispatch-wait``, absolute, because the model has to type it."""
    return Path(__file__).resolve().parent / "bin" / "dispatch-wait"


def git_bridge_note(cfg: dict, relay: Path) -> str:
    """Whether the cross-host bridge is actually pulling, when it is enabled.

    An armed watch alone won't surface remote messages: those arrive in this
    inbox only because the gitsync daemon puts them there. Arming while the
    daemon is down looks identical to arming while it is up, right until a
    message from another host doesn't come."""
    raw = cfg.get("git")
    git = raw if isinstance(raw, dict) else {}
    if not (git.get("enabled") or os.environ.get("MCP_DISPATCH_GIT_ENABLED")):
        return ""
    lock = state_dir() / f"gitsync-{md5_key(str(relay))}.lock"
    if flock_held(lock):  # daemon holds this flock while running
        return (
            "\n\nCross-host git bridge: LIVE — messages from other hosts arrive in "
            "this same inbox, so this one watch covers both local and remote."
        )
    return (
        "\n\n⚠ Cross-host git bridge is ENABLED but its daemon is NOT running — "
        "remote messages won't arrive until it is. Start it as a detached shell "
        f"task:\n\n    {waiter_path().parent / 'dispatch-gitsync'}\n\n"
        "or check `dispatch-gitsync status`."
    )


def arm_instruction(agent_id: str, cfg: dict | None = None, relay: Path | None = None) -> str:
    """What to tell a session that holds no message watch.

    Two callers now say this: the arm hook, at session start and on the way to
    parking, and the server, on a tool result the model was already getting. They
    have to say the same thing — a session acting on one wording and then seeing
    another has no way to tell they describe one problem.

    The watch is a one-shot background Bash task, not `--follow` under Monitor.
    Monitor caps a registration at 30 minutes and has no persistent mode, so a
    `--follow` watch died every half hour and the Stop hook woke an idle session
    just to re-arm it. A background task in an interactive session has no cap and
    exits only on a message; callers check background_tasks_capped() first.
    The agent id goes in the command because the waiter's fallback resolves it
    from the working directory, which fails when the session sits in a
    subdirectory of the project."""
    conf = load_config() if cfg is None else cfg
    root = dispatch_dir(conf) if relay is None else relay
    return (
        f"[mcp-dispatch] No message watch is armed for '{agent_id}'. While parked "
        "you won't see new messages until one is. Start one NOW as a background "
        "Bash task (run_in_background: true):\n\n"
        f"    MCP_DISPATCH_AGENT_ID={agent_id} {waiter_path()}\n\n"
        "It costs zero tokens while idle, has no time limit, and exits the moment "
        "a qualifying message (local OR cross-host) lands, which wakes you. Start "
        "it again after handling each message; a message that arrives in between "
        "is caught at startup. This notice goes quiet while the watch holds its "
        "lock." + git_bridge_note(conf, root)
    )


def arm_nudge_due(
    agent_id: str, interval: float = ARM_NUDGE_INTERVAL, state: Path | None = None
) -> bool:
    """True at most once per ``interval``, and stamps the clock when it says yes.

    The cap is for harnesses with no background tasks, where the instruction can
    never be carried out: without it the notice would ride along on every single
    tool result for the life of the session. A session that *can* arm does so on
    the first one, and is asked again only after its watch has exited on a message
    and the handling window (see HANDLING_WINDOW) has passed without a re-arm.

    An unwritable state directory means we can't remember having asked, so we ask
    again — the notice is advisory text on a result the caller wanted anyway, and
    repeating beats going quiet about a session nothing can reach."""
    stamp = (state or state_dir()) / f"armnudge-{md5_key(agent_id)}.txt"
    try:
        if time.time() - stamp.stat().st_mtime < interval:
            return False
    except OSError:
        pass
    try:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text(str(int(time.time())))
    except OSError:
        pass
    return True


def flock_held(path: Path) -> bool:
    """True if some live process holds an exclusive flock on ``path``. We probe by
    trying to take it: success (we got it) means nobody holds it — release and
    report not-held. Opened read-only, so it never *creates* the file: a missing
    file (or a stale leftover nobody holds) reads as not-held. uid-agnostic and
    pid-reuse-immune; the kernel frees the lock the instant the holder dies."""
    try:
        fh = open(path)
    except OSError:
        return False
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return False
    except OSError:
        return True
    finally:
        fh.close()


def acquire_flock(path: Path, *, attempts: int = 1, backoff: float = 0.05):
    """Take an exclusive flock on ``path`` and RETURN the held handle (kept open so
    the lock lives for the caller's lifetime; the kernel releases it on exit/death).
    Returns ``None`` if the lock is already held elsewhere or the dir is unwritable.

    Single-instance guard for the waiter and the git daemon. Unlike ``flock_held``
    (a probe that immediately releases), this holds. ``attempts>1`` retries with a
    short ``backoff`` between tries — the arm hook probes this same lock to test
    liveness, and that momentary hold can collide with a just-starting holder, so
    one retry keeps a probe from masquerading as a rival. Opened ``a+`` so it does
    create the lock file (that's the point — the file's existence anchors the lock)."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(path, "a+")  # noqa: SIM115 - held for the caller's process lifetime
    except OSError:
        return None
    for attempt in range(max(1, attempts)):
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except OSError:
            if attempt < attempts - 1:
                time.sleep(backoff)
    fh.close()
    return None
