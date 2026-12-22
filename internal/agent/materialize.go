package agent

import (
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"

	"k3snix/internal/closure"
	"k3snix/internal/nar"
)

// DirMaterializer unpacks NARs into a plain store directory, such as the
// agent's own store volume. Each path is restored under a dot-named temp
// name, which the inventory never lists, and renamed into place, so the
// path appears complete or not at all.
type DirMaterializer struct {
	Dir string
}

// dirTmpPrefix names a restore in progress. The dot keeps it out of the
// inventory and /v1/gc.
const dirTmpPrefix = ".k3snix-tmp-"

// RemoveStale deletes the restore trees an agent killed mid-restore left in
// the store (#98). Call it before serving, when no restore can be running.
// It returns the trees actually removed, and an error for any it could not.
func (d DirMaterializer) RemoveStale() ([]string, error) {
	stale, err := filepath.Glob(filepath.Join(d.Dir, dirTmpPrefix+"*"))
	if err != nil {
		return nil, err
	}
	var removed []string
	var errs []error
	for _, p := range stale {
		if err := removeTree(p); err != nil {
			errs = append(errs, err)
			continue
		}
		removed = append(removed, p)
	}
	return removed, errors.Join(errs...)
}

func (d DirMaterializer) Materialize(p closure.Path, f *os.File, _ map[string]closure.Path) error {
	final := filepath.Join(d.Dir, filepath.Base(p.Path))
	if _, err := os.Lstat(final); err == nil {
		return nil // installed meanwhile, by another request or nix
	}
	tmp := filepath.Join(d.Dir, dirTmpPrefix+randomSuffix()+"-"+filepath.Base(p.Path))
	if err := nar.Restore(f, tmp); err != nil {
		removeTree(tmp)
		return err
	}
	if err := os.Rename(tmp, final); err != nil {
		removeTree(tmp)
		if _, statErr := os.Lstat(final); statErr == nil {
			return nil
		}
		return err
	}
	return nil
}

// NixMaterializer installs NARs into the host's real Nix store through the
// nix daemon: the verified NAR and a narinfo describing it are staged as a
// one-path file:// binary cache, and `nix copy` imports it. Nix registers
// the path and checks the NAR hash again; the daemon makes the path
// visible atomically. nix copy walks the closure through the staged
// narinfos, so p's references are staged as narinfo only; they are valid in
// the store already and their NARs are never read. The agent must be a
// trusted nix user, since the staged narinfo carries no signature.
type NixMaterializer struct {
	// StoreDir is the store the catalog paths live in, normally /nix/store.
	StoreDir string

	// To is the nix store URI to import into; empty means the default
	// store, which is the daemon's. Tests use a chroot store.
	To string
}

