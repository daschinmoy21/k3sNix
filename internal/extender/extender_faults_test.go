package extender

import (
	"bytes"
	"math"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// Agents that answer 200 with a reply the extender must not trust: each
// scores 0 and only the unusable ones count as agent errors.
func TestPrioritizeBadAgentRepliesScoreZero(t *testing.T) {
	cat := catalogDir(t)
	warm := startAgent(t, cat,
		"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-web", "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-lib", "cccccccccccccccccccccccccccccccc-libc")

	reply := func(body []byte) string {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			w.Write(body)
		}))
		t.Cleanup(srv.Close)
		return strings.TrimPrefix(srv.URL, "http://")
	}
	// Over maxAgentReplyBytes, so the decoder sees a truncated document.
	huge := append([]byte(`{"bytes":0,"total_bytes":1000,"pad":"`), bytes.Repeat([]byte("x"), maxAgentReplyBytes)...)
	huge = append(huge, `"}`...)

	errorsWant := 0
	bad := map[string]string{}
	for name, tc := range map[string]struct {
		body  string
		isErr bool
	}{
		"malformed JSON":        {`{"bytes":`, true},
		"not JSON":              {`<html>oops</html>`, true},
		"negative bytes":        {`{"bytes":-5,"total_bytes":1000}`, true},
		"string bytes":          {`{"bytes":"0","total_bytes":1000}`, true},
		"empty body":            {``, true},
		"missing above total":   {`{"bytes":2000,"total_bytes":1000}`, false},
		"zero total":            {`{"bytes":0,"total_bytes":0}`, false},
		"empty object":          {`{}`, false},
		"oversized (truncated)": {string(huge), true},
	} {
		bad[name] = reply([]byte(tc.body))
		if tc.isErr {
			errorsWant++
		}
	}

	s, _ := newExtender(t, cat)
	names := []string{warm}
	for _, addr := range bad {
		names = append(names, addr)
	}
	got := prioritize(t, s, Args{Pod: podJSON(map[string]string{RootAnnotation: root}), NodeNames: &names})
	if got[warm] != 10 {
		t.Errorf("warm score %d, want 10", got[warm])
	}
	for name, addr := range bad {
		if got[addr] != 0 {
			t.Errorf("%s: score %d, want 0", name, got[addr])
		}
		if got[addr] < 0 || got[addr] > MaxScore {
			t.Errorf("%s: score %d outside [0, %d]", name, got[addr], MaxScore)
		}
	}
	rec := httptest.NewRecorder()
	s.Handler().ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/metrics", nil))
	want := "k3snix_extender_agent_errors_total " + itoa(errorsWant) + "\n"
	if !strings.Contains(rec.Body.String(), want) {
		t.Errorf("metrics want %q:\n%s", want, rec.Body)
	}
}

// Every score the extender can return stays within the extender API range.
func TestScoreStaysInRange(t *testing.T) {
	for _, total := range []uint64{0, 1, 7, 1000, 1 << 40, ^uint64(0)} {
		for _, missing := range []uint64{0, 1, total / 3, total / 2, total, total + 1, ^uint64(0)} {
			for _, scale := range []uint64{0, 1, DefaultScaleBytes, ^uint64(0)} {
				for _, factor := range []float64{0, 0.5, 1, 1.5, -1, math.NaN()} {
					if s := Score(missing, total, scale, factor); s < 0 || s > MaxScore {
						t.Errorf("Score(%d, %d, %d, %v) = %d, outside [0, %d]", missing, total, scale, factor, s, MaxScore)
					}
				}
			}
		}
	}
}

// A pod's annotation that is not a store path, or is empty, must leave the
// pod to default scoring rather than fail the scheduling cycle.
func TestPrioritizeOddRootAnnotations(t *testing.T) {
	cat := catalogDir(t)
	warm := startAgent(t, cat, "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-web")
	s, _ := newExtender(t, cat)
	names := []string{warm}
	for _, v := range []string{"", " ", "hello", "/etc/passwd", "/nix/store/", "/nix/store/../../etc", strings.Repeat("a", 10000)} {
		got := prioritize(t, s, Args{Pod: podJSON(map[string]string{RootAnnotation: v}), NodeNames: &names})
		if got[warm] != 0 {
			t.Errorf("annotation %q: score %d, want 0", v, got[warm])
		}
	}
}

func itoa(n int) string {
	var b [20]byte
	i := len(b)
	if n == 0 {
		return "0"
	}
	for n > 0 {
		i--
		b[i] = byte('0' + n%10)
		n /= 10
	}
	return string(b[i:])
}
