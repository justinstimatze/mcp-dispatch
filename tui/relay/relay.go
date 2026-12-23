// Package relay is the Go view of the dispatch relay, with no UI dependency.
//
// Everything here is pure disk work so it can be unit-tested without a terminal
// or a listener: resolve the relay + git-bus paths (env → config → default,
// matching the Python tools), scan local inboxes and the git lanes into a merged
// deduped message list, read presence/roster to know who is reachable, and write
// a message the same way a session would.
//
// It is shared by both Go binaries — dispatch-tui (a client) and dispatch-ircd
// (a gateway) — so the on-disk contract is implemented exactly once.
package relay

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/BurntSushi/toml"
)

// idRe matches a safe single path segment, mirroring dispatch_fs.ID_RE. An id or
// channel becomes a directory under the relay, so it must never contain
// separators or traversal — the write path validates against this.
var idRe = regexp.MustCompile(`^[a-z0-9][a-z0-9_-]{0,63}$`)

func ValidID(s string) bool { return idRe.MatchString(s) }

// pidSuffixRe strips the trailing "-<pid>" the launcher appends per session.
var pidSuffixRe = regexp.MustCompile(`-[0-9]+$`)

// project maps an agent id to its stable project identity by dropping the
// trailing "-<pid>". Sessions churn pids on every restart, so the pid is an
// ephemeral connection while the project is the persistent "nick" — grouping by
// project is what makes a live session show the conversation its past sessions
// had. Channels ("#x") and "all" pass through unchanged.
func Project(id string) string {
	if id == "" || id == "all" || strings.HasPrefix(id, "#") {
		return id
	}
	return pidSuffixRe.ReplaceAllString(id, "")
}

// Message is one dispatch message, from a local inbox file or a git bus lane.
type Message struct {
	ID        string `json:"id"`
	From      string `json:"from"`
	To        string `json:"to"` // recipient id, "all", or "#channel"
	Timestamp string `json:"timestamp"`
	Priority  string `json:"priority"`
	Content   string `json:"content"`
	ThreadID  string `json:"thread_id"`
	MustRead  bool   `json:"must_read"`
	State     string `json:"state"`
	Via       string `json:"_via"` // "git" when it arrived over the bus
	SortMS    int64  `json:"-"`    // chronological order key (not serialized)
}

// Remote reports whether the message arrived from another host over git.
func (m Message) Remote() bool { return m.Via == "git" }

// Agent is a participant on the relay: a live-local session, or a cross-host
// agent known only through the git roster.
type Agent struct {
	ID       string
	Live     bool // holds its presence flock right now (local session)
	Remote   bool // known via the .remote git roster (reachable, maybe offline)
	Channels []string
}

// Snapshot is one read of the whole relay: the merged feed plus the roster.
type Snapshot struct {
	Relay    string
	RepoDir  string
	Messages []Message
	Agents   []Agent
}

// ---------------------------------------------------------------------------
// Path resolution (env → config → default), mirroring the Python tools.
// ---------------------------------------------------------------------------

type Config struct {
	DispatchDir string `toml:"dispatch_dir"`
	Dispatch    struct {
		DispatchDir string `toml:"dispatch_dir"`
	} `toml:"dispatch"`
	Git struct {
		RepoDir string `toml:"repo_dir"`
	} `toml:"git"`
}

func ExpandUser(p string) string {
	if p == "~" || strings.HasPrefix(p, "~/") {
		if home, err := os.UserHomeDir(); err == nil {
			return filepath.Join(home, strings.TrimPrefix(p, "~"))
		}
	}
	return p
}

func LoadConfig() Config {
	path := os.Getenv("MCP_DISPATCH_CONFIG")
	if path == "" {
		path = ExpandUser("~/.config/mcp-dispatch/config.toml")
	}
	var cfg Config
	if _, err := toml.DecodeFile(path, &cfg); err != nil {
		return Config{} // absent/unreadable → empty, callers fall back
	}
	return cfg
}