func (m NixMaterializer) Materialize(p closure.Path, f *os.File, cl map[string]closure.Path) error {
	staging, err := os.MkdirTemp("", "k3snix-stage-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(staging)
	hash := filepath.Base(p.Path)[:32]
	if err := os.Mkdir(filepath.Join(staging, "nar"), 0o755); err != nil {
		return err
	}
	dst, err := os.Create(filepath.Join(staging, "nar", hash+".nar"))
	if err != nil {
		return err
	}
	if _, err := io.Copy(dst, f); err != nil {
		dst.Close()
		return err
	}
	if err := dst.Close(); err != nil {
		return err
	}
	storeDir := m.storeDir()
	if err := os.WriteFile(filepath.Join(staging, "nix-cache-info"), []byte("StoreDir: "+storeDir+"\n"), 0o644); err != nil {
		return err
	}
	// Stage p and, transitively, everything it refers to.
	staged := map[string]bool{}
	queue := []closure.Path{p}
	for len(queue) > 0 {
		q := queue[0]
		queue = queue[1:]
		if staged[q.Path] {
			continue
		}
		staged[q.Path] = true
		if err := writeNarinfo(staging, q); err != nil {
			return err
		}
		for _, r := range q.References {
			if dep, ok := cl[r]; ok && !staged[r] {
				queue = append(queue, dep)
			}
		}
	}
	args := []string{"--extra-experimental-features", "nix-command",
		"copy", "--no-check-sigs", "--from", "file://" + staging}
	if m.To != "" {
		args = append(args, "--to", m.To)
	}
	cmd := exec.Command("nix", append(args, p.Path)...)
	out, err := cmd.CombinedOutput()
	if err != nil {
		return fmt.Errorf("nix copy %s: %v: %s", p.Path, err, strings.TrimSpace(string(out)))
	}
	return nil
}

// storeDir is the store the daemon calls its paths by.
func (m NixMaterializer) storeDir() string {
	if m.StoreDir == "" {
		return "/nix/store"
	}
	return m.StoreDir
}

// protectedInvalid registers paths as temporary roots with the store and
// then returns the basenames of those Nix does not count as valid. Realising
// a path makes Nix add a temporary root for it before checking it, and a
// collection already running keeps such a root for the rest of its run, so
// a path valid here stays valid, and one the collection deleted first is
// reported invalid and fetched again (#81). Realising fails as a whole when
// a path is gone: those are dropped and the rest realised again. Once a
// realise succeeds, every path it named was valid after its root was added,
// so only the dropped ones are invalid.
func (m NixMaterializer) protectedInvalid(paths []string) (map[string]bool, error) {
	invalid := map[string]bool{}
	todo := paths
	for len(todo) > 0 {
		err := m.realise(todo)
		if err == nil {
			break
		}
		gone, ierr := m.invalid(todo)
		if ierr != nil {
			return nil, ierr
		}
		if len(gone) == 0 {
			return nil, err
		}
		maps.Copy(invalid, gone)
		todo = slices.DeleteFunc(slices.Clone(todo), func(p string) bool { return gone[filepath.Base(p)] })
	}
	return invalid, nil
}

// realise runs nix-store --realise on paths, never substituting: a path
// that is gone is fetched by the agent, peer first, not from a cache.
func (m NixMaterializer) realise(paths []string) error {
	args := []string{"--option", "substitute", "false", "--realise"}
	if m.To != "" {
		args = append([]string{"--store", m.To}, args...)
	}
	for _, p := range paths {
		args = append(args, filepath.Join(m.storeDir(), filepath.Base(p)))
	}
	if _, err := exec.Command("nix-store", args...).Output(); err != nil {
		return cmdError("nix-store --realise", err)
	}
	return nil
}

// invalid returns the basenames of paths that Nix does not count as valid
// in the store, asking under StoreDir, the name the daemon knows them by.
func (m NixMaterializer) invalid(paths []string) (map[string]bool, error) {
	storeDir := m.storeDir()
	args := []string{"--check-validity", "--print-invalid"}
	if m.To != "" {
		args = append([]string{"--store", m.To}, args...)
	}
	for _, p := range paths {
		args = append(args, filepath.Join(storeDir, filepath.Base(p)))
	}
	out, err := exec.Command("nix-store", args...).Output()
	if err != nil {
		return nil, cmdError("nix-store --check-validity", err)
	}
	invalid := map[string]bool{}
	for _, line := range strings.Fields(string(out)) {
		invalid[filepath.Base(line)] = true
	}
	return invalid, nil
}

// cmdError wraps the error of an exec.Cmd's Output with what the command
// printed on stderr, which Output keeps in the ExitError.
func cmdError(what string, err error) error {
	var ee *exec.ExitError
	if errors.As(err, &ee) && len(ee.Stderr) > 0 {
		return fmt.Errorf("%s: %w: %s", what, err, strings.TrimSpace(string(ee.Stderr)))
	}
	return fmt.Errorf("%s: %w", what, err)
}

func writeNarinfo(dir string, p closure.Path) error {
	hash := filepath.Base(p.Path)[:32]
	refs := make([]string, 0, len(p.References))
	for _, r := range p.References {
		refs = append(refs, filepath.Base(r))
	}
	narHash := "sha256:" + p.NarHashNix32()
	info := fmt.Sprintf("StorePath: %s\nURL: nar/%s.nar\nCompression: none\nFileHash: %s\nFileSize: %d\nNarHash: %s\nNarSize: %d\nReferences: %s\n",
		p.Path, hash, narHash, p.NarSize, narHash, p.NarSize, strings.Join(refs, " "))
	return os.WriteFile(filepath.Join(dir, hash+".narinfo"), []byte(info), 0o644)
}

func randomSuffix() string {
	var b [6]byte
	if _, err := rand.Read(b[:]); err != nil {
		panic(err)
	}
	return hex.EncodeToString(b[:])
}

// removeTree removes a partly restored path whose files are read-only.
func removeTree(dir string) error {
	filepath.WalkDir(dir, func(p string, d os.DirEntry, err error) error {
		if err == nil && d.IsDir() {
			os.Chmod(p, 0o755)
		}
		return nil
	})
	return os.RemoveAll(dir)
}
