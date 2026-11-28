package main

import (
	"fmt"
	"testing"
	"time"

	"github.com/justinstimatze/mcp-dispatch/tui/relay"
)

func inTranscript(h *hub, id string) bool {
	for _, m := range h.recent(maxTranscript) {
		if m.ID == id {
			return true
		}
	}
	return false
}

// With nobody connected the poller does nothing, and the first client to
// register still gets what arrived meanwhile, as history in its JOIN replay.
func TestIdleHubSkipsPollsAndCatchesUpOnRegister(t *testing.T) {
	h := startGateway(t)
	time.Sleep(60 * time.Millisecond) // let the startup pass finish
	writeRelayMessage(t, h.relayDir, "bob", relay.Message{
		ID: "msg-idle", From: "alice-123", To: "bob", Content: "while nobody watched",
		Timestamp: nowStamp(), Priority: "normal", State: "pending",
	})
	time.Sleep(200 * time.Millisecond) // ten poll intervals
	if inTranscript(h.hub, "msg-idle") {
		t.Fatal("the hub polled with no client connected")
	}

	c := h.dial(t)
	c.login(h.token, "justin")
	c.expect("while nobody watched")
}

func TestMergeByTimeKeepsOrderAndIsStable(t *testing.T) {
	mk := func(id string, ms int64) relay.Message { return relay.Message{ID: id, SortMS: ms} }
	a := []relay.Message{mk("a1", 1), mk("a3", 3), mk("a5", 5)}
	b := []relay.Message{mk("b3", 3), mk("b4", 4), mk("b9", 9)}
	got := mergeByTime(a, b)
	want := []string{"a1", "a3", "b3", "b4", "a5", "b9"}
	for i, m := range got {
		if m.ID != want[i] {
			t.Fatalf("merge = %v, want %v", got, want)
		}
	}
}

func TestSeenIsBoundedByWhatIsOnDisk(t *testing.T) {
	h := newHub(t.TempDir(), "", false, time.Hour, 50)
	for i := range 5000 {
		h.seen[fmt.Sprintf("gone-%d", i)] = true
	}
	h.pruneSeen([]relay.Message{{ID: "still-here"}})
	if len(h.seen) != 1 || !h.seen["still-here"] {
		t.Fatalf("seen kept %d ids", len(h.seen))
	}
}