// RelayDir resolves the dispatch dir: env override, then config (top-level key
// winning over the [dispatch] table), then the default.
func RelayDir(cfg Config) string {
	if v := os.Getenv("MCP_DISPATCH_DIR"); v != "" {
		return ExpandUser(v)
	}
	if v := os.Getenv("DISPATCH_DIR"); v != "" {
		return ExpandUser(v)
	}
	if cfg.DispatchDir != "" {
		return ExpandUser(cfg.DispatchDir)
	}
	if cfg.Dispatch.DispatchDir != "" {
		return ExpandUser(cfg.Dispatch.DispatchDir)
	}
	return ExpandUser("~/.config/mcp-dispatch/messages")
}

// GitRepoDir resolves the git-bus clone if cross-host comms are configured,
// else "". Read-only: the TUI only scans lane files, never fetches.
func GitRepoDir(cfg Config) string {
	repo := os.Getenv("MCP_DISPATCH_GIT_REPO")
	if repo == "" {
		repo = cfg.Git.RepoDir
	}
	if repo == "" {
		return ""
	}
	repo = ExpandUser(repo)
	if fi, err := os.Stat(repo); err != nil || !fi.IsDir() {
		return ""
	}
	return repo
}

// ---------------------------------------------------------------------------
// Presence — a live owner holds an exclusive flock on its presence file.
// ---------------------------------------------------------------------------

// flockHeld reports whether some live process holds an exclusive flock on path.
// We probe by trying to take it non-blocking: success means nobody holds it
// (release and report not-held); EWOULDBLOCK means a live holder. Opened
// read-only so it never creates the file. Matches the Python probe exactly.
func flockHeld(path string) bool {
	f, err := os.Open(path) //nolint:gosec // path is a relay presence file we enumerate
	if err != nil {
		return false
	}
	defer f.Close()
	fd := int(f.Fd())
	if err := syscall.Flock(fd, syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		return true // couldn't take it → a live process holds it
	}
	_ = syscall.Flock(fd, syscall.LOCK_UN)
	return false
}

// ---------------------------------------------------------------------------
// Scanning
// ---------------------------------------------------------------------------

// isoToMS parses an ISO-8601 "YYYY-MM-DDTHH:MM:SSZ" timestamp to epoch millis.
func isoToMS(ts string) int64 {
	t, err := time.Parse("2006-01-02T15:04:05Z", ts)
	if err != nil {
		return 0
	}
	return t.UnixMilli()
}

// filenameMS reads the leading millisecond epoch from an inbox filename
// (e.g. "1780000000000-bob-hash.json"), falling back to the message timestamp.
func filenameMS(name string, m Message) int64 {
	if i := strings.IndexByte(name, '-'); i > 0 {
		if ms, err := strconv.ParseInt(name[:i], 10, 64); err == nil {
			return ms
		}
	}
	return isoToMS(m.Timestamp)
}

func isDotName(name string) bool { return strings.HasPrefix(name, ".") }

// scanInbox reads every message file across the relay's inbox dirs.
func scanInbox(relay string) []Message {
	var out []Message
	entries, err := os.ReadDir(relay)
	if err != nil {
		return out
	}
	for _, e := range entries {
		if !e.IsDir() || isDotName(e.Name()) {
			continue
		}
		out = append(out, readInboxDir(filepath.Join(relay, e.Name()))...)
	}
	return out
}

// readInboxDir parses every message file in one inbox directory.
func readInboxDir(inbox string) []Message {
	files, err := os.ReadDir(inbox)
	if err != nil {
		return nil
	}
	var out []Message
	for _, f := range files {
		if f.IsDir() || !strings.HasSuffix(f.Name(), ".json") {
			continue
		}
		data, err := os.ReadFile(filepath.Join(inbox, f.Name())) //nolint:gosec // enumerated relay file
		if err != nil {
			continue
		}
		var m Message
		if json.Unmarshal(data, &m) != nil {
			continue
		}
		m.SortMS = filenameMS(f.Name(), m)
		out = append(out, m)
	}
	return out
}

