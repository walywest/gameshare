package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// A fake disk: a home with the homelab's repo and share in it, Steam, a Flatpak
// app's data, code, GTA VI, caches, and things only another user could read.
type fakeDisk struct {
	top, home, repo, share string
}

func writeData(t *testing.T, p string, n int) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
		t.Fatal(err)
	}
	b := make([]byte, n)
	for i := range b {
		b[i] = byte(i) | 1 // not zeros, so the blocks are really there
	}
	if err := os.WriteFile(p, b, 0o644); err != nil {
		t.Fatal(err)
	}
}

func newFakeDisk(t *testing.T) *fakeDisk {
	t.Helper()
	top := t.TempDir()
	d := &fakeDisk{top: top, home: filepath.Join(top, "home", "me")}
	d.repo = filepath.Join(d.home, "gameshare")
	d.share = filepath.Join(d.repo, "games")
	const mb = 1 << 20

	writeData(t, filepath.Join(d.share, "Models", "voice.bin"), 3*mb)
	writeData(t, filepath.Join(d.share, ".pc", "games", "game.tar.zst"), 8*mb)
	writeData(t, filepath.Join(d.share, ".fitfast", "queue.json"), 2*mb)
	writeData(t, filepath.Join(d.repo, "server", "main.go"), 2*mb)
	os.MkdirAll(filepath.Join(d.repo, ".git"), 0o755)

	lib := filepath.Join(d.home, ".local", "share", "Steam", "steamapps")
	writeData(t, filepath.Join(lib, "common", "Some Game", "data.pak"), 6*mb)
	writeData(t, filepath.Join(lib, "shadercache", "4242", "cache.bin"), 1*mb)
	os.WriteFile(filepath.Join(lib, "appmanifest_4242.acf"),
		[]byte("\"AppState\"\n{\n\t\"appid\"\t\t\"4242\"\n\t\"name\"\t\t\"Some Game: Deluxe\"\n\t\"installdir\"\t\t\"Some Game\"\n}\n"), 0o644)

	writeData(t, filepath.Join(d.home, ".var", "app", "com.google.Chrome", "cache.bin"), 2*mb)
	writeData(t, filepath.Join(d.home, "projects", "tool", "big.bin"), 2*mb)
	os.MkdirAll(filepath.Join(d.home, "projects", "tool", ".git"), 0o755)
	writeData(t, filepath.Join(d.home, "Games", "Grand Theft Auto VI", "part01.rar"), 2*mb)
	// Smaller than GTA VI's folder, so Games is mostly that folder on any filesystem
	// (a folder's own blocks are 0 on tmpfs and 4 KiB on ext4).
	writeData(t, filepath.Join(d.home, "Games", "Other", "x.bin"), mb/2)

	cf := filepath.Join(d.home, ".cache", "camoufox")
	writeData(t, filepath.Join(cf, "browsers", "official", "135", "libxul.so"), 2*mb)
	writeData(t, filepath.Join(cf, "browsers", "official", "156", "libxul.so"), 3*mb)
	os.WriteFile(filepath.Join(cf, "config.json"), []byte(`{"active_version": "browsers/official/156"}`), 0o644)

	// Read-only folders, like Go's module cache.
	writeData(t, filepath.Join(d.home, "go", "pkg", "mod", "x@v1", "a.go"), 2*mb)
	os.Chmod(filepath.Join(d.home, "go", "pkg", "mod", "x@v1"), 0o555)

	// A hard link counts once; a sparse file counts what it holds.
	writeData(t, filepath.Join(d.home, "stuff", "a.bin"), 4*mb)
	os.Link(filepath.Join(d.home, "stuff", "a.bin"), filepath.Join(d.home, "stuff", "b.bin"))
	f, _ := os.Create(filepath.Join(d.home, "stuff", "sparse.img"))
	f.Truncate(512 * mb)
	f.Close()

	writeData(t, filepath.Join(d.home, "locked", "secret.bin"), 2*mb)
	os.Chmod(filepath.Join(d.home, "locked"), 0)
	t.Cleanup(func() {
		os.Chmod(filepath.Join(d.home, "locked"), 0o755)
		os.Chmod(filepath.Join(d.home, "go", "pkg", "mod", "x@v1"), 0o755)
	})

	writeData(t, filepath.Join(top, "outside", "system.bin"), 2*mb)

	root, partDir = d.share, filepath.Join(d.share, ".uploads")
	os.MkdirAll(partDir, 0o755)
	cdRepo = ""
	t.Setenv("HOME", d.home)
	t.Setenv("GAMESHARE_REPO", d.repo)
	oldTop, oldKeep, oldUnit := diskTopFor, diskKeepMin, diskUnitMin
	diskTopFor = func(string) string { return top }
	diskKeepMin, diskUnitMin = 64<<10, 1*mb
	t.Cleanup(func() {
		diskWait()
		diskTopFor, diskKeepMin, diskUnitMin = oldTop, oldKeep, oldUnit
		diskMu.Lock()
		diskCur, diskDirty, diskErr = nil, false, ""
		diskMu.Unlock()
	})
	return d
}

