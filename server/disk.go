package main

import (
	"errors"
	"fmt"
	"io/fs"
	"log"
	"net/http"
	"os"
	"os/user"
	"path/filepath"
	"regexp"
	"runtime"
	"runtime/debug"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

// Where the space on the share's disk goes, for the Storage page. The whole
// filesystem the share lives on, not just the share: what fills a disk is often
// somewhere the share's own numbers never show (a hidden copy, a game, the Nix store).
//
// A scan walks that filesystem once, at idle CPU and I/O priority, and keeps a
// pruned tree: in each folder, the diskKeepMax largest entries of diskKeepMin or
// more. Sizes are allocated blocks, as du counts them, and a hard-linked file
// counts once. The page browses that tree one folder at a time.
//
// Deleting (handleDiskDelete) is only for what the homelab's user owns under its
// home or the share, and never for what the homelab, NixOS or the owner's rules
// need: see diskEnv.why.

const (
	diskKeepMax    = 40 // entries kept per folder
	diskBiggestN   = 15
	diskStaleAfter = 15 * time.Minute
)

// Variables so the tests can use small files.
var (
	diskKeepMin int64 = 1 << 20   // smaller entries fold into a folder's "smaller items"
	diskUnitMin int64 = 512 << 20 // the floor of the biggest list
)

type diskNode struct {
	Name     string
	Size     int64 // allocated bytes, itself and everything under it
	Files    int64
	Dir      bool
	Denied   bool // the homelab's user can't read it
	Part     bool // something under it can't be read
	Uid      uint32
	Git      bool // a git repository at or under it
	Gta      bool // GTA VI at or under it
	Kids     []*diskNode
	RestN    int64 // entries too small to keep
	RestSize int64
}

type steamApp struct{ ID, Name, Manifest string }

type diskScan struct {
	env     *diskEnv
	Root    *diskNode
	Cats    map[string]int64
	Denied  []string            // folders it couldn't read, in walk order
	Steam   map[string]steamApp // a Steam game's folder -> the app
	Started time.Time
	Took    time.Duration
}

// ── places ───────────────────────────────────────────────────────────────────

// diskPlace says what a known path is. Pat is a filepath.Match pattern where a
// leading "~" is the home folder, "@" the share and "%repo" the homelab's repo.
// The first match wins, so the more specific come first.
type diskPlace struct {
	Pat    string
	Label  string // shown instead of the name; %s is the name (a Flatpak id, pretty)
	Note   string
	Cat    string // the category of everything under it, until a deeper place says otherwise
	Keep   string // why it can't be deleted from here; "" means it can
	Action string // a page that frees it instead
	Unit   bool   // the biggest list shows it whole
	Open   bool   // the biggest list looks inside it
	Opaque bool   // keep nothing of what's inside
	Deep   bool   // Keep holds for everything under it too
	steam  bool   // a Steam game, found by where it is
}

var diskPlaces = func() []diskPlace {
	p := []diskPlace{
		{Pat: "/", Label: "Whole disk", Cat: "system", Open: true, Keep: "the whole disk"},
		// The share comes before the repo: it lives inside it on the box.
		{Pat: "@", Label: "Shared files", Note: "What Files shows, and the hidden folders beside it.", Cat: "share", Open: true,
			Keep: "the share itself: open it to pick what to delete"},
		{Pat: "@/.pc", Label: "PC migration copy", Note: "Left from the PC's move to CachyOS (Dec 8): FC 27 packed as one archive, and the old system's backup.",
			Cat: "leftover", Unit: true},
		{Pat: "@/.migration*", Label: "PC migration backup", Note: "Backups taken during the PC's move to CachyOS (Dec 8).", Cat: "leftover", Unit: true},
		{Pat: "@/.uploads", Label: "Unfinished uploads", Note: "Kept so an upload can carry on where it stopped.", Open: true, Keep: "the server keeps uploads there"},
		{Pat: "@/.fitfast", Label: "FitFast's queue", Keep: "FitFast's own state", Deep: true},
		{Pat: "@/.nodes", Label: "Followers' state", Keep: "the followers service's own state", Deep: true},
		{Pat: "@/.nixos-admin", Label: "NixOS page's state", Keep: "the NixOS page's backups and log", Deep: true},
		{Pat: "@/.homelab", Label: "Homelab's state", Keep: "the homelab's own state", Deep: true},
		{Pat: "@/*", Unit: true},
		{Pat: "%repo", Label: "Homelab", Note: "Its code, its dev environment, and the share.", Cat: "home", Open: true, Keep: "the homelab itself"},
		{Pat: "%repo/*", Keep: "part of the homelab", Deep: true},

		{Pat: "/nix", Cat: "system"},
		{Pat: "/nix/store", Label: "Nix store", Cat: "system", Unit: true, Opaque: true, Action: "nixos",
			Note: "NixOS and every program on it, plus what older generations keep for a rollback. Deleting old generations and collecting the garbage shrinks it.",
			Keep: "Nix manages it: clean it up on the NixOS page"},
		{Pat: "/tmp", Label: "Temporary files", Cat: "cache", Open: true},
		{Pat: "/var/tmp", Cat: "cache"},
		{Pat: "/var/cache", Cat: "cache"},
		{Pat: "/var/log", Label: "System logs", Note: "Mostly systemd's journal.", Unit: true},
		{Pat: "/var/lib/private", Label: "Services' private data"},
		{Pat: "/root", Label: "root's home"},
		{Pat: "/home", Cat: "home"},

		{Pat: "~", Label: "Home folder", Cat: "home", Open: true, Keep: "your home folder: open it to pick what to delete"},
		{Pat: "~/.cache", Label: "Caches", Note: "Programs fill them again when they need to.", Cat: "cache", Open: true, Keep: "open it to pick a cache"},
		{Pat: "~/.cache/camoufox", Label: "FitFast's browser", Note: "Camoufox, which FitFast drives for hosts that need a browser.", Open: true, Keep: "FitFast needs it"},
		{Pat: "~/.cache/camoufox/browsers/*/*", Label: "Camoufox %s", Unit: true},
		{Pat: "~/.cache/camoufox/*", Keep: "FitFast's browser needs it"},
		{Pat: "~/.npm", Label: "npm's cache", Cat: "cache", Unit: true},
		{Pat: "~/.local/share/pnpm/store", Label: "pnpm's package store", Note: "Packages pnpm downloaded; it fetches them again when a project needs them.", Cat: "cache", Unit: true},
		{Pat: "~/.cargo/registry", Label: "Cargo's download cache", Cat: "cache", Unit: true},
		{Pat: "~/go/pkg/mod", Label: "Go's module cache", Cat: "cache", Unit: true},
		{Pat: "~/.local/share/Steam", Label: "Steam", Note: "Steam itself and the games it installed.", Cat: "apps", Open: true,
			Keep: "Steam itself: delete its games instead"},
		{Pat: "~/.local/share/Steam/steamapps", Label: "Steam library", Open: true, Keep: "Steam's library: delete a game in it"},
		{Pat: "~/.local/share/Steam/steamapps/common", Label: "Installed Steam games", Open: true, Keep: "Steam's library: delete a game in it"},
		{Pat: "~/.local/share/Steam/*", Note: "Part of Steam itself.", Keep: "part of Steam itself", Deep: true},
		{Pat: "~/.local/share/flatpak", Label: "Flatpak apps", Note: "The apps installed with Flatpak, and the runtimes they share.", Cat: "apps", Unit: true,
			Keep: "remove apps with flatpak uninstall, then flatpak uninstall --unused", Deep: true},
		{Pat: "~/.local/share/lutris", Label: "Lutris", Note: "Games installed through Lutris, with their Wine prefixes and saves.", Cat: "apps", Unit: true},
		{Pat: "~/.local/share/bottles", Label: "Bottles", Note: "Wine prefixes, with whatever was installed in them.", Cat: "apps", Unit: true},
		{Pat: "~/.local/share/keyrings", Keep: "your saved passwords", Deep: true},
		{Pat: "~/.local", Open: true, Keep: "many programs keep their data there: open it"},
		{Pat: "~/.local/share", Open: true, Keep: "many programs keep their data there: open it"},
		{Pat: "~/.var", Label: "Flatpak apps' data", Cat: "apps", Open: true, Keep: "open it to pick an app"},
		{Pat: "~/.var/app", Label: "Flatpak apps' data", Open: true, Keep: "open it to pick an app"},
		{Pat: "~/.var/app/*", Label: "%s's data", Note: "Its settings, logins and cache: the app starts fresh without them.", Unit: true},
		{Pat: "~/.config", Open: true, Keep: "programs' settings: open it"},
		{Pat: "~/.ssh", Keep: "your SSH keys", Deep: true},
		{Pat: "~/.gnupg", Keep: "your keys", Deep: true},
		{Pat: "~/.pki", Keep: "your certificates", Deep: true},
	}
	for _, d := range []string{"Desktop", "Documents", "Downloads", "Music", "Pictures", "Videos"} {
		p = append(p, diskPlace{Pat: "~/" + d, Open: true, Keep: "open it to pick what to delete"})
	}
	return p
}()

// The owner's rule: GTA VI is never deleted, wherever it is.
var gtaRe = regexp.MustCompile(`(?i)\bgta[ _.-]?(vi|6)\b|grand[ _.-]?theft[ _.-]?auto[ _.-]?(vi|6)\b`)

// diskEnv is where things are, and the places with their patterns filled in.
type diskEnv struct {
	top, home, share, repo string
	uid                    uint32
	places                 []diskPlace
	keeps                  []string // places without a wildcard that can't be deleted
	camoufox               string   // the Camoufox build FitFast uses
}

var diskTopFor = mountTop // tests point it at a temp folder

// mountTop is the top of the filesystem p is on: the last parent on the same device.
func mountTop(p string) string {
	var st syscall.Stat_t
	if syscall.Stat(p, &st) != nil {
		return p
	}
	for p != "/" {
		var up syscall.Stat_t
		parent := filepath.Dir(p)
		if syscall.Stat(parent, &up) != nil || up.Dev != st.Dev {
			break
		}
		p = parent
	}
	return p
}

func diskRepo() string {
	if cdRepo != "" {
		return cdRepo
	}
	return os.Getenv("GAMESHARE_REPO")
}

func realPath(p string) string {
	if p == "" {
		return ""
	}
	if r, err := filepath.EvalSymlinks(p); err == nil {
		return r
	}
	return filepath.Clean(p)
}

var globMeta = strings.NewReplacer(`\`, `\\`, `*`, `\*`, `?`, `\?`, `[`, `\[`)

func newDiskEnv() *diskEnv {
	e := &diskEnv{share: root, repo: realPath(diskRepo()), uid: uint32(os.Getuid())}
	if h, err := os.UserHomeDir(); err == nil {
		e.home = realPath(h)
	}
	e.top = diskTopFor(root)
	e.camoufox = camoufoxActive(e.home)
	dirs := map[string]string{"~": e.home, "@": e.share, "%repo": e.repo}
places:
	for _, p := range diskPlaces {
		base, rest := "", p.Pat
		for _, tok := range []string{"%repo", "~", "@"} {
			if rest == tok || strings.HasPrefix(rest, tok+"/") {
				if dirs[tok] == "" {
					continue places // that place doesn't exist here
				}
				base, rest = dirs[tok], rest[len(tok):]
				break
			}
		}
		p.Pat = globMeta.Replace(base) + rest
		e.places = append(e.places, p)
		if p.Keep != "" && !strings.ContainsAny(rest, "*?[") {
			e.keeps = append(e.keeps, base+rest)
		}
	}
	return e
}

// inside is true when p is strictly under dir.
func inside(p, dir string) bool {
	if dir == "" || p == dir {
		return false
	}
	if dir == "/" {
		return strings.HasPrefix(p, "/")
	}
	return strings.HasPrefix(p, dir+"/")
}

// place is what's known about a path, from the list or, for a Steam game, from
// its library. Unknown paths get the zero place.
func (e *diskEnv) place(abs string, steam map[string]steamApp) diskPlace {
	for _, p := range e.places {
		if ok, _ := filepath.Match(p.Pat, abs); ok {
			return p
		}
	}
	if filepath.Base(filepath.Dir(abs)) == "common" && filepath.Base(filepath.Dir(filepath.Dir(abs))) == "steamapps" {
		p := diskPlace{Label: filepath.Base(abs), Note: "A Steam game. Deleting uninstalls it: its files and Steam's record of it; its saves stay.",
			Unit: true, steam: true}
		if a, ok := steam[abs]; ok && a.Name != "" {
			p.Label = a.Name
		}
		return p
	}
	return diskPlace{}
}

// catOf is the category of a path: the nearest place, itself or above, that names one.
func (e *diskEnv) catOf(abs string) string {
	for p := abs; ; p = filepath.Dir(p) {
		if pl := e.place(p, nil); pl.Cat != "" {
			return pl.Cat
		}
		if p == "/" || p == "." {
			return "system"
		}
	}
}

var camoufoxVersion = regexp.MustCompile(`"active_version"\s*:\s*"([^"]+)"`)

// camoufoxActive is the Camoufox build FitFast uses, from camoufox's own config.
func camoufoxActive(home string) string {
	if home == "" {
		return ""
	}
	dir := filepath.Join(home, ".cache", "camoufox")
	b, err := os.ReadFile(filepath.Join(dir, "config.json"))
	if err != nil {
		return ""
	}
	if m := camoufoxVersion.FindSubmatch(b); m != nil {
		return filepath.Join(dir, string(m[1]))
	}
	return ""
}

// why says why abs can't be deleted from the page, or "" when it can. n is what
// the scan saw there, when it kept it; the delete itself looks again.
func (e *diskEnv) why(abs string, n *diskNode, steam map[string]steamApp) string {
	if pl := e.place(abs, steam); pl.Keep != "" {
		return pl.Keep
	}
	for a := filepath.Dir(abs); a != "/" && a != "."; a = filepath.Dir(a) {
		if pl := e.place(a, nil); pl.Deep && pl.Keep != "" {
			return pl.Keep
		}
	}
	if !inside(abs, e.home) && !inside(abs, e.share) {
		return "outside your home folder: only the system changes it"
	}
	if gtaRe.MatchString(abs) || n != nil && n.Gta {
		return "GTA VI stays, always"
	}
	if n != nil {
		switch {
		case n.Git:
			return "a git repository is inside: code with its history"
		case n.Denied:
			return "only " + userName(n.Uid) + " can read it"
		case n.Part:
			return "part of it only another user can read"
		case n.Uid != e.uid:
			return "owned by " + userName(n.Uid)
		}
	}
	if a := e.camoufox; a != "" && (abs == a || inside(a, abs)) {
		return "the Camoufox FitFast uses"
	}
	for _, k := range e.keeps {
		if inside(k, abs) {
			return "it holds " + k + ", which stays"
		}
	}
	return ""
}

var (
	userNamesMu sync.Mutex
	userNames   = map[uint32]string{}
)

func userName(uid uint32) string {
	userNamesMu.Lock()
	defer userNamesMu.Unlock()
	if n, ok := userNames[uid]; ok {
		return n
	}
	n := fmt.Sprint(uid)
	if u, err := user.LookupId(n); err == nil {
		n = u.Username
	}
	userNames[uid] = n
	return n
}

// prettyApp turns a Flatpak id into a name: com.google.Chrome -> Chrome,
// com.brave.Browser -> Brave Browser.
func prettyApp(id string) string {
	up := func(s string) string {
		if s == "" {
			return s
		}
		return strings.ToUpper(s[:1]) + s[1:]
	}
	segs := strings.Split(id, ".")
	name := up(segs[len(segs)-1])
	switch strings.ToLower(name) {
	case "browser", "client", "desktop", "studio", "manager", "app":
		if len(segs) > 1 {
			name = up(segs[len(segs)-2]) + " " + name
		}
	}
	return name
}

// deniedView is what to name for the space the scan couldn't measure: the
// owner's own folders first, then the shallowest, with many siblings as one.
func (sc *diskScan) deniedView(n int) []string {
	e := sc.env
	byParent := map[string][]string{}
	for _, d := range sc.Denied {
		byParent[filepath.Dir(d)] = append(byParent[filepath.Dir(d)], d)
	}
	rank := func(p string) int {
		switch {
		case p == e.share || inside(p, e.share):
			return 0
		case inside(p, e.home):
			return 1
		}
		return 2
	}
	var out []string
	for parent, ds := range byParent {
		if len(ds) >= 4 && rank(parent) == 2 { // the owner's own folders are always named
			out = append(out, fmt.Sprintf("%s/* (%d folders)", strings.TrimSuffix(parent, "/"), len(ds)))
		} else {
			out = append(out, ds...)
		}
	}
	sort.Slice(out, func(a, b int) bool {
		ra, rb := rank(out[a]), rank(out[b])
		if ra != rb {
			return ra < rb
		}
		da, db := strings.Count(out[a], "/"), strings.Count(out[b], "/")
		if da != db {
			return da < db
		}
		return out[a] < out[b]
	})
	if len(out) > n {
		out = out[:n]
	}
	return out
}

// ── scanning ─────────────────────────────────────────────────────────────────

type diskScanner struct {
	env    *diskEnv
	scan   *diskScan
	dev    uint64
	seen   map[uint64]struct{} // folders and hard-linked files already counted
	files  atomic.Int64
	bytes  atomic.Int64
	at     atomic.Value // the folder it's in
	failed string
}

var steamField = regexp.MustCompile(`"(appid|name|installdir)"\s+"([^"]*)"`)

func readSteamManifest(p string) (steamApp, string) {
	b, err := os.ReadFile(p)
	if err != nil {
		return steamApp{}, ""
	}
	a, dir := steamApp{Manifest: p}, ""
	for _, m := range steamField.FindAllSubmatch(b, -1) {
		switch v := string(m[2]); string(m[1]) {
		case "appid":
			if a.ID == "" {
				a.ID = v
			}
		case "name":
			if a.Name == "" {
				a.Name = v
			}
		case "installdir":
			if dir == "" {
				dir = v
			}
		}
	}
	return a, dir
}

func (s *diskScanner) dir(abs string, n *diskNode, cat string) {
	pl := s.env.place(abs, nil)
	if pl.Cat != "" {
		cat = pl.Cat
	}
	s.scan.Cats[cat] += n.Size // the folder's own blocks
	s.at.Store(abs)
	f, err := os.Open(abs)
	if err != nil {
		n.Denied = true
		s.scan.Denied = append(s.scan.Denied, abs)
		return
	}
	ents, _ := f.ReadDir(-1)
	f.Close()
	kids := make([]*diskNode, 0, len(ents))
	for _, d := range ents {
		p := filepath.Join(abs, d.Name())
		var st syscall.Stat_t
		if err := syscall.Lstat(p, &st); err != nil {
			if errors.Is(err, fs.ErrPermission) {
				n.Part = true // listed, but not searchable
			}
			continue
		}
		if uint64(st.Dev) != s.dev {
			continue // another filesystem mounted here
		}
		isDir := st.Mode&syscall.S_IFMT == syscall.S_IFDIR
		if isDir || st.Nlink > 1 {
			if _, dup := s.seen[st.Ino]; dup {
				continue // a hard link, or a folder bind-mounted twice
			}
			s.seen[st.Ino] = struct{}{}
		}
		k := &diskNode{Name: d.Name(), Dir: isDir, Size: st.Blocks * 512, Uid: st.Uid, Gta: gtaRe.MatchString(d.Name())}
		if isDir {
			s.dir(p, k, cat)
		} else {
			k.Files = 1
			s.scan.Cats[cat] += k.Size
			s.files.Add(1)
			s.bytes.Add(k.Size)
			if strings.HasPrefix(d.Name(), "appmanifest_") && strings.HasSuffix(d.Name(), ".acf") && filepath.Base(abs) == "steamapps" {
				if a, inst := readSteamManifest(p); inst != "" {
					s.scan.Steam[filepath.Join(abs, "common", inst)] = a
				}
			}
		}
		if d.Name() == ".git" {
			n.Git = true
		}
		n.Size += k.Size
		n.Files += k.Files
		n.Git = n.Git || k.Git
		n.Gta = n.Gta || k.Gta
		n.Part = n.Part || k.Denied || k.Part
		kids = append(kids, k)
	}
	// Largest first; a folder it couldn't read stays in view however small it looks.
	sort.Slice(kids, func(a, b int) bool { return kids[a].Size > kids[b].Size })
	for _, k := range kids {
		if !pl.Opaque && len(n.Kids) < diskKeepMax && (k.Size >= diskKeepMin || k.Denied) {
			n.Kids = append(n.Kids, k)
		} else {
			n.RestN++
			n.RestSize += k.Size
		}
	}
}

// run walks the filesystem from the env's top. It runs on a thread of its own at
// the lowest CPU and idle I/O priority, so a transfer never waits on it.
func (s *diskScanner) run() *diskScan {
	runtime.LockOSThread() // never unlocked: the thread ends with the scan, priority and all
	tid := syscall.Gettid()
	syscall.Setpriority(syscall.PRIO_PROCESS, tid, 19)
	syscall.Syscall(syscall.SYS_IOPRIO_SET, 1, uintptr(tid), 3<<13) // IOPRIO_WHO_PROCESS, IOPRIO_CLASS_IDLE
	return s.walk()
}

func (s *diskScanner) walk() *diskScan {
	top := s.env.top
	var st syscall.Stat_t
	if err := syscall.Lstat(top, &st); err != nil {
		s.failed = err.Error()
		return nil
	}
	s.dev = uint64(st.Dev)
	s.seen[st.Ino] = struct{}{}
	s.scan.Root = &diskNode{Name: top, Dir: true, Size: st.Blocks * 512, Uid: st.Uid}
	s.dir(top, s.scan.Root, "system")
	s.scan.Took = time.Since(s.scan.Started)
	return s.scan
}

func newDiskScanner(env *diskEnv) *diskScanner {
	s := &diskScanner{env: env, seen: map[uint64]struct{}{},
		scan: &diskScan{env: env, Cats: map[string]int64{}, Steam: map[string]steamApp{}, Started: time.Now()}}
	s.at.Store(env.top)
	return s
}

// scanDisk scans in the calling goroutine (tests, and the background scan).
func scanDisk() *diskScan { return newDiskScanner(newDiskEnv()).walk() }

var (
	diskMu    sync.Mutex
	diskCur   *diskScan    // the last finished scan
	diskRun   *diskScanner // the scan in progress
	diskAgain bool         // something changed during the scan in progress
	diskDirty bool         // something changed since the last scan
	diskErr   string
	diskDone  = sync.NewCond(&diskMu)
)

// diskStart starts a scan unless one is running; again asks a running one to be
// followed by another. Called with diskMu held.
func diskStart(again bool) {
	if diskRun != nil {
		diskAgain = diskAgain || again
		return
	}
	s := newDiskScanner(newDiskEnv())
	diskRun, diskDirty = s, false
	go func() {
		var sc *diskScan
		defer func() {
			if r := recover(); r != nil { // rule 1: the server outlives its scans
				log.Printf("disk scan: %v", r)
				s.failed = fmt.Sprint(r)
			}
			diskMu.Lock()
			if sc != nil {
				diskCur, diskErr = sc, ""
				log.Printf("disk scan: %d files, %s, in %s", s.files.Load(), fmtBytes(sc.Root.Size), sc.Took.Round(time.Second))
			} else {
				diskErr = s.failed
			}
			diskRun = nil
			s.seen = nil
			go debug.FreeOSMemory() // a scan of the whole disk peaks at a few hundred MB: hand it back
			if diskAgain {
				diskAgain = false
				diskStart(false)
			}
			diskDone.Broadcast()
			diskMu.Unlock()
		}()
		sc = s.run()
	}()
}

// diskChanged marks the scan out of date after something was deleted elsewhere.
func diskChanged() {
	diskMu.Lock()
	if diskRun != nil {
		diskAgain = true
	} else {
		diskDirty = true
	}
	diskMu.Unlock()
}

func fmtBytes(n int64) string {
	f, u := float64(n), 0
	for f >= 1024 && u < 4 {
		f /= 1024
		u++
	}
	return fmt.Sprintf("%.1f %s", f, []string{"B", "KiB", "MiB", "GiB", "TiB"}[u])
}

// ── the view ─────────────────────────────────────────────────────────────────

type diskItem struct {
	Path   string `json:"path"`
	Name   string `json:"name"`
	Label  string `json:"label,omitempty"`
	Note   string `json:"note,omitempty"`
	Size   int64  `json:"size"`
	Files  int64  `json:"files"`
	Dir    bool   `json:"dir"`
	Cat    string `json:"cat"`
	Denied bool   `json:"denied,omitempty"`
	Owner  string `json:"owner,omitempty"` // when it isn't the homelab's user
	Kids   int    `json:"kids"`            // entries kept inside: 0 means nothing to open
	Del    bool   `json:"del"`
	Why    string `json:"why,omitempty"`    // why it can't be deleted here
	Action string `json:"action,omitempty"` // the page that frees it instead
	Steam  bool   `json:"steam,omitempty"`  // a Steam game: deleting uninstalls it
}

func (sc *diskScan) find(abs string) *diskNode {
	if abs == sc.env.top {
		return sc.Root
	}
	pre := strings.TrimSuffix(sc.env.top, "/") + "/"
	if !strings.HasPrefix(abs, pre) {
		return nil
	}
	n := sc.Root
	for _, seg := range strings.Split(abs[len(pre):], "/") {
		var next *diskNode
		for _, k := range n.Kids {
			if k.Name == seg {
				next = k
				break
			}
		}
		if next == nil {
			return nil
		}
		n = next
	}
	return n
}

func (sc *diskScan) item(abs string, n *diskNode) diskItem {
	e := sc.env
	pl := e.place(abs, sc.Steam)
	it := diskItem{Path: abs, Name: n.Name, Size: n.Size, Files: n.Files, Dir: n.Dir, Denied: n.Denied,
		Cat: e.catOf(abs), Kids: len(n.Kids), Note: pl.Note, Action: pl.Action}
	if abs == e.top {
		it.Name = abs
	}
	if pl.Label != "" {
		name := n.Name
		if strings.Contains(pl.Pat, "/.var/app/") {
			name = prettyApp(name)
		}
		it.Label = strings.ReplaceAll(pl.Label, "%s", name)
	}
	it.Steam = pl.steam
	if strings.Contains(pl.Pat, "/.var/app/") && e.home != "" {
		if _, err := os.Stat(filepath.Join(e.home, ".local/share/flatpak/app", n.Name)); err != nil {
			if _, err := os.Stat(filepath.Join("/var/lib/flatpak/app", n.Name)); err != nil {
				it.Note += " The app isn't installed any more."
			}
		}
	}
	if strings.Contains(pl.Pat, "/camoufox/browsers/") && e.camoufox != abs {
		it.Note = "A Camoufox build FitFast doesn't use any more."
	}
	if n.Uid != e.uid {
		it.Owner = userName(n.Uid)
	}
	it.Why = e.why(abs, n, sc.Steam)
	it.Del = it.Why == ""
	return it
}

// biggest lists the largest things on the disk, each as one item: a known place
// that's one thing (a game, an app's data, the Nix store), or a folder no single
// part of which takes most of it.
func (sc *diskScan) biggest() []diskItem {
	var out []diskItem
	// A small disk still gets a list: the floor is a 300th of what's measured, at most diskUnitMin.
	floor := min(diskUnitMin, max(diskKeepMin, sc.Root.Size/300))
	var visit func(abs string, n *diskNode)
	visit = func(abs string, n *diskNode) {
		if n.Size < floor || n.Denied && n.Size == 0 {
			return
		}
		pl := sc.env.place(abs, sc.Steam)
		var big []*diskNode
		for _, k := range n.Kids {
			if k.Size >= floor {
				big = append(big, k)
			}
		}
		// Look inside a place that holds many things, or a folder that's mostly one
		// folder; anything else is one thing (a folder that's mostly one file is shown as the folder).
		if pl.Unit || len(big) == 0 || !pl.Open && (big[0].Size*2 < n.Size || !big[0].Dir) {
			out = append(out, sc.item(abs, n))
			return
		}
		for _, k := range big {
			visit(filepath.Join(abs, k.Name), k)
		}
	}
	visit(sc.env.top, sc.Root)
	sort.SliceStable(out, func(a, b int) bool { return out[a].Size > out[b].Size })
	if len(out) > diskBiggestN {
		out = out[:diskBiggestN]
	}
	return out
}

// remove takes a deleted path out of the tree, so the page is right at once;
// a rescan follows.
func (sc *diskScan) remove(abs string) {
	chain := []*diskNode{sc.Root}
	pre := strings.TrimSuffix(sc.env.top, "/") + "/"
	if !strings.HasPrefix(abs, pre) {
		return
	}
	for _, seg := range strings.Split(abs[len(pre):], "/") {
		var next *diskNode
		for _, k := range chain[len(chain)-1].Kids {
			if k.Name == seg {
				next = k
			}
		}
		if next == nil {
			return // pruned: the rescan will show it
		}
		chain = append(chain, next)
	}
	gone, parent := chain[len(chain)-1], chain[len(chain)-2]
	for _, a := range chain[:len(chain)-1] {
		a.Size -= gone.Size
		a.Files -= gone.Files
	}
	sc.Cats[sc.env.catOf(abs)] -= gone.Size
	for i, k := range parent.Kids {
		if k == gone {
			parent.Kids = append(parent.Kids[:i:i], parent.Kids[i+1:]...)
			break
		}
	}
}

// GET /api/disk?path=<absolute folder>: the disk's numbers, the biggest list and
// one folder of the tree. The first call starts a scan; so does one after a delete
// or once the last scan is diskStaleAfter old, and the old one is served meanwhile.
func handleDisk(w http.ResponseWriter, r *http.Request) {
	var st syscall.Statfs_t
	syscall.Statfs(root, &st)
	v := map[string]any{"total": int64(st.Blocks) * st.Bsize, "free": int64(st.Bavail) * st.Bsize,
		"used": int64(st.Blocks-st.Bfree) * st.Bsize}
	diskMu.Lock()
	defer diskMu.Unlock()
	if diskCur == nil && diskErr == "" || diskDirty || diskCur != nil && time.Since(diskCur.Started) > diskStaleAfter {
		diskStart(false)
	}
	if s := diskRun; s != nil {
		v["scanning"] = map[string]any{"files": s.files.Load(), "bytes": s.bytes.Load(), "at": s.at.Load(), "since": s.scan.Started}
	}
	if diskErr != "" {
		v["error"] = diskErr
	}
	if sc := diskCur; sc != nil {
		e := sc.env
		v["top"], v["home"], v["share"] = e.top, e.home, e.share
		v["scanned"], v["took"] = sc.Started, sc.Took.Seconds()
		v["cats"], v["measured"] = sc.Cats, sc.Root.Size
		v["unmeasured"] = max(0, v["used"].(int64)-sc.Root.Size)
		v["denied"], v["deniedN"] = sc.deniedView(10), len(sc.Denied)
		v["biggest"] = sc.biggest()
		p := filepath.Clean("/" + r.URL.Query().Get("path"))
		if r.URL.Query().Get("path") == "" {
			p = e.top
		}
		if n := sc.find(p); n != nil {
			d := map[string]any{"item": sc.item(p, n), "rest": map[string]int64{"n": n.RestN, "size": n.RestSize}}
			kids := []diskItem{}
			if !e.place(p, nil).Opaque {
				for _, k := range n.Kids {
					kids = append(kids, sc.item(filepath.Join(p, k.Name), k))
				}
			}
			d["kids"] = kids
			v["dir"] = d
		} else {
			v["missing"] = p
		}
	}
	writeJSON(w, v)
}

// POST /api/disk/scan: scan again now.
func handleDiskScan(w http.ResponseWriter, _ *http.Request) {
	diskMu.Lock()
	diskStart(true)
	diskMu.Unlock()
	writeJSON(w, map[string]any{"ok": true})
}

// ── deleting ─────────────────────────────────────────────────────────────────

// steamGame finds the Steam app installed in a library's common/<folder>, from
// the library's manifests as they are now.
func steamGame(p string) (steamApp, bool) {
	lib := filepath.Dir(filepath.Dir(p))
	if filepath.Base(filepath.Dir(p)) != "common" || filepath.Base(lib) != "steamapps" {
		return steamApp{}, false
	}
	ms, _ := filepath.Glob(filepath.Join(globMeta.Replace(lib), "appmanifest_*.acf"))
	for _, m := range ms {
		if a, dir := readSteamManifest(m); dir == filepath.Base(p) {
			return a, true
		}
	}
	return steamApp{}, true
}

// diskLookInside walks what's about to be deleted, before anything is: it must
// all be the homelab user's to delete, and nothing in it something that always
// stays. It returns what deleting frees, and the folders to make writable first
// (Go's module cache, for one, is read-only).
func diskLookInside(p string, uid uint32) (freed int64, fix []string, why string) {
	err := filepath.WalkDir(p, func(q string, d fs.DirEntry, err error) error {
		if err != nil {
			why = "can't read " + q
			return fs.SkipAll
		}
		switch {
		case d.Name() == ".git":
			why = "a git repository is inside: " + q
		case gtaRe.MatchString(d.Name()):
			why = "GTA VI stays, always: " + q
		}
		if why != "" {
			return fs.SkipAll
		}
		info, err := d.Info()
		if err != nil {
			return nil
		}
		st, _ := info.Sys().(*syscall.Stat_t)
		if st == nil {
			return nil
		}
		if d.IsDir() {
			if st.Uid != uid {
				why = "owned by " + userName(st.Uid) + ": " + q
				return fs.SkipAll
			}
			if info.Mode().Perm()&0o700 != 0o700 {
				fix = append(fix, q)
			}
		}
		if st.Nlink <= 1 || d.IsDir() {
			freed += st.Blocks * 512
		}
		return nil
	})
	if err != nil && why == "" {
		why = err.Error()
	}
	return freed, fix, why
}

// POST /api/disk/delete?path=<absolute path>: deletes a file or a folder the page
// offered, after checking it all again. A Steam game is uninstalled: its folder,
// its manifest and its shader cache.
func handleDiskDelete(w http.ResponseWriter, r *http.Request) {
	p := r.URL.Query().Get("path")
	if !filepath.IsAbs(p) || filepath.Clean(p) != p {
		http.Error(w, "bad path", http.StatusBadRequest)
		return
	}
	var st syscall.Stat_t
	if err := syscall.Lstat(p, &st); err != nil {
		http.Error(w, "not found", http.StatusNotFound)
		return
	}
	e := newDiskEnv()
	why := e.why(p, nil, nil)
	if why == "" && st.Uid != e.uid {
		why = "owned by " + userName(st.Uid)
	}
	if why != "" {
		http.Error(w, "Can't delete "+p+": "+why+".", http.StatusForbidden)
		return
	}
	if b := serviceBusy(p); b != "" {
		http.Error(w, "a service is still downloading into "+b, http.StatusConflict)
		return
	}
	uploadsMu.Lock()
	defer uploadsMu.Unlock() // held so no upload starts in there meanwhile
	for part, t := range uploads {
		if t == p || inside(t, p) || part == p || inside(part, p) {
			http.Error(w, "an upload is in progress there", http.StatusConflict)
			return
		}
	}
	freed, fix, why := diskLookInside(p, e.uid)
	if why != "" {
		http.Error(w, "Can't delete "+p+": "+why+".", http.StatusForbidden)
		return
	}
	app, game := steamGame(p)
	for _, d := range fix {
		if info, err := os.Lstat(d); err == nil {
			os.Chmod(d, info.Mode().Perm()|0o700)
		}
	}
	err := os.RemoveAll(p)
	if err == nil && game {
		if app.Manifest != "" {
			os.Remove(app.Manifest)
		}
		if app.ID != "" {
			os.RemoveAll(filepath.Join(filepath.Dir(filepath.Dir(p)), "shadercache", app.ID))
		}
	}
	diskMu.Lock()
	if diskCur != nil && err == nil {
		diskCur.remove(p)
	}
	diskStart(true)
	diskMu.Unlock()
	if err != nil {
		log.Printf("disk: deleting %s: %v", p, err)
		http.Error(w, "Deleted only part of "+p+": "+err.Error(), http.StatusInternalServerError)
		return
	}
	if game {
		log.Printf("disk: uninstalled the Steam game %q from %s (%s)", app.Name, p, fmtBytes(freed))
	} else {
		log.Printf("disk: deleted %s (%s)", p, fmtBytes(freed))
	}
	writeJSON(w, map[string]any{"path": p, "freed": freed, "steam": app.Name})
}