// laneEnvelope is the subset of the git wire envelope the TUI reads.
type laneEnvelope struct {
	Type string          `json:"type"`
	Body json.RawMessage `json:"body"`
}

// scanGit reads every message record on the git bus (all hosts' lanes). The
// envelope body IS the original message dict; non-message records (atoms, acks,
// presence) are skipped. Tags each Via="git" so the UI marks it remote.
func scanGit(repo string) []Message {
	if repo == "" {
		return nil
	}
	var out []Message
	for _, lane := range laneFiles(repo) {
		out = append(out, readLane(lane)...)
	}
	return out
}

// laneFiles lists every DM lane and channel lane in a bus clone.
func laneFiles(repo string) []string {
	var files []string
	if lanes, err := filepath.Glob(filepath.Join(repo, "lanes", "*.jsonl")); err == nil {
		files = append(files, lanes...)
	}
	if chans, err := filepath.Glob(filepath.Join(repo, "channels", "*", "*.jsonl")); err == nil {
		files = append(files, chans...)
	}
	return files
}

// readLane parses the message records in one lane file.
func readLane(lane string) []Message {
	data, err := os.ReadFile(lane) //nolint:gosec // enumerated bus lane file
	if err != nil {
		return nil
	}
	var out []Message
	for _, line := range strings.Split(string(data), "\n") {
		line = strings.TrimSpace(line)
		if line == "" {
			continue
		}
		var env laneEnvelope
		if json.Unmarshal([]byte(line), &env) != nil || env.Type != "message" {
			continue
		}
		var m Message
		if json.Unmarshal(env.Body, &m) != nil || m.ID == "" {
			continue
		}
		m.Via = "git"
		m.SortMS = isoToMS(m.Timestamp)
		out = append(out, m)
	}
	return out
}

// mergeMessages dedups inbox + git by message id (a materialized inbox copy
// wins over its lane record) and returns them in chronological order.
func mergeMessages(inbox, git []Message) []Message {
	byID := make(map[string]Message, len(inbox)+len(git))
	for _, m := range inbox {
		byID[m.ID] = m
	}
	for _, m := range git {
		if _, seen := byID[m.ID]; !seen { // lane-only → cross-host traffic for other hosts
			byID[m.ID] = m
		}
	}
	out := make([]Message, 0, len(byID))
	for _, m := range byID {
		out = append(out, m)
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].SortMS != out[j].SortMS {
			return out[i].SortMS < out[j].SortMS
		}
		return out[i].ID < out[j].ID
	})
	return out
}

type presenceFile struct {
	AgentID  string   `json:"agent_id"`
	PID      int      `json:"pid"`
	Channels []string `json:"channels"`
}

type remoteFile struct {
	AgentID string `json:"agent_id"`
}

