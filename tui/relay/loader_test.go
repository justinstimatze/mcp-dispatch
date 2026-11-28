package relay

import (
	"os"
	"path/filepath"
	"reflect"
	"testing"
	"time"
)

func ids(ms []Message) []string {
	out := make([]string, len(ms))
	for i, m := range ms {
		out[i] = m.ID + "/" + m.State
	}
	return out
}

// backdate sets a path's mtime well outside racyWindow, so the loader trusts it.
func backdate(t *testing.T, path string, at time.Time) {
	t.Helper()
	if err := os.Chtimes(path, at, at); err != nil {
		t.Fatal(err)
	}
}

func fixture(t *testing.T) (relay, repo string) {
	t.Helper()
	relay, repo = t.TempDir(), t.TempDir()
	writeInbox(t, relay, "alice", "1000-bob-a.json", map[string]any{"id": "m1", "state": "pending"})
	writeInbox(t, relay, "carol-12", "2000-bob-b.json", map[string]any{"id": "m2", "state": "read"})
	lane := filepath.Join(repo, "lanes", "bob.jsonl")
	if err := os.MkdirAll(filepath.Dir(lane), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(lane, []byte(laneLine("g1", "bob", "alice", "hi")+"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	return relay, repo
}

func TestLoaderMatchesLoad(t *testing.T) {
	relay, repo := fixture(t)
	l := NewLoader()
	for range 2 { // the second pass is served from the cache
		got, want := l.Load(relay, repo, true), Load(relay, repo, true)
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("Loader.Load = %v, Load = %v", ids(got.Messages), ids(want.Messages))
		}
	}
}

func TestLoaderSeesEveryKindOfChange(t *testing.T) {
	relay, repo := fixture(t)
	l := NewLoader()
	l.Load(relay, repo, true)

	writeInbox(t, relay, "alice", "3000-bob-c.json", map[string]any{"id": "m3", "state": "pending"}) // new message
	writeInbox(t, relay, "alice", "1000-bob-a.json", map[string]any{"id": "m1", "state": "read"})    // state flip
	if err := os.RemoveAll(filepath.Join(relay, "carol-12")); err != nil {                           // swept inbox
		t.Fatal(err)
	}
	f, _ := os.OpenFile(filepath.Join(repo, "lanes", "bob.jsonl"), os.O_APPEND|os.O_WRONLY, 0)
	_, _ = f.WriteString(laneLine("g2", "bob", "alice", "again") + "\n") // lane append
	f.Close()

	got := ids(l.Load(relay, repo, true).Messages)
	want := ids(Load(relay, repo, true).Messages)
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("after changes Loader = %v, Load = %v", got, want)
	}
}

func TestLoaderTrustsAnUnchangedOldDirectory(t *testing.T) {
	relay, repo := fixture(t)
	old := time.Now().Add(-time.Hour)
	inbox := filepath.Join(relay, "alice")
	backdate(t, inbox, old)
	l := NewLoader()
	l.Load(relay, repo, false)

	// Change a file behind the loader's back without touching the directory: no
	// writer on the relay does this, so a stale result can only come from the cache.
	writeInbox(t, relay, "alice", "1000-bob-a.json", map[string]any{"id": "m1", "state": "read"})
	backdate(t, inbox, old)
	for _, m := range l.Load(relay, repo, false).Messages {
		if m.ID == "m1" && m.State != "pending" {
			t.Fatal("an unchanged directory was re-read")
		}
	}
}

func TestLoaderRechecksADirectoryWrittenDuringTheScan(t *testing.T) {
	relay, repo := fixture(t)
	inbox := filepath.Join(relay, "alice")
	l := NewLoader()
	l.Load(relay, repo, false)
	fi, _ := os.Stat(inbox)

	// A rename in the same clock tick as the stat leaves the mtime unchanged.
	writeInbox(t, relay, "alice", "3000-bob-c.json", map[string]any{"id": "m3", "state": "pending"})
	backdate(t, inbox, fi.ModTime())
	for _, m := range l.Load(relay, repo, false).Messages {
		if m.ID == "m3" {
			return
		}
	}
	t.Fatal("a write within racyWindow of the scan was missed")
}
