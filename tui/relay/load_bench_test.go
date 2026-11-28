package relay

import (
	"os"
	"testing"
)

// BenchmarkLoadRealRelay measures one poll against a real relay directory, the
// cost a gateway pays every interval. Skipped unless MCP_DISPATCH_BENCH_RELAY
// names one: a fixture small enough to commit is too small to show the cost.
func BenchmarkLoadRealRelay(b *testing.B) {
	dir := os.Getenv("MCP_DISPATCH_BENCH_RELAY")
	if dir == "" {
		b.Skip("set MCP_DISPATCH_BENCH_RELAY to a relay directory")
	}
	repo := os.Getenv("MCP_DISPATCH_BENCH_REPO")
	b.Run("Load", func(b *testing.B) {
		for b.Loop() {
			Load(dir, repo, repo != "")
		}
	})
	b.Run("Loader", func(b *testing.B) {
		l := NewLoader()
		l.Load(dir, repo, repo != "")
		for b.Loop() {
			l.Load(dir, repo, repo != "")
		}
	})
}
