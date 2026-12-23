#!/usr/bin/env python3
"""Throwaway: the same two-host tests over three candidate transports.

    next_transport.py nats --bin /path/to/nats-server
    next_transport.py ergo --bin /path/to/ergo --ergo-default /path/to/default.yaml
    next_transport.py git

Two "hosts" are two relay directories on this machine. Everything outside the
transport is the real code: dispatch_fs.send_message writes the mail, presence is
a held flock, and bin/dispatch-wait is what wakes. Only the bridge differs. NATS
listens on 127.0.0.1, Ergo on a unix socket; all state is in a temp directory.

Not for production: no auth, no TLS, no reconnect tuning. See docs/next-transport.md.
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import dispatch_fs as dfs  # noqa: E402
from git_bridge import GitBridge  # noqa: E402

SCAN = 0.05  # how often a bridge looks for new local mail


class Host:
    """One machine: a relay directory plus the live sessions on it."""

    def __init__(self, root: Path, name: str) -> None:
        self.name, self.dir, self.state = name, root / name / "messages", root / name / "state"
        (self.dir / ".presence").mkdir(parents=True)
        (self.dir / dfs.OUTBOX).mkdir()
        self.state.mkdir()
        self._held: list = []

    def go_live(self, agent: str, channels: list[str]) -> None:
        pf = self.dir / ".presence" / f"{agent}.json"
        pf.write_text(json.dumps({"agent_id": agent, "channels": channels}))
        fh = open(pf, "a+")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        self._held.append(fh)

    def send(self, frm: str, to: str, text: str) -> str:
        return dfs.send_message(
            self.dir, frm, to, text,
            dynamic_mode=True, agent_ids=[], max_message_bytes=65536, default_ttl=604800,
        )["id"]  # fmt: skip

    def inbox(self, agent: str) -> list[str]:
        return [json.loads(f.read_text())["id"] for f in (self.dir / agent).glob("*.json")]


class Bridge:
    """Local mail out, remote mail in. A subclass supplies publish() and pump().

    A local file is only marked sent once publish() returns, which it does only
    when the server has stored the message. That is the whole crash story: until
    then the mail is on the sender's disk and is retried.
    """

    def __init__(self, host: Host) -> None:
        self.h = host
        self.sent = dfs.load_ledger(host.state / "sent.json", 1e9)
        self.seen = dfs.load_ledger(host.state / "seen.json", 1e9)
        self.redelivered = 0

    async def publish(self, msg: dict) -> None: ...
    async def pump(self) -> None: ...

    def _pending(self):
        dirs = [d for d in self.h.dir.iterdir() if d.is_dir() and not d.name.startswith(".")]
        for d in [*dirs, self.h.dir / dfs.OUTBOX]:
            for f in sorted(d.glob("*.json")):
                msg = json.loads(f.read_text())
                if msg.get("_via") not in dfs.BRIDGED_VIA_TAGS:
                    yield f, msg

    async def outbound(self) -> None:
        live = set(dfs.live_agents(self.h.dir))
        for f, msg in list(self._pending()):
            if msg["id"] not in self.sent:
                if msg["to"] != "all" and msg["to"] not in live:
                    await self.publish(msg)
                self.sent[msg["id"]] = time.time()
                dfs.save_ledger(self.h.state / "sent.json", self.sent, 1e9)
            if f.parent.name == dfs.OUTBOX:
                f.unlink()

    def deliver(self, msg: dict) -> None:
        if msg["id"] in self.sent:
            return  # our own, echoed back
        if msg["id"] in self.seen:
            self.redelivered += 1
            return
        to = msg["to"]
        rcpts = dfs.channel_subscribers(self.h.dir, to[1:]) if to.startswith("#") else [to]
        for r in rcpts:
            (self.h.dir / r).mkdir(exist_ok=True)
            dfs.atomic_write(
                self.h.dir / r / dfs.message_filename(msg["from"]),
                {**msg, "state": "pending", "_via": "git"},
            )
        self.seen[msg["id"]] = time.time()
        dfs.save_ledger(self.h.state / "seen.json", self.seen, 1e9)

    async def _forever(self, step) -> None:
        while True:
            try:
                await step()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - server down: the mail is on disk, try again
                await asyncio.sleep(0.2)
            await asyncio.sleep(SCAN)

    async def run(self) -> None:
        await asyncio.gather(self._forever(self.outbound), self._forever(self.pump))


# ── NATS JetStream ───────────────────────────────────────────────────────────


class NatsServer:
    def __init__(self, root: Path, args) -> None:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.conf = root / "nats.conf"
        # sync_interval: always = fsync before the publisher hears "stored".
        self.conf.write_text(
            f"listen: 127.0.0.1:{self.port}\n"
            f'jetstream {{ store_dir: "{root}/js", sync_interval: always }}\n'
        )
        self.root, self.bin, self.log = (
            root,
            os.path.abspath(args.bin),
            open(root / "server.log", "a"),
        )

    def start(self) -> None:
        self.p = subprocess.Popen(
            [self.bin, "-c", str(self.conf)], stdout=self.log, stderr=self.log
        )

    def kill(self) -> None:
        self.p.send_signal(signal.SIGKILL)
        self.p.wait()


class NatsBridge(Bridge):
    server: NatsServer

    async def connect(self) -> None:
        import nats

        async def quiet(_e) -> None: ...

        self.nc = await nats.connect(
            f"nats://127.0.0.1:{self.server.port}",
            max_reconnect_attempts=-1, reconnect_time_wait=0.1, error_cb=quiet,
        )  # fmt: skip
        self.js = self.nc.jetstream(timeout=1)
        await self.js.add_stream(name="MAIL", subjects=["mail.>"])
        self.sub = await self.js.pull_subscribe("mail.>", durable=self.h.name)
        self.claims = await self.js.create_key_value(bucket="claims")

    async def publish(self, msg: dict) -> None:
        to = msg["to"]
        subject = f"mail.chan.{to[1:]}" if to.startswith("#") else f"mail.dm.{to}"
        # The id header makes the server drop a retry it had already stored.
        await self.js.publish(subject, json.dumps(msg).encode(), headers={"Nats-Msg-Id": msg["id"]})

    async def pump(self) -> None:
        import nats

        try:
            batch = await self.sub.fetch(50, timeout=1)
        except nats.errors.TimeoutError:
            return
        for m in batch:
            self.deliver(json.loads(m.data))
            await m.ack()  # after the inbox file is fsynced, never before

    async def claim(self, task: str, who: str) -> bool:
        try:
            await self.claims.create(task, who.encode())
            return True
        except Exception:  # noqa: BLE001 - KeyWrongLastSequence: somebody has it
            return False


# ── Ergo ─────────────────────────────────────────────────────────────────────


class ErgoServer:
    def __init__(self, root: Path, args) -> None:
        import yaml

        self.sock = str(root / "ergo.sock")
        c = yaml.safe_load(Path(args.ergo_default).read_text())
        c["server"]["listeners"] = {self.sock: {}}
        c["server"]["max-line-len"] = 65536  # the default 512 cuts over half of real mail
        c["server"]["enforce-utf8"] = True
        c["fakelag"]["enabled"] = False
        c["datastore"]["path"] = str(root / "ircd.db")
        c["datastore"]["sqlite"] = {
            "enabled": True, "database-path": str(root / "hist.db"),
            "busy-timeout": "5s", "max-conns": 1,
        }  # fmt: skip
        c["history"]["persistent"] = {
            "enabled": True, "unregistered-channels": True,
            "registered-channels": "mandatory", "direct-messages": "mandatory",
        }  # fmt: skip
        c["accounts"]["multiclient"]["always-on"] = "mandatory"
        c["accounts"]["registration"]["throttling"] = {"enabled": False}
        c["languages"]["enabled"] = False
        c["logging"] = [{"method": "stderr", "type": "*", "level": "info"}]
        self.conf = root / "ergo.yaml"
        self.conf.write_text(yaml.safe_dump(c))
        self.root, self.bin, self.log = (
            root,
            os.path.abspath(args.bin),
            open(root / "server.log", "a"),
        )
        subprocess.run([self.bin, "initdb", "--conf", str(self.conf)], cwd=root, check=True,
                       stdout=self.log, stderr=self.log)  # fmt: skip

    def start(self) -> None:
        self.p = subprocess.Popen(
            [self.bin, "run", "--conf", str(self.conf)],
            cwd=self.root,
            stdout=self.log,
            stderr=self.log,
        )

    kill = NatsServer.kill


class Irc:
    """The smallest IRC client that can wait for a reply."""

    async def open(self, sock: str, nick: str, sasl: str | None = None) -> None:
        self.r, self.w = await asyncio.open_unix_connection(sock, limit=1 << 20)
        self.put("CAP REQ :message-tags server-time batch echo-message labeled-response "
                 "draft/chathistory sasl")  # fmt: skip
        self.put(f"NICK {nick}")
        self.put(f"USER {nick} 0 * :{nick}")
        if sasl:
            import base64

            self.put("AUTHENTICATE PLAIN")
            blob = base64.b64encode(f"\0{nick}\0{sasl}".encode()).decode()
            self.put(f"AUTHENTICATE {blob}")
        self.put("CAP END")
        await self.until(lambda c, p: c == "001")

    def put(self, line: str) -> None:
        self.w.write(line.encode() + b"\r\n")

    async def line(self) -> tuple[dict, str, list[str]]:
        while True:
            raw = await self.r.readline()
            if not raw:
                raise ConnectionError("server closed the connection")
            s, tags = raw.decode().rstrip("\r\n"), {}
            if s[0] == "@":
                t, s = s[1:].split(" ", 1)
                tags = dict(x.partition("=")[::2] for x in t.split(";"))
            if s[0] == ":":
                s = s.split(" ", 1)[1]
            head, sep, tail = s.partition(" :")
            cmd, *params = head.split()
            if cmd == "PING":
                self.put(f"PONG :{tail or params[0]}")
                continue
            return tags, cmd, params + ([tail] if sep else [])

    async def until(self, ok, timeout: float = 3) -> tuple[dict, str, list[str]]:
        async with asyncio.timeout(timeout):
            while True:
                tags, cmd, params = await self.line()
                if ok(cmd, params):
                    return tags, cmd, params


class ErgoBridge(Bridge):
    """One connection to send and one to receive, both in #bus.

    IRC has no receiver cursor, so the bridge keeps the last msgid itself and asks
    CHATHISTORY for what came after it each time it connects.
    """

    server: ErgoServer
    tx: Irc | None = None
    rx: Irc | None = None

    async def connect(self) -> None:
        await self._tx()
        self.cursor = self.h.state / "cursor"

    async def _tx(self) -> Irc:
        if self.tx is None:
            c = Irc()
            await c.open(self.server.sock, f"{self.h.name}-tx-{uuid.uuid4().hex[:4]}")
            c.put("JOIN #bus")
            await c.until(lambda cmd, p: cmd == "366")
            self.tx = c
        return self.tx

    async def publish(self, msg: dict) -> None:
        try:
            c = await self._tx()
            c.put(f"PRIVMSG #bus :{json.dumps(msg)}")
            # The echo is IRC's nearest thing to a receipt.
            await c.until(lambda cmd, p: cmd == "PRIVMSG" and msg["id"] in p[-1])
        except Exception:
            self.tx = None
            raise

    async def pump(self) -> None:
        try:
            if self.rx is None:
                c = Irc()
                await c.open(self.server.sock, f"{self.h.name}-rx-{uuid.uuid4().hex[:4]}")
                c.put("JOIN #bus")
                await c.until(lambda cmd, p: cmd == "366")
                last = self.cursor.read_text() if self.cursor.exists() else ""
                c.put(f"CHATHISTORY AFTER #bus msgid={last} 1000" if last
                      else "CHATHISTORY LATEST #bus * 1000")  # fmt: skip
                self.rx = c
            tags, cmd, params = await self.rx.line()
            # HistServ replays joins and quits as PRIVMSGs; only ours are JSON.
            if cmd == "PRIVMSG" and params[0] == "#bus" and params[-1][0] == "{":
                self.deliver(json.loads(params[-1]))
                self.cursor.write_text(tags["msgid"])
        except Exception:
            self.rx = None
            raise


# ── git, as shipped ──────────────────────────────────────────────────────────


class GitServer:
    """A bare repo. "Killed" means it stops being reachable."""

    def __init__(self, root: Path, args) -> None:
        self.bare, self.gone = root / "bus.git", root / "bus.gone"
        seed = root / "seed"
        for cmd in (
            ["git", "init", "-q", "--bare", "-b", "main", self.bare],
            ["git", "init", "-q", "-b", "main", seed],
            ["git", "-C", seed, "-c", "user.name=s", "-c", "user.email=s@x",
             "commit", "-q", "--allow-empty", "-m", "seed"],
            ["git", "-C", seed, "push", "-q", self.bare, "main"],
        ):  # fmt: skip
            subprocess.run([str(c) for c in cmd], check=True)

    def start(self) -> None:
        if self.gone.exists():
            self.gone.rename(self.bare)

    def kill(self) -> None:
        self.bare.rename(self.gone)


class ShippedGitBridge(Bridge):
    server: GitServer

    async def connect(self) -> None:
        repo = self.h.state / "bus"
        if not repo.exists():
            subprocess.run(["git", "clone", "-q", str(self.server.bare), str(repo)], check=True)
        self.g = GitBridge(self.h.dir, repo, remote="origin", max_fetch_interval=30.0)

    async def claim(self, task: str, who: str) -> bool:
        """Push a commit naming the holder to a ref that must not exist yet."""

        def go() -> bool:
            git = ["git", "-C", str(self.g.repo_dir), "-c", f"user.name={who}",
                   "-c", f"user.email={who}@x"]  # fmt: skip
            tree = subprocess.run(
                [*git, "rev-parse", "HEAD^{tree}"], capture_output=True, text=True
            )
            made = subprocess.run([*git, "commit-tree", tree.stdout.strip(), "-m", f"{who} {task}"],
                                  capture_output=True, text=True)  # fmt: skip
            ref = f"refs/claims/{task}"
            push = [*git, "push", "-q", f"--force-with-lease={ref}:", "origin",
                    f"{made.stdout.strip()}:{ref}"]  # fmt: skip
            return subprocess.run(push, capture_output=True).returncode == 0

        return await asyncio.to_thread(go)

    async def run(self) -> None:
        while True:  # the daemon's defaults: 2 s passes, fetch backing off to 30 s
            await asyncio.to_thread(self.g.tick_guarded)
            await asyncio.sleep(2.0)


# ── the tests ────────────────────────────────────────────────────────────────


async def wait_for(cond, timeout: float) -> float | None:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if cond():
            return time.monotonic() - t0
        await asyncio.sleep(0.002)
    return None


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("transport", choices=["nats", "ergo", "git"])
    ap.add_argument("--bin")
    ap.add_argument("--ergo-default")
    ap.add_argument("--samples", type=int, default=20)
    ap.add_argument("--burst", type=int, default=100)
    ap.add_argument("--kills", type=int, default=5)
    ap.add_argument("--gap", type=float, default=0.0, help="idle seconds before each sample")
    args = ap.parse_args()
    server_cls, bridge_cls = {
        "nats": (NatsServer, NatsBridge),
        "ergo": (ErgoServer, ErgoBridge),
        "git": (GitServer, ShippedGitBridge),
    }[args.transport]
    root = Path(tempfile.mkdtemp(prefix="next-transport-"))
    out: dict = {"transport": args.transport}
    server = server_cls(root, args)
    server.start()
    await asyncio.sleep(1)
    a, b = Host(root, "hosta"), Host(root, "hostb")
    tasks, bridges = {}, {}

    async def up(h: Host) -> None:
        br = bridge_cls(h)
        br.server = server
        await br.connect()
        bridges[h.name], tasks[h.name] = br, asyncio.create_task(br.run())

    slow = args.transport == "git"
    try:
        await up(a)
        await up(b)
        await asyncio.sleep(0.5)
        b.go_live("carol", ["eng"])  # the only subscriber anywhere

        # 1. channel, A to B, nobody subscribed on A
        lat = []
        for i in range(args.samples):
            await asyncio.sleep(args.gap)
            mid = a.send("alice", "#eng", f"sample {i} " + "x" * 600)
            lat.append(await wait_for(lambda m=mid: m in b.inbox("carol"), 40))
        got = sorted(x for x in lat if x is not None)
        out["channel_delivered"] = f"{len(got)}/{len(lat)}"
        out["latency_ms"] = {
            "median": round(statistics.median(got) * 1000), "max": round(got[-1] * 1000)
        }  # fmt: skip

        # 2. DM to a name never seen anywhere, with host B down when it is sent
        tasks["hostb"].cancel()
        mid = a.send("alice", "dave", "for when you exist")
        await asyncio.sleep(3 if slow else 0.5)
        absent = mid not in b.inbox("dave")
        await up(b)
        out["offline_dm_delivered"] = (
            absent and await wait_for(lambda: mid in b.inbox("dave"), 40) is not None
        )

        # 3. a parked session wakes: the real dispatch-wait, no transport knowledge
        cfg = root / "wait.toml"
        cfg.write_text(f'dispatch_dir = "{b.dir}"\nnotify_on = "direct"\nread_within = 0\n')
        env = {**os.environ, "MCP_DISPATCH_CONFIG": str(cfg), "MCP_DISPATCH_AGENT_ID": "erin",
               "MCP_DISPATCH_STATE_DIR": str(root / "waitstate"), "HOME": str(root)}  # fmt: skip
        b.go_live("erin", [])
        p = subprocess.Popen([sys.executable, str(ROOT / "bin/dispatch-wait")], env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)  # fmt: skip
        await asyncio.sleep(1.5)
        a.send("alice", "erin", "wake up")
        took = await wait_for(lambda: p.poll() is not None, 40)
        out["wake_ms"] = took and round(took * 1000)
        if took is None:
            p.kill()

        # 4. kill the server while a burst is going out; bring it back 1.5 s later
        burst, waiting = [], []
        for k in range(args.kills):
            for i in range(args.burst):
                burst.append(a.send("alice", "#eng", f"burst {k}.{i}"))
            # git syncs every 2 s, so it is killed before it has pushed anything.
            await asyncio.sleep(0 if slow else 0.02 + 0.045 * k)
            server.kill()
            waiting.append(len(list((a.dir / dfs.OUTBOX).glob("*.json"))))
            await asyncio.sleep(8 if slow else 1.5)
            server.start()
            await wait_for(lambda: set(burst) <= set(b.inbox("carol")), 40)
        await asyncio.sleep(1)
        inbox = b.inbox("carol")
        out["server_killed"] = {
            "times": args.kills,
            "sent": len(burst),
            "unsent_on_sender_disk_at_each_kill": waiting,
            "lost": len(set(burst) - set(inbox)),
            "duplicates_in_inbox": len(inbox) - len(set(inbox)),
            "repeats_dropped_by_bridge": bridges["hostb"].redelivered,
        }

        # 5. two hosts race for each of 50 tasks
        if args.transport != "ergo":  # IRC has nothing to build one on
            wins = [
                sum(await asyncio.gather(bridges["hosta"].claim(f"t{i}", "a"),
                                         bridges["hostb"].claim(f"t{i}", "b")))
                for i in range(50)
            ]  # fmt: skip
            out["claims_with_exactly_one_winner"] = f"{wins.count(1)}/50"
        if args.transport == "ergo":
            out["dm_to_unregistered_nick"] = await ergo_plain_dm(server, "nobody-yet")
            out["dm_to_registered_offline_nick"] = await ergo_plain_dm(server, "frank", True)
        print(json.dumps(out, indent=2))
    finally:
        for t in tasks.values():
            t.cancel()
        if args.transport != "git":
            server.kill()
        shutil.rmtree(root, ignore_errors=True)


async def ergo_plain_dm(server: ErgoServer, nick: str, register: bool = False) -> str:
    """What Ergo itself does with a DM to an offline name, with no bridge in between."""
    if register:
        c = Irc()
        await c.open(server.sock, nick)
        c.put("PRIVMSG NickServ :REGISTER hunter2hunter2")
        await c.until(lambda cmd, p: cmd in ("900", "NOTICE") and "account" in p[-1].lower())
        c.w.close()
        await asyncio.sleep(0.3)
    s = Irc()
    await s.open(server.sock, "sender")
    s.put(f"PRIVMSG {nick} :hello later")
    _, cmd, params = await s.until(lambda cmd, p: cmd in ("401", "PRIVMSG"))
    if cmd == "401":
        return f"401 {params[-1]}"
    c = Irc()
    await c.open(server.sock, nick, sasl="hunter2hunter2")
    c.put("CHATHISTORY LATEST sender * 10")
    try:
        await c.until(lambda cmd, p: cmd == "PRIVMSG" and "hello later" in p[-1])
        return "stored, read back after login"
    except TimeoutError:
        return "accepted, not found after login"


if __name__ == "__main__":
    asyncio.run(main())