// diskWait waits for a background scan to end.
func diskWait() {
	diskMu.Lock()
	for diskRun != nil {
		diskDone.Wait()
	}
	diskMu.Unlock()
}

func itemAt(t *testing.T, sc *diskScan, p string) diskItem {
	t.Helper()
	n := sc.find(p)
	if n == nil {
		t.Fatalf("%s isn't in the tree", p)
	}
	return sc.item(p, n)
}

func TestDiskScan(t *testing.T) {
	d := newFakeDisk(t)
	sc := scanDisk()
	if sc == nil {
		t.Fatal("no scan")
	}
	const mb = 1 << 20

	// The hard link once, the sparse file at next to nothing.
	if s := sc.find(filepath.Join(d.home, "stuff")).Size; s < 4*mb || s > 5*mb {
		t.Errorf("stuff is %d bytes, want about 4 MiB", s)
	}
	if sc.Cats["leftover"] < 8*mb || sc.Cats["share"] < 3*mb || sc.Cats["apps"] < 8*mb || sc.Cats["cache"] < 5*mb {
		t.Errorf("categories %v", sc.Cats)
	}

	pc := itemAt(t, sc, filepath.Join(d.share, ".pc"))
	if pc.Label != "PC migration copy" || !pc.Del || pc.Cat != "leftover" {
		t.Errorf(".pc: %+v", pc)
	}
	if it := itemAt(t, sc, filepath.Join(d.share, ".fitfast")); it.Del || it.Why == "" {
		t.Errorf(".fitfast can be deleted: %+v", it)
	}
	if it := itemAt(t, sc, d.share); it.Del || it.Label != "Shared files" {
		t.Errorf("share: %+v", it)
	}
	if it := itemAt(t, sc, filepath.Join(d.repo, "server")); it.Del {
		t.Errorf("the homelab's code can be deleted: %+v", it)
	}
	game := itemAt(t, sc, filepath.Join(d.home, ".local/share/Steam/steamapps/common/Some Game"))
	if game.Label != "Some Game: Deluxe" || !game.Steam || !game.Del || game.Cat != "apps" {
		t.Errorf("steam game: %+v", game)
	}
	if it := itemAt(t, sc, filepath.Join(d.home, ".local/share/Steam")); it.Del {
		t.Errorf("Steam itself can be deleted: %+v", it)
	}
	chrome := itemAt(t, sc, filepath.Join(d.home, ".var/app/com.google.Chrome"))
	if chrome.Label != "Chrome's data" || !strings.Contains(chrome.Note, "isn't installed") || !chrome.Del {
		t.Errorf("flatpak data: %+v", chrome)
	}
	if it := itemAt(t, sc, filepath.Join(d.home, "projects")); it.Del || !strings.Contains(it.Why, "git") {
		t.Errorf("code: %+v", it)
	}
	if it := itemAt(t, sc, filepath.Join(d.home, "Games")); it.Del || !strings.Contains(it.Why, "GTA VI") {
		t.Errorf("GTA VI's folder: %+v", it)
	}
	if it := itemAt(t, sc, filepath.Join(d.home, "Games", "Other")); !it.Del {
		t.Errorf("a game beside GTA VI: %+v", it)
	}
	old := itemAt(t, sc, filepath.Join(d.home, ".cache/camoufox/browsers/official/135"))
	cur := itemAt(t, sc, filepath.Join(d.home, ".cache/camoufox/browsers/official/156"))
	if !old.Del || cur.Del || !strings.Contains(old.Note, "doesn't use") {
		t.Errorf("camoufox: old %+v, active %+v", old, cur)
	}
	if it := itemAt(t, sc, filepath.Join(d.top, "outside")); it.Del {
		t.Errorf("outside the home: %+v", it)
	}
	if os.Getuid() != 0 {
		locked := itemAt(t, sc, filepath.Join(d.home, "locked"))
		if !locked.Denied || locked.Del {
			t.Errorf("locked: %+v", locked)
		}
		if len(sc.Denied) != 1 || sc.Denied[0] != filepath.Join(d.home, "locked") {
			t.Errorf("denied %v", sc.Denied)
		}
	}

	// The biggest list shows things whole: the migration copy, not the archive in it.
	names := map[string]bool{}
	for _, it := range sc.biggest() {
		names[strings.TrimPrefix(it.Path, d.home+"/")] = true
	}
	for _, want := range []string{"gameshare/games/.pc", ".local/share/Steam/steamapps/common/Some Game", "gameshare/games/Models"} {
		if !names[want] {
			t.Errorf("biggest is missing %s: %v", want, names)
		}
	}
	if names["gameshare/games/.pc/games/game.tar.zst"] || names["gameshare/games/.pc/games"] {
		t.Errorf("biggest splits .pc: %v", names)
	}
	if !names["Games/Grand Theft Auto VI"] || names["Games/Grand Theft Auto VI/part01.rar"] {
		t.Errorf("a folder that's one file shows as the file: %v", names)
	}
}

