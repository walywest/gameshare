"""Server-side downloads: the TUI's download engine without the TUI.

The homelab server runs this inside the FitFast web service, so a game is
fetched, downloaded and extracted on the server, into the folder game-share
shares. Anyone on the LAN starts and watches downloads from the homelab page.

It is the same engine as app/tui.py (the legacy UI): FuckingFast links are
resolved one at a time (browserless first, Camoufox as the fallback, always
out of process), handed to one aria2 daemon, polled, retried with the same
backoff rules, and recorded in the per-folder .fitfast.json manifest, so a
restart never re-downloads what's already whole.

What it adds is a queue of games that outlives the process:
<root>/.fitfast/queue.json. Games run one at a time, in order, with their parts
in parallel. A restart picks the queue up where it was; signed URLs don't
survive it, so unfinished parts are simply resolved again.

Game updates (scraper.parse_updates): a FitGirl post lists updates made by
others to apply over the installed repack. Each is kept on its game. One on a
host with a plugin is downloaded with it (unless the package was added with
updates off), as parts whose ``sub`` is Updates/<update>/, so it lands, gets
its own manifest and is extracted in that folder, never mixed with the
repack's archives. One behind a link protector (filecrypt.cc) waits for the
links someone gets from it in a browser (add_update). Every UPDATE_CHECK_S a
finished game's page is read again (one page per CHECK_GAP_S at most): a new
update is downloaded the same way, and a repack whose links are all new is
flagged as ``newer`` rather than downloaded over the old one.
"""
from __future__ import annotations

import json
import os
import queue
import re
import secrets
import tempfile
import threading
import time
from pathlib import Path

from .downloader import Aria2NotFound, Aria2RpcError, Downloader
from .extractor import extract_all, find_unrar
from .log import get_logger, log_exception
from .resolve_proc import SubprocessResolver
from . import schedule
from .hosts import host_for
from .resolver import DeadLinkError, common_folder_name, filename_from_fragment, sanitize_filename
from .scrape_proc import SubprocessScraper
from .scraper import ScrapeError, fast_scrape, game_title_from_links, link_name, order_links
from .state import DownloadState

GAMES_DIR = "FitFast"            # under the served root, so gs can pull finished games
STATE_DIR = ".fitfast"           # dot folder: hidden from gs and refused by the server

RETRY_BASE_DELAY_S = 5.0
RETRY_MAX_DELAY_S = 60.0
MAX_FAILS_WITHOUT_PROGRESS = 8
MIRROR_AFTER = 3             # attempts without progress before trying a part's next mirror
CHECKPOINT_EVERY_S = 10.0
TICK_S = 1.0
MAX_GAMES = 200
UPDATES_DIR = "Updates"          # a game's updates: <game>/Updates/<update>/
UPDATE_CHECK_S = 12 * 3600       # how often a finished game's page is read again
CHECK_GAP_S = 60.0               # at most one automatic page check per this

# queued: waiting its turn. scraping: reading the FitGirl page. downloading.
# paused: by hand; its aria2 downloads are paused and it gives up its turn.
# extracting. done. failed: parts gave up or the page couldn't be read.
# On top of these, a game can be *held* (Game.held): its schedule is closed, or
# a scheduled game whose hours are open has the turn. See _apply_schedules.
ACTIVE_STATES = ("queued", "scraping", "downloading", "extracting")
BUSY_STATES = ("scraping", "downloading", "paused", "extracting")


def _label(url: str) -> str:
    host = host_for(url)
    return host.label if host else "the link"


def _split(source: str) -> bool:
    """Whether this link downloads over several connections (see state.py)."""
    host = host_for(source)
    return host is not None and host.connections > 1


_UPDATE_NAME_TAIL = re.compile(r"(?:\s*\(\d+\s+parts?\))?(?:\.(?:rar|zip|7z))?\s*$", re.IGNORECASE)


def _update_folder(name: str) -> str:
    """A safe folder name for an update: no separators, never . or .."""
    n = sanitize_filename(_UPDATE_NAME_TAIL.sub("", name or "")).strip(" .")[:120].strip(" .")
    return n or "update"


class Part:
    """One file. ``source`` is its link and the key for its on-disk state;
    ``mirrors`` are copies of the same file on other hosts, tried in order
    when the link is dead or keeps failing. ``via`` is the one in use."""

    def __init__(self, source: str, filename: str = "", mirrors: list[str] | None = None) -> None:
        self.source = source
        self.mirrors = list(mirrors or [])
        self.via = 0
        named = link_name(source)   # DataNodes links carry the name in their path
        self.filename = filename or filename_from_fragment(source) or (sanitize_filename(named) if named else "")
        self.state = "queued"           # queued|resolving|downloading|done|error|failed
        self.gid: str | None = None
        self.error: str | None = None
        self.total = 0
        self.completed = 0
        self.speed = 0
        self.retry_count = 0
        self.next_retry_at = 0.0
        self.best_completed = 0
        self.fails_without_progress = 0
        self.sub = ""                   # folder under the game's: "" or Updates/<update>

    def url(self) -> str:
        """The link being used: the part's own, or the mirror it fell back to."""
        return ([self.source] + self.mirrors)[min(self.via, len(self.mirrors))]

    def saved(self) -> dict:
        return {"source": self.source, "filename": self.filename,
                "state": self.state if self.state in ("done", "failed") else "queued",
                "total": self.total, "completed": self.completed, "error": self.error,
                "mirrors": self.mirrors, "via": self.via, "sub": self.sub}

    @classmethod
    def load(cls, d: dict) -> "Part":
        p = cls(str(d["source"]), str(d.get("filename") or ""), [str(m) for m in d.get("mirrors") or []])
        p.via = int(d.get("via") or 0)
        p.state = d.get("state") if d.get("state") in ("done", "failed") else "queued"
        p.total = int(d.get("total") or 0)
        p.completed = int(d.get("completed") or 0)
        p.best_completed = p.completed
        p.error = d.get("error")
        sub = str(d.get("sub") or "")
        p.sub = sub if sub.startswith(UPDATES_DIR + "/") and ".." not in sub else ""
        return p

    def view(self) -> dict:
        host = host_for(self.url())
        return {"filename": self.filename, "state": self.state, "total": self.total,
                "completed": self.completed, "speed": self.speed, "error": self.error,
                "retries": self.retry_count, "host": host.label if host else "",
                "fallback": self.via > 0, "mirrors": len(self.mirrors), "sub": self.sub}


