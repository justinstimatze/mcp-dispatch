// loader.go — Load, without re-reading what has not changed.
//
// A poller calls Load every interval for as long as it runs. Load reads every
// message file in every inbox and every line of every git lane, so its cost
// grows with everything on the relay, however little changed since the last
// poll. On a relay of ~5.5k inbox files and 20MB of lanes one Load took 650ms
// to 1.1s (BenchmarkLoadRealRelay).
//
// Loader keeps what it parsed and re-reads only what moved:
//
//   - an inbox directory is re-listed only when its mtime changes. Every writer
//     on the relay (dispatch_fs.atomic_write, atomicWrite here) creates a temp
//     file and renames it into place, and a rename into a directory updates the
//     directory's mtime, so a new message, a state flip and an ack-delete all
//     show up there;
//   - a git lane is re-parsed only when its size or mtime changes. Lanes are
//     append-only, but the parse is cheap next to the read, so a changed lane is
//     simply read again in full;
//
// The mtime is taken before the directory is read, so a write that lands during
// the read leaves a newer mtime behind and is picked up on the next poll. That
// holds only if the write's mtime differs from the one taken, and filesystems
// stamp mtimes from a coarse clock (ext4: one jiffy), so a rename in the same
// tick as the stat would be missed for good. An entry whose mtime is within
// racyWindow of the scan is therefore not trusted next time, the same rule git
// applies to its index ("racy git").
package relay

import (
	"os"
	"path/filepath"
	"sync"
	"time"
)

// racyWindow is how close to a scan an mtime may be before the scan's result is
// re-checked on the next one. Two seconds is far longer than a jiffy, and the
// cost is one extra read of a directory written in the last two seconds.
const racyWindow = 2 * time.Second

// cached is one parsed inbox directory or lane file, with what it was parsed at.
// Size is compared too: free for a lane, and harmless for a directory.
type cached struct {
	size     int64
	mtime    time.Time
	racy     bool
	messages []Message
}

// Loader caches what Load parsed between calls. Safe for concurrent use; a TUI
// issues loads from goroutines and two may overlap when a poll runs long.
type Loader struct {
	mu      sync.Mutex
	inboxes map[string]cached // inbox dir path → its parsed messages
	lanes   map[string]cached // lane file path → its parsed messages
	now     time.Time         // when the current Load started
	changed bool              // this Load re-read or dropped something
	merged  []Message         // the last merge, reused while nothing changed
	mergeOf [2]string         // the relay and repo that merge was of
}

func NewLoader() *Loader {
	return &Loader{inboxes: map[string]cached{}, lanes: map[string]cached{}}
}

// Load returns the same Snapshot the package-level Load would.
func (l *Loader) Load(relay, repo string, readGit bool) Snapshot {
	if !readGit {
		repo = ""
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	l.now = time.Now()
	l.changed = false
	dirs := l.refreshAll(l.inboxes, inboxDirs(relay), readInboxDir)
	lanes := l.refreshAll(l.lanes, laneFilesIn(repo), readLane)
	// Merging re-sorts every message on the relay, which is most of what a poll
	// costs once the reads are cached, so a poll that read nothing new reuses the
	// last one. Callers must treat Messages as read-only; both do.
	if key := [2]string{relay, repo}; l.mergeStale(key) {
		l.merged = mergeMessages(gather(l.inboxes, dirs), gather(l.lanes, lanes))
		l.mergeOf = key
	}
	return Snapshot{
		Relay:    relay,
		RepoDir:  repo,
		Messages: l.merged,
		Agents:   roster(relay, repo),
	}
}

// refreshAll brings cache up to date with paths, re-reading only the entries
// that changed, and drops entries for paths that are gone. Returns the paths
// it holds, in order.
func (l *Loader) refreshAll(cache map[string]cached, paths []string, read func(string) []Message) []string {
	live := make(map[string]bool, len(paths))
	out := make([]string, 0, len(paths))
	for _, p := range paths {
		if !l.refresh(cache, p, read) {
			continue
		}
		live[p] = true
		out = append(out, p)
	}
	l.prune(cache, live)
	return out
}

func (l *Loader) prune(cache map[string]cached, live map[string]bool) {
	for p := range cache {
		if !live[p] {
			delete(cache, p)
			l.changed = true
		}
	}
}

func (l *Loader) mergeStale(key [2]string) bool {
	return l.changed || l.merged == nil || l.mergeOf != key
}

// refresh re-reads one path if its size or mtime moved, or if the last read
// was too close to a write to trust. Reports whether the path still exists.
func (l *Loader) refresh(cache map[string]cached, path string, read func(string) []Message) bool {
	fi, err := os.Stat(path)
	if err != nil {
		return false
	}
	if c, ok := cache[path]; ok && c.matches(fi) {
		return true
	}
	l.changed = true
	cache[path] = cached{
		size: fi.Size(), mtime: fi.ModTime(),
		racy:     l.now.Sub(fi.ModTime()) < racyWindow,
		messages: read(path),
	}
	return true
}

func (c cached) matches(fi os.FileInfo) bool {
	return !c.racy && c.size == fi.Size() && c.mtime.Equal(fi.ModTime())
}

func gather(cache map[string]cached, paths []string) []Message {
	var out []Message
	for _, p := range paths {
		out = append(out, cache[p].messages...)
	}
	return out
}

// inboxDirs lists the relay's inbox directories: every non-dot subdirectory.
func inboxDirs(relay string) []string {
	entries, err := os.ReadDir(relay)
	if err != nil {
		return nil
	}
	var out []string
	for _, e := range entries {
		if e.IsDir() && !isDotName(e.Name()) {
			out = append(out, filepath.Join(relay, e.Name()))
		}
	}
	return out
}

// laneFilesIn is laneFiles, or nothing when git reading is off.
func laneFilesIn(repo string) []string {
	if repo == "" {
		return nil
	}
	return laneFiles(repo)
}