func getDisk(t *testing.T, p string) map[string]any {
	t.Helper()
	w := httptest.NewRecorder()
	handleDisk(w, httptest.NewRequest(http.MethodGet, "/api/disk?path="+url.QueryEscape(p), nil))
	var v map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &v); err != nil {
		t.Fatal(err, w.Body.String())
	}
	return v
}

func TestDiskAPI(t *testing.T) {
	d := newFakeDisk(t)
	v := getDisk(t, "")
	if v["scanning"] == nil && v["biggest"] == nil {
		t.Fatalf("the first call neither scans nor answers: %v", v)
	}
	diskWait()
	v = getDisk(t, d.share)
	dir, _ := v["dir"].(map[string]any)
	if dir == nil {
		t.Fatalf("no folder: %v", v)
	}
	var kids []string
	for _, k := range dir["kids"].([]any) {
		kids = append(kids, k.(map[string]any)["name"].(string))
	}
	if strings.Join(kids, ",") != ".pc,Models,.fitfast" {
		t.Errorf("share holds %v", kids)
	}
	if v["total"].(float64) <= 0 || v["biggest"] == nil || v["cats"] == nil {
		t.Errorf("view %v", v)
	}
}

func deleteDisk(p string) *httptest.ResponseRecorder {
	w := httptest.NewRecorder()
	handleDiskDelete(w, httptest.NewRequest(http.MethodPost, "/api/disk/delete?path="+url.QueryEscape(p), nil))
	return w
}