class Game:
    def __init__(self, page: str | None, links: list[str], extract: bool, delete_archives: bool,
                 reverse: bool = False) -> None:
        self.id = secrets.token_urlsafe(9)
        self.page = page                 # FitGirl page still to scrape, if any
        self.title: str | None = None
        self.folder = ""                 # name under GAMES_DIR, set once links are known
        self.parts = [Part(u) for u in links]
        self.state = "queued"
        self.paused_from: str | None = None
        self.error: str | None = None
        self.message = ""
        self.extract = extract
        self.delete_archives = delete_archives
        # Parts from the last one back: for a package split between two machines,
        # one downloading from the start and this one from the end.
        self.reverse = reverse
        self.created = time.time()
        self.finished: float | None = None
        self.started = False             # parts handed to the resolver this run
        self.scraping = False            # a scrape thread is running for it
        # Game updates from its FitGirl page: {key, name, source, join, direct,
        # links, set, folder, added, found}. ``folder`` is under UPDATES_DIR
        # ("" when its files are already the game's own, from before updates
        # were kept apart); ``added`` once its parts are on the game.
        self.updates: list[dict] = []
        self.with_updates = True         # download the updates a plugin can fetch
        self.release: str | None = None  # the page's heading when it was read: the repack's version
        self.newer: str | None = None    # the page's heading, once it holds a different repack
        self.checked: float | None = None
        self.check_error: str | None = None
        self.checking = False
        self.extracted: list[str] = []   # folders ("" or a part's sub) extracted without errors
        self.schedule: dict | None = None   # when it may download (schedule.py); None: any time
        self.held = ""                   # "" | "schedule" | "turn": kept from downloading for now
        self.hold_applied = False        # whether aria2 was told

    def parts_over(self) -> bool:
        return bool(self.parts) and all(p.state in ("done", "failed") for p in self.parts)

    def schedule_view(self) -> dict | None:
        if not self.schedule:
            return None
        now = time.time()
        change, tz = schedule.next_change(self.schedule, now), self.schedule["tz"]
        at = schedule.clock(now, tz)
        return {**self.schedule, "open": schedule.is_open(self.schedule, now), "change": change,
                "change_label": schedule.label(change, now, tz) if change else "",
                "change_in": change - now if change else None, "minute": at.hour * 60 + at.minute}

    def saved(self) -> dict:
        state = self.state
        if state in ("scraping", "downloading", "extracting"):
            state = "queued"             # picked up again from the start of its turn
        return {"id": self.id, "page": self.page, "title": self.title, "folder": self.folder,
                "parts": [p.saved() for p in self.parts], "state": state, "error": self.error,
                "message": self.message, "extract": self.extract,
                "delete_archives": self.delete_archives, "reverse": self.reverse,
                "created": self.created, "finished": self.finished,
                "updates": self.updates, "with_updates": self.with_updates, "release": self.release,
                "newer": self.newer, "checked": self.checked, "check_error": self.check_error,
                "extracted": self.extracted, "schedule": self.schedule}

    @classmethod
    def load(cls, d: dict) -> "Game":
        g = cls(d.get("page"), [], bool(d.get("extract", True)), bool(d.get("delete_archives", False)),
                bool(d.get("reverse", False)))
        g.id = str(d["id"])
        g.title = d.get("title")
        g.folder = str(d.get("folder") or "")
        g.parts = [Part.load(p) for p in d.get("parts", [])]
        g.state = d.get("state") or "queued"
        g.error = d.get("error")
        g.message = d.get("message") or ""
        g.created = float(d.get("created") or time.time())
        g.finished = d.get("finished")
        g.updates = [u for u in d.get("updates") or [] if isinstance(u, dict) and u.get("key")]
        g.with_updates = bool(d.get("with_updates", True))
        g.release = d.get("release")
        g.newer = d.get("newer")
        g.checked = d.get("checked")
        g.check_error = d.get("check_error")
        g.schedule = schedule.load(d["schedule"]) if d.get("schedule") else None
        if "extracted" in d:
            g.extracted = [str(x) for x in d.get("extracted") or []]
        elif g.state == "done" and g.extract:
            g.extracted = [""]           # finished before this was kept: never extract it again
        return g

    def update_parts(self, u: dict) -> list[Part]:
        sub = f"{UPDATES_DIR}/{u.get('folder')}" if u.get("folder") else None
        return [p for p in self.parts if sub and p.sub == sub]

    def update_view(self, u: dict) -> dict:
        parts = self.update_parts(u)
        done = sum(1 for p in parts if p.state == "done")
        if u.get("added") and not u.get("folder"):
            state = "in the game's folder"
        elif not parts:
            state = "not downloaded" if u.get("direct") else "needs links"
        elif any(p.state == "failed" for p in parts):
            state = "failed"
        elif done == len(parts):
            sub = parts[0].sub
            state = "extracted" if sub in self.extracted else "downloaded"
        else:
            state = "downloading" if self.state in ("downloading", "extracting") else "queued"
        return {"key": u.get("key"), "name": u.get("name"), "source": u.get("source") or "",
                "join": u.get("join") or "", "direct": bool(u.get("direct")),
                "links": [] if u.get("direct") else list(u.get("links") or [])[:10],
                "folder": f"{UPDATES_DIR}/{u['folder']}" if u.get("folder") else "",
                "found": u.get("found"), "state": state, "parts": len(parts), "done": done}

    def view(self) -> dict:
        counts: dict[str, int] = {}
        total = completed = speed = 0
        for p in self.parts:
            counts[p.state] = counts.get(p.state, 0) + 1
            total += p.total
            completed += p.completed if p.state != "done" else p.total
            speed += p.speed if p.state == "downloading" else 0
        return {"id": self.id, "title": self.title or self.page or "", "folder": self.path(),
                "state": self.state, "error": self.error, "message": self.message,
                "extract": self.extract, "delete_archives": self.delete_archives, "reverse": self.reverse,
                "created": self.created, "finished": self.finished, "counts": counts,
                "total": total, "completed": completed, "speed": speed,
                "parts": [p.view() for p in self.parts],
                "held": self.held if self.state in ("queued", "scraping", "downloading") else "",
                "schedule": self.schedule_view(),
                "page": self.page, "release": self.release, "newer": self.newer,
                "with_updates": self.with_updates, "checked": self.checked,
                "checking": self.checking, "check_error": self.check_error,
                "updates": [self.update_view(u) for u in self.updates]}

    def path(self) -> str:
        return f"{GAMES_DIR}/{self.folder}" if self.folder else ""