// roster reads live-local presence and the cross-host git roster into a single
// agent list: live-local agents first (sorted), then remote-only agents. A
// remote agent that also has a live-local session is shown once, as live.
func roster(relay, repo string) []Agent {
	live := map[string]*Agent{}
	presence := filepath.Join(relay, ".presence")
	if files, err := filepath.Glob(filepath.Join(presence, "*.json")); err == nil {
		for _, pf := range files {
			data, err := os.ReadFile(pf) //nolint:gosec // enumerated presence file
			if err != nil {
				continue
			}
			var p presenceFile
			// Validate the id: it becomes a path segment in Send's fan-out, and a
			// presence file is group-writable in group_mode, so a crafted agent_id
			// (traversal, separators) must never reach filepath.Join. Mirrors the
			// server's own ID_RE guard.
			if json.Unmarshal(data, &p) != nil || !ValidID(p.AgentID) {
				continue
			}
			if !flockHeld(pf) {
				continue
			}
			live[p.AgentID] = &Agent{
				ID: p.AgentID, Live: true, Channels: p.Channels,
			}
		}
	}

	var remotes []Agent
	roster := filepath.Join(relay, ".remote")
	if files, err := filepath.Glob(filepath.Join(roster, "*.json")); err == nil {
		for _, rf := range files {
			data, err := os.ReadFile(rf) //nolint:gosec // enumerated roster file
			if err != nil {
				continue
			}
			var r remoteFile
			if json.Unmarshal(data, &r) != nil || !ValidID(r.AgentID) {
				continue
			}
			if _, isLive := live[r.AgentID]; isLive {
				continue // a live-local session shadows its own remote roster entry
			}
			remotes = append(remotes, Agent{ID: r.AgentID, Remote: true})
		}
	}

	out := make([]Agent, 0, len(live)+len(remotes))
	for _, a := range live {
		out = append(out, *a)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].ID < out[j].ID })
	sort.Slice(remotes, func(i, j int) bool { return remotes[i].ID < remotes[j].ID })
	return append(out, remotes...)
}

// ---------------------------------------------------------------------------
// Writing — send / ack, ported byte-for-byte from server._send + dispatch_fs so
// a message the TUI sends is indistinguishable from one a session sent.
// ---------------------------------------------------------------------------

func randHex8() string {
	var b [4]byte
	if _, err := rand.Read(b[:]); err != nil {
		return "00000000"
	}
	return hex.EncodeToString(b[:])
}

func nowISO() string { return time.Now().UTC().Format("2006-01-02T15:04:05Z") }

// messageFilename is dispatch_fs.message_filename: <ms>-<from>-<uuid8>.json. The
// uuid suffix keeps two same-millisecond sends from colliding.
func messageFilename(from string) string {
	return fmt.Sprintf("%d-%s-%s.json", time.Now().UnixMilli(), from, randHex8())
}

// atomicWrite is dispatch_fs.atomic_write: tmp → fsync file → rename → fsync dir,
// so a reader never sees a partial message and a crash can't lose the rename.
func atomicWrite(path string, v any) error {
	data, err := json.MarshalIndent(v, "", "  ")
	if err != nil {
		return err
	}
	tmp := strings.TrimSuffix(path, ".json") + ".tmp"
	f, err := os.OpenFile(tmp, os.O_WRONLY|os.O_CREATE|os.O_TRUNC, 0o600)
	if err != nil {
		return err
	}
	if _, err := f.Write(data); err != nil {
		f.Close()
		return err
	}
	_ = f.Sync()
	if err := f.Close(); err != nil {
		return err
	}
	if err := os.Rename(tmp, path); err != nil {
		return err
	}
	if d, err := os.Open(filepath.Dir(path)); err == nil {
		_ = d.Sync()
		_ = d.Close()
	}
	return nil
}

// outMessage is the on-disk message shape (server._send), with explicit nulls so
// the JSON matches byte-for-byte what a session writes.
type outMessage struct {
	ID        string `json:"id"`
	From      string `json:"from"`
	To        string `json:"to"`
	Timestamp string `json:"timestamp"`
	Priority  string `json:"priority"`
	Content   string `json:"content"`
	Payload   any    `json:"payload"`
	ThreadID  any    `json:"thread_id"`
	ReplyTo   any    `json:"reply_to"`
	TTL       any    `json:"ttl"`
	MustRead  bool   `json:"must_read"`
	State     string `json:"state"`
}