func TestDiskDelete(t *testing.T) {
	d := newFakeDisk(t)
	diskMu.Lock()
	diskCur = scanDisk()
	diskMu.Unlock()

	refused := map[string]int{
		filepath.Join(d.share, ".fitfast"): http.StatusForbidden,
		d.share:                            http.StatusForbidden,
		d.home:                             http.StatusForbidden,
		filepath.Join(d.repo, "server"):    http.StatusForbidden,
		filepath.Join(d.home, "projects"):  http.StatusForbidden, // git inside
		filepath.Join(d.home, "Games"):     http.StatusForbidden, // GTA VI inside
		filepath.Join(d.home, "Games", "Grand Theft Auto VI"):          http.StatusForbidden,
		filepath.Join(d.home, ".local/share/Steam"):                    http.StatusForbidden,
		filepath.Join(d.home, ".cache/camoufox/browsers/official/156"): http.StatusForbidden,
		filepath.Join(d.top, "outside"):                                http.StatusForbidden,
		d.home + "/stuff/../stuff":                                     http.StatusBadRequest,
		"relative/path":                                                http.StatusBadRequest,
		filepath.Join(d.home, "not-there"):                             http.StatusNotFound,
	}
	if os.Getuid() != 0 {
		refused[filepath.Join(d.home, "locked")] = http.StatusForbidden
	}
	for p, code := range refused {
		if w := deleteDisk(p); w.Code != code {
			t.Errorf("delete %s: %d %s, want %d", p, w.Code, w.Body.String(), code)
		}
	}
	for _, p := range []string{filepath.Join(d.share, ".fitfast"), filepath.Join(d.home, "Games", "Grand Theft Auto VI", "part01.rar"),
		filepath.Join(d.home, "projects", "tool", "big.bin"), filepath.Join(d.home, ".cache/camoufox/browsers/official/156")} {
		if _, err := os.Stat(p); err != nil {
			t.Errorf("a refused delete removed %s", p)
		}
	}

	// A Steam game goes with its manifest and shader cache.
	lib := filepath.Join(d.home, ".local/share/Steam/steamapps")
	w := deleteDisk(filepath.Join(lib, "common", "Some Game"))
	if w.Code != http.StatusOK {
		t.Fatalf("uninstall: %d %s", w.Code, w.Body.String())
	}
	var r struct {
		Freed int64
		Steam string
	}
	json.Unmarshal(w.Body.Bytes(), &r)
	if r.Freed < 6<<20 || r.Steam != "Some Game: Deluxe" {
		t.Errorf("uninstall answered %+v", r)
	}
	for _, p := range []string{"common/Some Game", "appmanifest_4242.acf", "shadercache/4242"} {
		if _, err := os.Stat(filepath.Join(lib, p)); err == nil {
			t.Errorf("%s is still there", p)
		}
	}
	diskMu.Lock()
	if diskCur != nil && diskCur.find(filepath.Join(lib, "common", "Some Game")) != nil {
		t.Errorf("the tree still shows the game")
	}
	diskMu.Unlock()

	// The migration copy, a read-only tree, an older Camoufox, a game beside GTA VI.
	for _, p := range []string{filepath.Join(d.share, ".pc"), filepath.Join(d.home, "go", "pkg", "mod"),
		filepath.Join(d.home, ".cache/camoufox/browsers/official/135"), filepath.Join(d.home, "Games", "Other")} {
		if w := deleteDisk(p); w.Code != http.StatusOK {
			t.Errorf("delete %s: %d %s", p, w.Code, w.Body.String())
		} else if _, err := os.Lstat(p); err == nil {
			t.Errorf("%s is still there", p)
		}
	}
	diskWait()
	diskMu.Lock()
	defer diskMu.Unlock()
	if diskCur == nil || diskCur.find(filepath.Join(d.share, ".pc")) != nil || diskCur.find(filepath.Join(d.home, "Games", "Grand Theft Auto VI")) == nil {
		t.Errorf("the rescan after deleting is wrong")
	}
}

func TestDiskDeepKeepAndNames(t *testing.T) {
	d := newFakeDisk(t)
	writeData(t, filepath.Join(d.home, ".local/share/Steam/steamrt64/pv-runtime/lib.so"), 2<<20)
	writeData(t, filepath.Join(d.home, ".local/share/flatpak/app/org.x.Y/files.bin"), 2<<20)
	sc := scanDisk()
	for _, p := range []string{".local/share/Steam/steamrt64/pv-runtime", ".local/share/flatpak/app/org.x.Y"} {
		if it := itemAt(t, sc, filepath.Join(d.home, p)); it.Del {
			t.Errorf("%s can be deleted: %+v", p, it)
		}
		if w := deleteDisk(filepath.Join(d.home, p)); w.Code != http.StatusForbidden {
			t.Errorf("delete %s: %d", p, w.Code)
		}
	}
	for id, want := range map[string]string{"com.google.Chrome": "Chrome", "com.brave.Browser": "Brave Browser", "org.mozilla.firefox": "Firefox"} {
		if got := prettyApp(id); got != want {
			t.Errorf("prettyApp(%s) = %s", id, got)
		}
	}
	sc.Denied = []string{"/tmp/a", "/tmp/b", "/tmp/c", "/tmp/d", "/root", filepath.Join(d.share, ".pc"), filepath.Join(d.share, ".migration-b"),
		filepath.Join(d.share, ".migration-c"), filepath.Join(d.share, ".migration-d")}
	want := []string{filepath.Join(d.share, ".migration-b"), filepath.Join(d.share, ".migration-c"), filepath.Join(d.share, ".migration-d"),
		filepath.Join(d.share, ".pc"), "/root", "/tmp/* (4 folders)"}
	if got := strings.Join(sc.deniedView(8), ","); got != strings.Join(want, ",") {
		t.Errorf("denied view %s", got)
	}
}