class Manager:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.games_dir = self.root / GAMES_DIR
        self.state_dir = self.root / STATE_DIR
        self.queue_file = self.state_dir / "queue.json"
        self.lock = threading.RLock()
        self.games: list[Game] = []
        self.limit_mbps = 0.0
        self.downloader: Downloader | None = None
        self.states: dict[str, DownloadState] = {}
        self.resolve_q: queue.Queue = queue.Queue()
        self.resolver: SubprocessResolver | None = None
        self.scraper: SubprocessScraper | None = None
        self.stopping = threading.Event()
        self._dirty = False
        self._last_save = 0.0
        self._last_checkpoint = 0.0
        self._last_auto_check = 0.0
        self._workers: list[threading.Thread] = []
        self.log = get_logger()

    # ── persistence ───────────────────────────────────────────────────────────
    def load(self) -> None:
        try:
            data = json.loads(self.queue_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            self.log.warning("fitfast: unreadable %s (%s); starting with an empty queue", self.queue_file, e)
            return
        with self.lock:
            self.limit_mbps = float(data.get("limit_mbps") or 0.0)
            for d in data.get("games", []):
                try:
                    self.games.append(Game.load(d))
                except (KeyError, TypeError, ValueError) as e:
                    self.log.warning("fitfast: skipping a damaged queue entry: %s", e)
        self.log.info("fitfast: loaded %d game(s) from the queue", len(self.games))

    def save(self) -> None:
        with self.lock:
            data = {"limit_mbps": self.limit_mbps, "games": [g.saved() for g in self.games]}
            self._dirty = False
            self._last_save = time.time()
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.state_dir, prefix=".queue-")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=1)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.queue_file)
        except OSError as e:
            self.log.warning("fitfast: couldn't save the queue: %s", e)

    def _changed(self) -> None:
        self._dirty = True

    # ── public API (called from HTTP threads) ─────────────────────────────────
    def add(self, page: str | None, links: list[str], extract: bool = True,
            delete_archives: bool = False, title: str | None = None,
            names: dict[str, str] | None = None,
            mirrors: dict[str, list[str]] | None = None, reverse: bool = False,
            updates: list[dict] | None = None, with_updates: bool = True,
            release: str | None = None, sched: dict | None = None) -> Game:
        """Queue a package. ``names`` maps links to filenames a link check
        found, for hosts whose links don't carry them (FitGirl's do).
        ``mirrors`` maps links to copies on other hosts, their fallbacks.
        ``reverse`` downloads the parts from the last one back. ``updates``
        are the page's game updates when it was read already (a link check);
        ``with_updates`` downloads those a plugin can fetch. ``sched`` is when
        it may download (schedule.clean)."""
        g = Game(page, links, extract, delete_archives, reverse)
        g.schedule = sched
        g.with_updates, g.release = with_updates, release
        for p in g.parts:
            if names and names.get(p.source):
                p.filename = sanitize_filename(names[p.source])
            if mirrors and mirrors.get(p.source):
                p.mirrors = list(mirrors[p.source])
        if links:
            g.title = title or game_title_from_links(links)
            if not g.title:
                known = [p.filename for p in g.parts if p.filename]
                g.title = common_folder_name(known) if known else None
        with self.lock:
            if updates:
                self._merge_updates(g, updates)
            done = [x for x in self.games if x.state in ("done", "failed")]
            while len(self.games) >= MAX_GAMES and done:
                self.games.remove(done.pop(0))
            if len(self.games) >= MAX_GAMES:
                raise ValueError(f"the queue is full ({MAX_GAMES} games)")
            self.games.append(g)
            self._changed()
        self.log.info("fitfast: queued game %s (%s)", g.id, page or f"{len(links)} links")
        return g

    def get(self, gid: str) -> Game | None:
        with self.lock:
            return next((g for g in self.games if g.id == gid), None)

    def snapshot(self) -> dict:
        with self.lock:
            games = [g.view() for g in self.games]
            at = schedule.clock(time.time())
            return {"games": games, "limit_mbps": self.limit_mbps,
                    "tz": schedule.TZ_NAME, "minute": at.hour * 60 + at.minute,
                    "speed": sum(g["speed"] for g in games),
                    "aria2": self.downloader is not None}

    def busy_paths(self) -> list[str]:
        with self.lock:
            return [g.path() for g in self.games if g.state in BUSY_STATES and g.folder]

    def pause(self, gid: str) -> bool:
        with self.lock:
            g = self.get(gid)
            if g is None or g.state not in ACTIVE_STATES or g.state == "extracting":
                return False
            g.paused_from, g.state = g.state, "paused"
            gids = [p.gid for p in g.parts if p.gid and p.state == "downloading"]
            self._changed()
        d = self.downloader
        for x in gids:
            try:
                d and d.pause(x)
            except Exception:
                pass
        return True

    def resume(self, gid: str) -> bool:
        with self.lock:
            g = self.get(gid)
            if g is None or g.state != "paused":
                return False
            g.state = "downloading" if g.started else "queued"
            # Held: aria2 stays paused until the hold ends.
            gids = [p.gid for p in g.parts if p.gid and p.state == "downloading" and not g.held]
            self._changed()
        d = self.downloader
        for x in gids:
            try:
                d and d.unpause(x)
            except Exception:
                pass
        return True

    def retry(self, gid: str) -> int:
        with self.lock:
            g = self.get(gid)
            if g is None:
                return 0
            n = 0
            for p in g.parts:
                if p.state in ("failed", "error"):
                    p.state, p.error, p.gid = "queued", None, None
                    p.retry_count = p.fails_without_progress = 0
                    p.next_retry_at = 0.0
                    p.via = 0   # the preferred host first again, then its mirrors
                    n += 1
                    if g.started:
                        self.resolve_q.put((g.id, p))
            if g.state == "failed":
                g.state, g.error, g.finished, g.started = "queued", None, None, False
                n = max(n, 1)
            self._changed()
            return n

    def remove(self, gid: str) -> bool:
        """Drop a game from the queue. Its files stay on disk."""
        with self.lock:
            g = self.get(gid)
            if g is None:
                return False
            self.games.remove(g)
            gids = [p.gid for p in g.parts if p.gid]
            for p in g.parts:
                p.state = "cancelled"
            self._changed()
        d = self.downloader
        for x in gids:
            try:
                d and d.remove(x)
            except Exception:
                pass
        self.log.info("fitfast: removed game %s", gid)
        return True

    def set_schedule(self, gid: str, data) -> bool:
        """Change when a game may download; None is any time. The next tick
        acts on it. It also ends a pause made by hand: whoever picks the hours
        wants it to run in them. Raises ValueError for a schedule that isn't valid."""
        with self.lock:
            g = self.get(gid)
            if g is None or g.state in ("done", "failed"):
                return False
            g.schedule = schedule.clean(data, g.schedule)
            paused = g.state == "paused"
            if paused and not schedule.is_open(g.schedule, time.time()):
                # Held from here on, so resuming doesn't start aria2 until the next tick.
                g.held, g.hold_applied = "schedule", True
            self._changed()
        if paused:
            self.resume(gid)
        return True

    def _apply_schedules(self) -> None:
        """Hold the games that may not download now, and let go of the others.

        A scheduled game whose hours are open takes the turn from the others:
        its hours may be over by the time a long queue gets to it. A hold
        pauses the game's aria2 downloads, like Pause, but leaves its state
        alone, so it ends by itself and never undoes a pause made by hand.
        Files that are all there already are still finished and extracted."""
        now, todo = time.time(), []
        with self.lock:
            waiting = [g for g in self.games
                       if g.state in ("queued", "scraping", "downloading") and not g.parts_over()]
            first = next((g for g in waiting if g.schedule and schedule.is_open(g.schedule, now)), None)
            for g in self.games:
                held = ""
                if g.state in ("queued", "scraping", "downloading", "paused") and not g.parts_over():
                    if not schedule.is_open(g.schedule, now):
                        held = "schedule"
                    elif first is not None and g is not first and g.state != "paused":
                        held = "turn"
                if held != g.held:
                    if held or g.held == "schedule":
                        self.log.info("fitfast: game %s: %s", g.id, {
                            "schedule": "outside its hours, held", "turn": "held for a scheduled one",
                            "": "its hours are open"}[held])
                    g.held = held
                if bool(held) == g.hold_applied:
                    continue
                if g.state == "paused":          # by hand: aria2 is paused, and stays so
                    g.hold_applied = bool(held)
                    continue
                todo.append((g, bool(held), [p.gid for p in g.parts if p.gid and p.state == "downloading"]))
        d = self.downloader
        for g, hold, gids in todo:
            ok = True
            for x in gids:
                try:
                    if d is None:
                        break
                    status = d.status(x).get("status")
                    if hold and status in ("active", "waiting"):
                        d.pause(x)
                    elif not hold and status == "paused":
                        d.unpause(x)
                except Exception as e:
                    ok = False                   # tried again on the next tick
                    self.log.warning("fitfast: couldn't %s a download: %s", "pause" if hold else "resume", e)
            if ok:
                g.hold_applied = hold

    def set_limit(self, mbps: float) -> None:
        with self.lock:
            self.limit_mbps = max(0.0, mbps)
            self._changed()
        if self.downloader is not None:
            self.downloader.set_overall_limit(self.limit_mbps)

    # ── game updates ──────────────────────────────────────────────────────────
    @staticmethod
    def _open_for_parts(g: Game) -> bool:
        """Whether files can be put on a game now: finished, or not begun. A
        running turn already handed its parts out and would wait for new ones
        forever."""
        return g.state in ("done", "failed") or (g.state in ("queued", "scraping", "paused") and not g.started)

    def _merge_updates(self, g: Game, entries: list[dict], found: float | None = None) -> list[str]:
        """Keep a page's updates on its game (lock held). A new one a plugin can
        fetch gets its parts, unless the game has updates off or is mid-turn
        (the next check adds them). Returns the names of the updates that got
        parts."""
        known = {u["key"]: u for u in g.updates}
        added: list[str] = []
        for e in entries:
            if not isinstance(e, dict) or not e.get("key") or not isinstance(e.get("links"), list):
                continue
            u = known.get(e["key"])
            if u is None:
                folders = {x.get("folder") for x in g.updates}
                folder = base = _update_folder(e.get("set") or e.get("name") or "")
                n = 2
                while folder in folders:
                    folder, n = f"{base} ({n})", n + 1
                u = {"key": str(e["key"]), "direct": bool(e.get("direct")), "set": e.get("set"),
                     "folder": folder, "added": False, "found": found or time.time()}
                g.updates.append(u)
                known[u["key"]] = u
            for k in ("name", "source", "join"):
                u[k] = str(e.get(k) or u.get(k) or "")[:200]
            u["links"] = [str(x) for x in e["links"]][:60]
            if u["direct"] and not u["added"] and g.with_updates and self._open_for_parts(g):
                # Downloaded with the repack before updates were kept apart:
                # the files are already in the game's folder.
                ours = {x for p in g.parts if not p.sub for x in [p.source] + p.mirrors}
                if u["links"] and all(link in ours for link in u["links"]):
                    u["added"], u["folder"] = True, ""
                elif self._add_update_parts(g, u, u["links"]):
                    added.append(u["name"])
        return added

    def _add_update_parts(self, g: Game, u: dict, links: list[str],
                          names: dict[str, str] | None = None) -> int:
        """Put an update's files on its game, in its own folder (lock held)."""
        if not u.get("folder"):
            return 0
        sub = f"{UPDATES_DIR}/{u['folder']}"
        primaries, mirrors = order_links(links)
        have = {p.source for p in g.parts}
        n = 0
        for link in primaries:
            if link in have:
                continue
            p = Part(link, mirrors=mirrors.get(link))
            p.sub = sub
            if names and names.get(link):
                p.filename = sanitize_filename(names[link])
            g.parts.append(p)
            n += 1
        u["added"] = u.get("added") or n > 0
        return n

    def _requeue(self, g: Game) -> None:
        """A finished game with new files takes another turn, at the end of
        the queue (lock held)."""
        if g.state in ("done", "failed"):
            g.state, g.error, g.finished, g.started = "queued", None, None, False
            if g in self.games:
                self.games.remove(g)
                self.games.append(g)
        self._changed()

    def add_update(self, gid: str, key: str, links: list[str] | None = None,
                   names: dict[str, str] | None = None) -> int:
        """Download one of a game's updates: its own links for one a plugin
        can fetch, or ``links`` someone got from a link protector. Raises
        KeyError for an unknown game or update, ValueError when it can't now."""
        with self.lock:
            g = self.get(gid)
            u = next((x for x in g.updates if x.get("key") == key), None) if g else None
            if u is None:
                raise KeyError(key)
            if not self._open_for_parts(g):
                raise ValueError("it's downloading: add it once this download is done")
            if links is None:
                if not u.get("direct"):
                    raise ValueError("this update is behind a link protector: open it in your "
                                     "browser and paste the links it gives you")
                links = u.get("links") or []
            if not u.get("folder"):
                raise ValueError("this update is already in the game's folder")
            n = self._add_update_parts(g, u, links, names)
            if n:
                self._requeue(g)
            self._changed()
            return n

    def check(self, gid: str) -> bool:
        """Read a game's FitGirl page again, now: new updates, a newer repack."""
        with self.lock:
            g = self.get(gid)
            if g is None or not g.page or g.checking:
                return False
            g.checking = True
            self._changed()
        threading.Thread(target=self._check, args=(g, True), daemon=True, name=f"check-{g.id}").start()
        return True

    def _check(self, g: Game, browser: bool = False) -> None:
        try:
            try:
                result = fast_scrape(g.page)
            except ScrapeError:
                if not browser:
                    raise
                result = SubprocessScraper().scrape(g.page, fast=False)
        except Exception as e:
            with self.lock:
                g.checking, g.checked = False, time.time()
                g.check_error = f"couldn't read the page: {e}"[:300]
                self._changed()
            self.log.info("fitfast: update check for %s failed: %s", g.id, e)
            return
        with self.lock:
            g.checking, g.checked, g.check_error = False, time.time(), None
            if g not in self.games:
                return
            before = len(g.updates)
            added = self._merge_updates(g, result.updates)
            ours = {x for p in g.parts if not p.sub for x in [p.source] + p.mirrors}
            page = set(result.links) | {m for ms in result.mirrors.values() for m in ms}
            # None of the files we have is on the page any more: FitGirl put a
            # new repack there. Flagged, not downloaded over this one.
            g.newer = (result.release or "a new repack") if ours and page and not ours & page else None
            g.release = g.release or result.release
            if added:
                self._requeue(g)
            self._changed()
        self.log.info("fitfast: checked %s: %d new update(s), %d to download%s", g.id,
                      len(g.updates) - before, len(added), ", newer repack" if g.newer else "")

    def _maybe_check(self) -> None:
        """Read one finished game's page again when it's due (UPDATE_CHECK_S),
        never more than one page per CHECK_GAP_S. Browserless only: a page that
        refuses it is tried again next time."""
        now = time.time()
        if now - self._last_auto_check < CHECK_GAP_S:
            return
        with self.lock:
            if any(g.checking for g in self.games):
                return
            g = next((g for g in self.games if g.page and g.state == "done" and g.folder
                      and now - (g.checked or g.finished or now) >= UPDATE_CHECK_S), None)
            if g is None:
                return
            self._last_auto_check = now
            g.checking = True
        if not (self.games_dir / g.folder).is_dir():
            with self.lock:                 # deleted from the share: nothing to update
                g.checking, g.checked = False, now
            return
        threading.Thread(target=self._check, args=(g, False), daemon=True, name=f"check-{g.id}").start()

    # ── the engine ────────────────────────────────────────────────────────────
    def start(self) -> None:
        self.load()
        for target in (self._control_loop, self._resolver_loop):
            t = threading.Thread(target=target, daemon=True, name=target.__name__)
            t.start()
            self._workers.append(t)

    def shutdown(self) -> None:
        """Stop cleanly: aria2 writes its control files, the queue is saved."""
        self.stopping.set()
        for h in (self.resolver, self.scraper):
            try:
                h and h.close()
            except Exception:
                pass
        d, self.downloader = self.downloader, None
        if d is not None:
            d.stop()
        self.save()
        self.log.info("fitfast: stopped")

    def _control_loop(self) -> None:
        while not self.stopping.is_set():
            try:
                self._tick()
                self._maybe_check()
            except Exception as e:
                log_exception("fitfast control loop", e)
            if self._dirty and time.time() - self._last_save > 2:
                self.save()
            self.stopping.wait(TICK_S)

    def _current(self) -> Game | None:
        """The game whose turn it is: the first one still to finish, skipping paused and held ones."""
        return next((g for g in self.games if g.state in ACTIVE_STATES and not g.held), None)

    def _tick(self) -> None:
        self._apply_schedules()
        with self.lock:
            g = self._current()
            if g is None:
                needs_aria2 = any(p.gid for x in self.games for p in x.parts if p.state == "downloading")
            else:
                needs_aria2 = True
            state = g.state if g else None
        if g is None:
            if not needs_aria2 and self.downloader is not None:
                d, self.downloader = self.downloader, None
                d.stop()
            self._poll()
            return
        if state == "queued":
            if g.page and not g.parts:
                if not g.scraping:
                    self._spawn(self._scrape, g)
            else:
                self._begin(g)
        # Always: another game's last files may be finishing, or be held.
        self._poll()

    def _spawn(self, fn, g: Game) -> None:
        with self.lock:
            if fn == self._scrape:
                g.state, g.scraping = "scraping", True
                g.message = "Reading the FitGirl page…"
            else:
                g.state = "extracting"
            self._changed()
        threading.Thread(target=fn, args=(g,), daemon=True, name=f"{fn.__name__}-{g.id}").start()

    def _scrape(self, g: Game) -> None:
        try:
            self._scrape_page(g)
        finally:
            g.scraping = False

    def _scrape_page(self, g: Game) -> None:
        try:
            try:
                result = fast_scrape(g.page)
            except ScrapeError as e:
                self.log.info("fitfast: fast scrape failed (%s); using the browser", e)
                self.scraper = SubprocessScraper()
                try:
                    result = self.scraper.scrape(g.page, fast=False)
                finally:
                    self.scraper = None
        except Exception as e:
            if self.stopping.is_set():
                return
            with self.lock:
                g.state, g.error, g.finished = "failed", f"couldn't read the page: {e}"[:400], time.time()
                g.message = ""
                self._changed()
            self.log.warning("fitfast: scrape failed for %s: %s", g.id, e)
            return
        with self.lock:
            if g not in self.games:
                return
            g.parts = [Part(u, mirrors=result.mirrors.get(u)) for u in result.links]
            g.title = game_title_from_links(result.links) or result.title or g.title
            g.release = result.release or g.release
            g.checked = time.time()
            if g.parts:
                self._merge_updates(g, result.updates)
            if not g.parts:
                g.state, g.error, g.finished = "failed", "no FuckingFast or DataNodes links on that page", time.time()
            elif g.state == "scraping":
                g.state = "queued"
            elif g.state == "paused":
                g.paused_from = "queued"
            n = sum(1 for u in g.updates if u.get("added") and u.get("folder"))
            g.message = f"Found {len(result.links)} part(s)" + (f" and {n} update(s) to download." if n else ".")
            if len(g.updates) > n:
                g.message += f" {len(g.updates) - n} more update(s) are listed on the page: see Updates."
            self._changed()

    def _state(self, g: Game, sub: str = "") -> DownloadState:
        """The manifest of the folder a part lands in: the game's, or an update's."""
        key = (g.id, sub)
        st = self.states.get(key)
        if st is None:
            folder = self.games_dir / g.folder
            st = self.states[key] = DownloadState(folder / sub if sub else folder)
        return st

    def _choose_folder(self, g: Game) -> str:
        """The game's folder name (lock held): its title, unless a folder of
        that name holds another repack's files of the same names (FitGirl
        reposts a game under the same file names when it updates the repack),
        which aria2 would otherwise take as partials of these and append to."""
        names = [p.filename for p in g.parts if p.filename]
        base = sanitize_filename(g.title) if g.title else common_folder_name(names)
        tries = [base]
        if g.release and sanitize_filename(g.release) != base:
            tries.append(sanitize_filename(g.release))
        tries += [f"{base} ({i})" for i in range(2, 20)]
        for name in tries:
            if not self._clashes(g, self.games_dir / name):
                return name
        return f"{base} ({g.id})"

    def _clashes(self, g: Game, folder: Path) -> bool:
        if not folder.is_dir():
            return False
        ours = {x for p in g.parts for x in [p.source] + p.mirrors}
        by_name = {str(e.get("filename") or "").lower(): src
                   for src, e in DownloadState(folder).entries().items()}
        for p in g.parts:
            if p.sub or not p.filename:
                continue
            src = by_name.get(p.filename.lower())
            if src is not None and src not in ours:
                return True
            if src is None and (folder / p.filename).exists():
                return True
        return False

    def _ensure_downloader(self) -> Downloader:
        if self.downloader is None:
            d = Downloader(concurrent_files=3, max_overall_dl_mbps=self.limit_mbps)
            d.start()
            self.downloader = d
        return self.downloader

    def _begin(self, g: Game) -> None:
        """Start a game's turn: skip what's already whole, queue the rest for resolving."""
        with self.lock:
            if not g.folder:
                g.folder = self._choose_folder(g)
            subs = sorted({p.sub for p in g.parts})
        folder = self.games_dir / g.folder
        try:
            for sub in subs:
                (folder / sub if sub else folder).mkdir(parents=True, exist_ok=True)
        except OSError as e:
            with self.lock:
                g.state, g.error, g.finished = "failed", f"can't create {folder}: {e}", time.time()
                self._changed()
            return
        pending: list[Part] = []
        vanished: list[str] = []
        with self.lock:
            for p in g.parts:
                st = self._state(g, p.sub)
                if p.state in ("done", "failed"):
                    if p.state == "done" and not st.is_complete(p.source) and st.vanished(p.source):
                        vanished.append(p.filename)
                        p.state = "queued"
                    else:
                        continue
                st.adopt_if_finished(p.source, split=_split(p.source))
                p.filename = st.known_filename(p.source) or p.filename
                if st.is_complete(p.source):
                    entry = st.get(p.source) or {}
                    p.state = "done"
                    p.total = p.completed = int(entry.get("total") or 0)
                    continue
                p.state, p.gid, p.error = "queued", None, None
                pending.append(p)
        if vanished:
            self.log.warning("fitfast: %d finished file(s) are missing now: %s", len(vanished), ", ".join(vanished[:5]))
        if pending:
            try:
                self._ensure_downloader()
            except (Aria2NotFound, Aria2RpcError) as e:
                with self.lock:
                    g.state, g.error = "failed", f"aria2 didn't start: {e}"
                    g.finished = time.time()
                    self._changed()
                return
        with self.lock:
            if g.state != "queued":       # paused or removed meanwhile
                return
            g.state, g.started = "downloading", True
            g.message = (f"Downloading {len(pending)} part(s) into {g.path()}"
                         + (", from the last one back" if g.reverse else "")) if pending else ""
            self._changed()
            # aria2 takes them in the order they're handed over, a few at a time.
            # The repack's parts first, its updates last.
            main = [p for p in pending if not p.sub]
            for p in (main[::-1] if g.reverse else main) + [p for p in pending if p.sub]:
                self.resolve_q.put((g.id, p))
        self.log.info("fitfast: game %s: %d to download, %d already whole",
                      g.id, len(pending), len(g.parts) - len(pending))
        if not pending:
            self._finish(g)

    def _resolver_loop(self) -> None:
        while not self.stopping.is_set():
            try:
                gid, p = self.resolve_q.get(timeout=0.5)
            except queue.Empty:
                continue
            with self.lock:
                g = self.get(gid)
                if g is None or p.state != "queued" or p not in g.parts:
                    continue
                if g.state == "paused" or g.held:
                    later = True
                else:
                    later = False
                    p.state = "resolving"
            if later:
                threading.Timer(2.0, self.resolve_q.put, args=((gid, p),)).start()
                continue
            link = p.url()
            self.resolver = SubprocessResolver()
            try:
                signed, filename = self.resolver.resolve(link)
            except Exception as e:
                if self.stopping.is_set():
                    return
                with self.lock:
                    if p.state == "resolving":
                        self._mark_failed(p, f"resolve error: {e}", dead=isinstance(e, DeadLinkError))
                continue
            finally:
                self.resolver = None
            if p.via and p.filename:
                filename = p.filename   # a mirror continues the same file
            st = self.states.get((gid, p.sub))
            host = host_for(link)
            split = _split(link)
            if st is not None:
                # Holes are how a split download looks mid-way, not damage.
                if not split and st.heal_fragmented_partial(p.source) is not None:
                    self.log.info("fitfast: healed fragmented partial %s", filename)
                if st.clear_ghost_file(p.source, split=split):
                    self.log.info("fitfast: discarded unverifiable partial %s", filename)
                st.record_resolved(p.source, filename)
            d = self.downloader
            with self.lock:
                if p.state != "resolving" or d is None or self.stopping.is_set():
                    continue
                p.filename = filename
                folder = str(self.games_dir / g.folder / p.sub if p.sub else self.games_dir / g.folder)
            try:
                gid_ = d.add(signed, folder, filename,
                             connections=host.connections if host else 1,
                             referer=host.referer if host else "")
            except Exception as e:
                with self.lock:
                    self._mark_failed(p, f"aria2 error: {e}")
                continue
            with self.lock:
                if p.state == "cancelled":
                    try:
                        d.remove(gid_)
                    except Exception:
                        pass
                    continue
                p.gid, p.state = gid_, "downloading"
                if g.state == "paused" or g.held:
                    try:
                        d.pause(gid_)
                    except Exception:
                        pass

    def _mark_failed(self, p: Part, error: str, dead: bool = False) -> None:
        """Same rules as the TUI: retry forever while a part makes progress,
        give up after MAX_FAILS_WITHOUT_PROGRESS attempts that don't.

        A part with mirrors moves to the next one first: at once when its link
        is dead, after MIRROR_AFTER attempts without progress otherwise. The
        file and its on-disk progress stay the same, so it carries on."""
        p.error = error[:300]
        p.gid = None
        if p.completed > p.best_completed:
            p.best_completed = p.completed
            p.fails_without_progress = 0
        else:
            p.fails_without_progress += 1
        p.retry_count += 1
        self.log.warning("fitfast: part %s failed (attempt %d): %s", p.filename, p.retry_count, error)
        if (dead or p.fails_without_progress >= MIRROR_AFTER) and p.via < len(p.mirrors):
            was = _label(p.url())
            p.via += 1
            p.fails_without_progress, p.best_completed = 0, p.completed
            p.error = f"{was} failed ({error[:200]}); trying {_label(p.url())}"
            p.state, p.next_retry_at = "error", time.time() + 1
            self.log.warning("fitfast: part %s: %s", p.filename, p.error)
            self._changed()
            return
        if p.fails_without_progress >= MAX_FAILS_WITHOUT_PROGRESS:
            p.state = "failed"
        else:
            p.state = "error"
            p.next_retry_at = time.time() + min(RETRY_BASE_DELAY_S * 2 ** (p.retry_count - 1), RETRY_MAX_DELAY_S)
        self._changed()

    def _poll(self) -> None:
        d = self.downloader
        with self.lock:
            live = [(g, p) for g in self.games for p in g.parts]
        now = time.time()
        for g, p in live:
            with self.lock:
                if p.state == "error" and now >= p.next_retry_at and g.state == "downloading" and not g.held:
                    p.state, p.gid = "queued", None
                    self.resolve_q.put((g.id, p))
                    continue
                gid = p.gid if p.state == "downloading" else None
            if gid is None or d is None:
                continue
            try:
                st = d.status(gid)
            except Exception:
                continue
            with self.lock:
                if p.gid != gid or p.state != "downloading":
                    continue
                p.total = int(st.get("totalLength") or 0)
                p.completed = int(st.get("completedLength") or 0)
                p.speed = int(st.get("downloadSpeed") or 0)
                status = st.get("status", "")
                if status == "complete":
                    p.state, p.speed, p.gid = "done", 0, None
                    s = self.states.get((g.id, p.sub))
                    if s is not None:
                        s.record_complete(p.source, p.filename, p.total)
                    self._changed()
                elif status in ("error", "removed"):
                    p.speed = 0
                    self._mark_failed(p, st.get("errorMessage") or "aria2 error")
        if now - self._last_checkpoint >= CHECKPOINT_EVERY_S:
            self._last_checkpoint = now
            with self.lock:
                for g, p in live:
                    s = self.states.get((g.id, p.sub))
                    if s is not None and p.state == "downloading" and p.total:
                        s.record_progress(p.source, p.filename, p.total, p.completed)
                self._changed()
        with self.lock:
            # Not only the one whose turn it is: a game held near its end can
            # finish while another downloads. One extraction at a time.
            ready = None if any(g.state == "extracting" for g in self.games) else next(
                (g for g in self.games if g.state == "downloading" and g.parts_over()), None)
        if ready:
            self._finish(ready)

    def _finish(self, g: Game) -> None:
        with self.lock:
            done = sum(1 for p in g.parts if p.state == "done")
            failed = sum(1 for p in g.parts if p.state == "failed")
            g.message = f"{done} part(s) downloaded" + (f", {failed} failed" if failed else "")
            self._changed()
        self.log.info("fitfast: game %s: %s", g.id, g.message)
        if failed:
            with self.lock:
                g.state, g.finished = "failed", time.time()
                g.error = "some parts kept failing; press Retry to try them again"
            return
        if g.extract and done and self._to_extract(g) and find_unrar() is not None:
            self._spawn(self._extract, g)
            return
        with self.lock:
            g.state, g.finished = "done", time.time()
            self._changed()

    def _to_extract(self, g: Game) -> list[str]:
        """Folders with downloaded parts not yet extracted: the repack's own
        ("") first, then each update's, in the page's order."""
        with self.lock:
            done = {p.sub for p in g.parts if p.state == "done"}
            order = [""] + [f"{UPDATES_DIR}/{u['folder']}" for u in g.updates if u.get("folder")]
            return [s for s in order if s in done and s not in g.extracted]

    def _extract(self, g: Game) -> None:
        base = self.games_dir / g.folder
        ok = fail = 0
        try:
            for sub in self._to_extract(g):
                label = f"{sub.split('/', 1)[1]}: " if sub else ""

                def on_start(name, i, total, label=label):
                    with self.lock:
                        g.message = f"Extracting {label}{i}/{total}: {name}"

                o, f = extract_all(base / sub if sub else base, delete_after=g.delete_archives,
                                   on_set_start=on_start)
                ok, fail = ok + o, fail + f
                if not f:
                    with self.lock:
                        g.extracted.append(sub)
            with self.lock:
                g.message = f"Extracted {ok} set(s)" + (f", {fail} failed" if fail else "")
                g.state = "failed" if fail else "done"
                if fail:
                    g.error = "extraction failed; the archives are still there"
        except Exception as e:
            log_exception("extracting", e)
            with self.lock:
                g.state, g.error = "failed", f"extraction error: {e}"
        with self.lock:
            g.finished = time.time()
            self._changed()