// resolveRecipients maps a DM target to the inboxes it should be written to,
// mirroring server._resolve_recipients exactly — both sides write the same files,
// so a disagreement here is a message delivered to a directory nobody reads.
//
//   - a live session id → itself;
//   - a nick with live sessions ("publicai", whose sessions are publicai-<pid>)
//     → all of them, because addressing the teammate must not land in whichever
//     window happens to be unwatched;
//   - another host's session id → itself, since its inbox here is the gitsync
//     daemon's pickup point and stripping the suffix would hand the message to a
//     same-named local session instead;
//   - a *dead* session id → the nick behind it, resolved again. Addressing one
//     window only means something while that window is open; writing to a spool
//     whose session exited is how a reply reaches a corpse;
//   - nothing live → the nick's own inbox, where its next session inherits it.
func resolveRecipients(target string, snap Snapshot) []string {
	var live []string
	remote := false
	for _, a := range snap.Agents {
		if !ValidID(a.ID) {
			continue
		}
		if a.ID == target {
			if a.Live {
				return []string{target} // a concrete live session addresses itself
			}
			remote = remote || a.Remote
		}
		if a.Live && Project(a.ID) == target {
			live = append(live, a.ID)
		}
	}
	if len(live) > 0 {
		sort.Strings(live)
		return live
	}
	nick := Project(target)
	if remote || nick == target {
		return []string{target}
	}
	for _, a := range snap.Agents {
		if a.Live && ValidID(a.ID) && Project(a.ID) == nick {
			live = append(live, a.ID)
		}
	}
	if len(live) > 0 {
		sort.Strings(live)
		return live
	}
	return []string{nick}
}

// Send delivers a message from `from` to `target` (an agent id, "#channel", or
// "all"), replicating server._send's fan-out from the current snapshot: "all" →
// every live agent, "#chan" → its live subscribers, both excluding the sender.
// A DM to a remote-only nick is written to its local inbox and the gitsync
// daemon bridges it. Returns the number of inboxes written.
func Send(relay, from, target, content string, snap Snapshot, priority string) (int, error) {
	if !ValidID(from) {
		return 0, fmt.Errorf("invalid nick %q", from)
	}
	var targets []string
	switch {
	case target == "all":
		for _, a := range snap.Agents {
			if a.Live && a.ID != from && ValidID(a.ID) {
				targets = append(targets, a.ID)
			}
		}
	case strings.HasPrefix(target, "#"):
		ch := target[1:]
		if !ValidID(ch) {
			return 0, fmt.Errorf("invalid channel %q", target)
		}
		for _, a := range snap.Agents {
			if a.Live && a.ID != from && ValidID(a.ID) && contains(a.Channels, ch) {
				targets = append(targets, a.ID)
			}
		}
	default:
		if !ValidID(target) {
			return 0, fmt.Errorf("invalid target %q", target)
		}
		targets = resolveRecipients(target, snap)
	}
	if priority == "" {
		priority = "normal"
	}
	msg := outMessage{
		ID: "msg-" + randHex8(), From: from, To: target, Timestamp: nowISO(),
		Priority: priority, Content: content, State: "pending",
	}
	for _, t := range targets {
		dir := filepath.Join(relay, t)
		if err := os.MkdirAll(dir, 0o700); err != nil {
			return 0, err
		}
		if err := atomicWrite(filepath.Join(dir, messageFilename(from)), msg); err != nil {
			return 0, err
		}
	}
	// Mirrors dispatch_fs.send_message: a channel post also goes to the git
	// bridge's outbox, or one with no subscriber here would never leave the host.
	// The bridge makes the directory; without one there is nothing to queue for.
	if strings.HasPrefix(target, "#") {
		outbox := filepath.Join(relay, ".outbox")
		if fi, err := os.Stat(outbox); err == nil && fi.IsDir() {
			if err := atomicWrite(filepath.Join(outbox, messageFilename(from)), msg); err != nil {
				return len(targets), err
			}
		}
	}
	return len(targets), nil
}

