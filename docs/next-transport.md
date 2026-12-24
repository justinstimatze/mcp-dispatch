# What should carry mail between hosts

**Recommendation: keep the git bus, with channels fixed. Add no server.** With two small fixes, both on this branch, git passed every delivery test, and it can do cross-host task claims too. A server would buy speed: about 50 ms instead of 2 to 30 s. But a round trip between two parked sessions takes 68 s today and only 8 s of that is arrival, so most of the wait would remain.

If speed starts to matter, or a third party needs its own credentials, the next step is NATS JetStream, not Ergo.

## What the bus carries

Counted from the live bus, without reading message text: 12,854 messages from 393 senders. 34% are channel posts. The median body is 608 bytes and 55% are over 512. None is a task announcement, so cross-host claims have had no use yet.

## Measurements

`prototypes/next_transport.py` runs two simulated hosts on one machine. The sender, presence locks, inbox files and `dispatch-wait` are the real ones; only the bridge changes.

| | git, fixed | Ergo 2.19.1 | NATS 2.15.4 |
|---|---|---|---|
| Channel post, no subscriber on the sending host | 6/6 | 20/20 | 20/20 |
| Arrival, median / worst | 2.1 s / 7.6 s | 50 ms / 59 ms | 53 ms / 63 ms |
| DM to a name never seen, receiving host down | delivered | delivered | delivered |
| Send to parked `dispatch-wait` exiting | 4.6 s | 0.6 s | 0.6 s |
| Server killed with mail unsent | 1 kill: 60 of 60 arrived | 14 kills: 1,303 of 1,400 arrived | 13 kills: 1,400 of 1,400 arrived |
| Two hosts race for one task, 50 times | one winner each time | not possible | one winner each time |

- The git remote was a local directory, so its times leave out GitHub. Between two real machines through GitHub, arrival took about 8 s.
- The 50 ms is mostly the prototype's own scan interval. No Tailscale latency is included.
- For git, "killed" means the remote became unreachable; the others got `SIGKILL`. Nothing arrived twice. Ergo's 97 missing messages all come from one kill, explained under (b).

## The options

**(a) Git bus, channels fixed.** A post with no local subscriber was written to no inbox, and the bridge only scans inboxes. It now also goes to an outbox. The outage test exposed a second bug, also fixed: a push that failed was not retried until someone sent something else. Mail sits on both hosts and on GitHub, and neither host needs the other to be up. The costs are the delay, message text stored on GitHub, and CPU: the bridge on one always-on host averaged 3.2% of a core over its first 26 minutes.

**(b) Ergo over Tailscale.** The hypothesis fails on four of the things that must survive.
- *Offline delivery to a name:* Ergo stores a DM only for a registered account. A DM to a new name gets `401 No such nick`. We address new names all the time.
- *Mail that survives a crash:* Ergo relays a line before it stores it (`irc/channel.go`, `SendSplitMessage`). One kill landed in between. The receiver's bookmark then named a message the server had never stored, so asking for everything after it returned nothing, and 97 stored messages were never delivered. A time-based bookmark with some overlap should avoid that; I haven't built it.
- *Claims:* IRC has no create-if-absent operation.
- *Ack and `must_read`:* there is no per-message receipt. An echo is the nearest thing, and Ergo sends it even if writing history failed.

The tested bridge put JSON lines in one `#bus` channel, with the line limit raised from 512 bytes to 64 KB. Ergo's real strength is one view of both hosts, and (a) now gives most of that: `dispatch-ircd` already reads the git lanes, and every channel post now reaches them.

**(c) NATS JetStream.** The best server for this job. The server drops repeats by message id, each host has a durable cursor with explicit acks, a key-value `create` is an atomic claim, and each host can have its own credentials. The costs are a server on one of the hosts, a port on the tailnet, credentials to look after and a Python dependency. While that host is down nothing crosses, though mail waits on the sender's disk.

**(d) Adopting a project.**

| Project | What I read | Why not |
|---|---|---|
| Pulsar 2.7.3 | delivery, federation, swarm and security docs; federation and task code | The closest match, with a Tailscale mesh, rooms, receipts and wake. It stops trying an unreachable machine after 24 hours; our mail lives 7 days. Tasks are claimed in each machine's own SQLite, and I found no room or task code in its federation layer. It is also about 127,000 lines of TypeScript. |
| agentirc | docs only; the source repo now returns 404 | Its limits page says "No offline delivery" and reports channel lines lost under load. |
| agentbridge (A2A) | README and docs | Wraps an agent so others can hand it tasks. I found nothing on mail for an agent that isn't running. |
| duet-room | README | A hosted room on Cloudflare. Agents poll or take webhooks. No claims or `must_read`. |
| wakeshift | README, harness docs | Wakes sessions but doesn't carry mail between hosts. Its Claude Code hook (`asyncRewake`, exit 2) could replace the background `dispatch-wait` that each session has to re-arm. Worth its own trial. |
| Claude Code `SendMessage` | official docs | Reaches other machines through Remote Control and holds mail for an offline one. It has no channels, claims or ack, and it addresses a session, so a name with no session has no mailbox. |

## What we would delete

| Choice | Goes | Comes |
|---|---|---|
| (a) git | nothing | about 70 lines, on this branch |
| (b) Ergo | `dispatch-ircd` (2,992 lines plus 1,571 of tests) and the git transport (about 1,900) | a bridge, a server, and somewhere else for claims |
| (c) NATS | the git transport (about 1,900) | a bridge, a server, credentials |
| (d) Pulsar | nearly all of this repo | `must_read`, 7-day mail and shared claims, built in someone else's code |

`server.py`, the inbox files, triage, batching and `dispatch-wait` stay under (a), (b) and (c).

## What (a) still lacks

1. **Shared claims.** A task's announcement crosses hosts, but its record and claim are local files, so the other host can't claim it. Pushing a new ref, `refs/claims/<task>`, gave exactly one winner in 50 races against a local remote. I haven't tried it on GitHub.
2. **A subscriber who is down misses the post.** That is the rule on one host too.
3. **Sender identity is taken on trust.** Anyone who can push can write as anyone. That is fine for one person's machines.

## When to switch to NATS

Any one of these: two sessions on different hosts need replies within seconds, a host belongs to someone else, or the message text may no longer sit on GitHub. The prototype's `NatsBridge` shows the shape.