// LoadInbox reads one agent's own inbox, oldest first. Unlike Load, which
// merges the whole relay into a transcript, this is the "what is waiting for
// *me*" view — the thing you need before acking anything selectively.
func LoadInbox(relay, nick string) ([]Message, error) {
	if !ValidID(nick) {
		return nil, fmt.Errorf("invalid nick %q", nick)
	}
	files, err := filepath.Glob(filepath.Join(relay, nick, "*.json"))
	if err != nil {
		return nil, err
	}
	var out []Message
	for _, f := range files {
		data, err := os.ReadFile(f) //nolint:gosec // enumerated own-inbox file
		if err != nil {
			continue
		}
		var m Message
		if json.Unmarshal(data, &m) != nil || m.ID == "" {
			continue
		}
		m.SortMS = filenameMS(filepath.Base(f), m)
		out = append(out, m)
	}
	sort.SliceStable(out, func(i, j int) bool { return out[i].SortMS < out[j].SortMS })
	return out, nil
}

// AckMessages marks the named messages in `nick`'s inbox read. Returns how many
// it actually flipped, and the ids it could not find — a caller that asked for a
// specific message deserves to be told when it wasn't there, rather than
// getting a count that silently means "none of the ones you named".
func AckMessages(relay, nick string, ids []string) (int, []string, error) {
	if !ValidID(nick) {
		return 0, nil, fmt.Errorf("invalid nick %q", nick)
	}
	want := make(map[string]bool, len(ids))
	for _, id := range ids {
		want[id] = true
	}
	files, err := filepath.Glob(filepath.Join(relay, nick, "*.json"))
	if err != nil {
		return 0, nil, err
	}
	n := 0
	for _, f := range files {
		data, err := os.ReadFile(f) //nolint:gosec // enumerated own-inbox file
		if err != nil {
			continue
		}
		var m map[string]any
		if json.Unmarshal(data, &m) != nil {
			continue
		}
		id, _ := m["id"].(string)
		if !want[id] {
			continue
		}
		delete(want, id)
		if s, ok := m["state"].(string); ok && s != "" && s != "pending" {
			continue // already read; found, but nothing to flip
		}
		m["state"] = "read"
		m["read_at"] = nowISO()
		if atomicWrite(f, m) == nil {
			n++
		}
	}
	missing := make([]string, 0, len(want))
	for id := range want {
		missing = append(missing, id)
	}
	sort.Strings(missing)
	return n, missing, nil
}

// AckInbox marks every pending message in `nick`'s inbox read (state=read +
// read_at), mirroring server.ack. Only the console's OWN inbox — no session owns
// it, so this can't race another writer. Returns the number acked.
func AckInbox(relay, nick string) (int, error) {
	if !ValidID(nick) {
		return 0, fmt.Errorf("invalid nick %q", nick)
	}
	files, err := filepath.Glob(filepath.Join(relay, nick, "*.json"))
	if err != nil {
		return 0, err
	}
	n := 0
	for _, f := range files {
		data, err := os.ReadFile(f) //nolint:gosec // enumerated own-inbox file
		if err != nil {
			continue
		}
		var m map[string]any
		if json.Unmarshal(data, &m) != nil {
			continue
		}
		if s, ok := m["state"].(string); ok && s != "" && s != "pending" {
			continue
		}
		m["state"] = "read"
		m["read_at"] = nowISO()
		if atomicWrite(f, m) == nil {
			n++
		}
	}
	return n, nil
}

func contains(xs []string, v string) bool {
	for _, x := range xs {
		if x == v {
			return true
		}
	}
	return false
}

// Load reads one full snapshot of the relay: the messages currently on disk
// (inbox + git lanes) plus the live/remote presence roster. readGit=false
// restricts it to local inboxes. The caller accumulates Messages into a
// transcript across snapshots — the relay is an ephemeral queue (acked mail is
// cleaned), so a snapshot alone would keep losing the conversation.
func Load(relay, repo string, readGit bool) Snapshot {
	if !readGit {
		repo = ""
	}
	return Snapshot{
		Relay:    relay,
		RepoDir:  repo,
		Messages: mergeMessages(scanInbox(relay), scanGit(repo)),
		Agents:   roster(relay, repo),
	}
}
