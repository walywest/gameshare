"""Scrape a fitgirl-repacks.site game page for its part links.

FitGirl posts list the FuckingFast mirror as inline anchors in the exact form
    https://fuckingfast.co/<id>#<Game>_--_fitgirl-repacks.site_--_.partNN.rar
and the DataNodes mirror as
    https://datanodes.to/<id>/<Game>_--_fitgirl-repacks.site_--_.partNN.rar
so scraping is just: load the page past Cloudflare, grab both kinds of anchor,
natural-sort by part number, dedupe, and pair each FuckingFast part with the
DataNodes copy of the same file (pair_mirrors), which is its fallback.

Game updates
------------
Many posts also have a "Game Updates – Direct Links only" box: updates made by
others (scene, ElAmigos, cs.rin.ru) to apply over the installed repack. They
are not part of the repack, so their links are kept out of the package's
links and returned apart (parse_updates): one entry per update, in page order,
with the words FitGirl puts between them ("or", "and then"), since the box
mixes alternatives and steps. Entries on a host with a plugin are "direct"
and can be downloaded; most sit behind a link protector (filecrypt.cc,
keeplinks.org), which only a person in a browser gets through. A box inside a
spoiler belongs to an older build kept on the page (No Man's Sky's Windows 7
one), not to this repack: its links are left out of the package as well, but
it's not returned.
"""
from __future__ import annotations
import html
import re
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit

from camoufox.sync_api import Camoufox

from .hosts import host_for

FITGIRL_HOST_RE = re.compile(r"^https?://(www\.)?fitgirl-repacks\.site/", re.IGNORECASE)
FF_HREF_RE = re.compile(r"https?://fuckingfast\.co/[A-Za-z0-9]+", re.IGNORECASE)
DN_HREF_RE = re.compile(r"https?://(?:www\.)?datanodes\.to/[A-Za-z0-9]+/[^\s\"'<>#?]+", re.IGNORECASE)
_PART_RE = re.compile(r"\.part(\d+)\.", re.IGNORECASE)
_INVALID_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class ScrapeError(Exception):
    pass


class ScrapeResult:
    """Links plus the game title parsed from the page (used for the subfolder),
    and each link's fallback copies on other hosts (link -> [mirror, ...]).
    ``updates`` are the post's game updates (parse_updates), ``release`` the
    post's heading as written, which names the repack's version."""
    __slots__ = ("links", "title", "mirrors", "updates", "release")

    def __init__(self, links: list[str], title: str | None, mirrors: dict[str, list[str]] | None = None,
                 updates: list[dict] | None = None, release: str | None = None):
        self.links = links
        self.title = title
        self.mirrors = mirrors or {}
        self.updates = updates or []
        self.release = release


def is_fitgirl_url(url: str) -> bool:
    return bool(FITGIRL_HOST_RE.match(url.strip()))


def link_name(url: str) -> str:
    """The file name a link carries without a request: FuckingFast's fragment,
    DataNodes' last path segment. Empty when it carries none."""
    if "#" in url:
        return url.split("#", 1)[1]
    if DN_HREF_RE.match(url):
        return unquote(url.split("?", 1)[0].rstrip("/").rsplit("/", 1)[1])
    return ""


# Which copy of a file to try first: FuckingFast resolves in ~0.3s without a
# browser, DataNodes takes a browser and ~30s.
_PREFERENCE = ("fuckingfast.co", "datanodes.to")


def pair_mirrors(links: list[str]) -> tuple[list[str], dict[str, list[str]]]:
    """Group links to the same file on different hosts, by file name.

    Returns (one link per file, in order; {that link: [its other copies]}).
    The first copy is the preferred host's. Links that carry no name stand
    alone.
    """
    groups: dict[str, list[str]] = {}
    order: list[str] = []
    for u in links:
        key = link_name(u).lower() or u
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(u)

    def rank(u: str) -> int:
        host = u.split("/", 3)[2].lower().removeprefix("www.") if u.count("/") >= 2 else ""
        return _PREFERENCE.index(host) if host in _PREFERENCE else len(_PREFERENCE)

    primaries, mirrors = [], {}
    for key in order:
        copies = sorted(groups[key], key=rank)
        primaries.append(copies[0])
        if len(copies) > 1:
            mirrors[copies[0]] = copies[1:]
    return primaries, mirrors


def order_links(links: list[str]) -> tuple[list[str], dict[str, list[str]]]:
    """A package's links in part order, one per file, with each file's copies
    on other hosts (pair_mirrors)."""
    return pair_mirrors(sorted(links, key=_base_and_part))


def _base_and_part(url: str) -> tuple[str, int]:
    """Split a link's file name into (base_set_name, part_number).

    A repack can contain several archive sets (main game + bonus content);
    grouping by base name keeps each set contiguous instead of interleaving
    them by part number.
    """
    frag = link_name(url) or url
    m = _PART_RE.search(frag)
    part = int(m.group(1)) if m else 0
    base = frag[: m.start()] if m else frag
    return (base.lower(), part)


def _clean_title(raw: str) -> str | None:
    if not raw:
        return None
    # Strip common WordPress suffixes: " - FitGirl Repacks", " – FitGirl Repacks"
    t = re.split(r"\s+[-–—]\s+FitGirl", raw, maxsplit=1)[0].strip()
    t = _INVALID_CHARS.sub("_", t).strip("._- ")
    return t or None


# ── game updates ──────────────────────────────────────────────────────────────

_UPDATES_HEAD_RE = re.compile(r"^\s*game\s+updates?\b", re.IGNORECASE)
_SOURCE_RE = re.compile(r"\(\s*source\s*:\s*([^)]*)\)?", re.IGNORECASE)
_JOINERS = ("or", "and then", "then", "and")
_GENERIC_NAME_RE = re.compile(r"^(?:fc\s+)?(?:mirror|link|here|download)s?\b", re.IGNORECASE)
_PARTS_SUFFIX_RE = re.compile(r"\s*\(\d+\s+parts?\)\s*$", re.IGNORECASE)
_SET_SUFFIX_RE = re.compile(r"(?:\.part\d+)?\.(?:rar|zip|7z|exe|bin)$", re.IGNORECASE)
_BREAKS = {"br", "li", "p", "ul", "ol", "tr"}
MAX_UPDATES = 30
MAX_UPDATE_LINKS = 60


class _UpdatesParser(HTMLParser):
    """Collects the tokens of every "Game Updates" box on a page.

    A box is what follows an <h3> naming game updates: the <div> right after
    it when there is one (FitGirl's green box; the "Discussion" link below it
    is not an update), else everything up to the next <h3>. Tokens are
    ("text", str), ("a", href, text) and ("br",) for a line or item break.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.divs: list[bool] = []          # one per open <div>: is it a spoiler
        self.sections: list[tuple[bool, list]] = []   # (inside a spoiler, tokens)
        self._h3: list[str] | None = None   # text of the <h3> being read
        self._tokens: list | None = None    # the box being read
        self._box_depth: int | None = None  # div depth of its box, once inside one
        self._fresh = False                 # nothing read since its <h3> yet
        self._a: tuple[str, list[str]] | None = None

    def _end_section(self) -> None:
        self._tokens = self._box_depth = self._a = None
        self._fresh = False

    def handle_starttag(self, tag, attrs):
        if tag == "div":
            cls = (dict(attrs).get("class") or "").split()
            self.divs.append("su-spoiler" in cls)
            if self._tokens is not None and self._fresh:
                self._box_depth = len(self.divs)
            self._fresh = False
            return
        if tag == "h3":
            self._end_section()
            self._h3 = []
            return
        if self._tokens is None:
            return
        if tag == "a":
            self._fresh = False
            self._a = ((dict(attrs).get("href") or "").strip(), [])
        elif tag in _BREAKS:
            self._tokens.append(("br",))

    def handle_endtag(self, tag):
        if tag == "div":
            depth = len(self.divs)
            if self.divs:
                self.divs.pop()
            if self._box_depth is not None and depth <= self._box_depth:
                self._end_section()
            return
        if tag == "h3" and self._h3 is not None:
            text = " ".join("".join(self._h3).split())
            self._h3 = None
            if _UPDATES_HEAD_RE.search(text):
                self._tokens = []
                self.sections.append((any(self.divs), self._tokens))
                self._fresh = True
            return
        if self._tokens is None:
            return
        if tag == "a" and self._a is not None:
            href, text = self._a
            self._a = None
            self._tokens.append(("a", href, " ".join("".join(text).split())))
        elif tag in _BREAKS:
            self._tokens.append(("br",))

    def handle_data(self, data):
        if self._h3 is not None:
            self._h3.append(data)
            return
        if self._tokens is None:
            return
        if self._a is not None:
            self._a[1].append(data)
            return
        text = " ".join(data.split())
        if text:
            self._fresh = False
            self._tokens.append(("text", text))


def _set_name(url: str) -> str:
    """A link's file name without its part number and extension: the name of
    the archive set it belongs to."""
    name = link_name(url) or unquote(urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1])
    return _SET_SUFFIX_RE.sub("", name) or name


def _link_key(url: str) -> str:
    """The key a page link is deduplicated by (FuckingFast's without its name)."""
    m = FF_HREF_RE.match(url) or DN_HREF_RE.match(url)
    return m.group(0) if m else url


def _entries(tokens: list) -> list[dict]:
    """One box's tokens as update entries, in page order.

    An entry is {key, name, source, join, direct, links}: ``join`` is the word
    FitGirl put before it ("or", "and then"), ``direct`` that its links are on
    a host with a plugin. A direct entry is one archive set: its parts, listed
    one per line under a line of text naming the update, are one entry, named
    by that text. Anything else is one link per entry (a protector's page),
    plus the mirrors written after it as "| <a>FC Mirror</a>".
    """
    entries: list[dict] = []
    cur: dict | None = None     # the entry a "(Source: …)" or "| mirror" belongs to
    words: list[str] = []       # text since the last entry: the next one's name
    join = ""
    want_source = mirror = False

    def new(name: str, direct: bool, link: str, key: str) -> dict:
        nonlocal join, words
        e = {"key": key, "name": name[:200], "source": "", "join": join, "direct": direct, "links": [link]}
        entries.append(e)
        join, words = "", []
        return e

    for tok in tokens:
        if tok[0] == "br":
            mirror = False
            continue
        if tok[0] == "text":
            text = tok[1]
            m = _SOURCE_RE.search(text)
            if m:
                src = m.group(1).strip()
                if cur is not None and src:
                    cur["source"] = src[:80]
                want_source = not src          # "(Source: <a>ElAmigos</a>)"
                text = text[:m.start()] + " " + text[m.end():]
            if "|" in text:
                mirror = cur is not None
                text = text.replace("|", " ")
            text = text.strip()
            if text.count("(") != text.count(")"):   # the leftovers of "(Source: <a>…</a>)"
                text = text.strip(" ()").strip()
            word = text.lower().strip(" .,:;-–")
            if word in _JOINERS:
                join, cur = word, None
            elif re.search(r"[A-Za-z0-9]{2}", text):
                words.append(text)
            continue
        _, href, text = tok
        if want_source:
            want_source = False
            if cur is not None and text:
                cur["source"] = text[:80]
            continue
        if not href.lower().startswith(("http://", "https://")) or text.lower().startswith("discussion"):
            continue
        if host_for(href) is not None:      # a host with a plugin: downloadable
            name = _set_name(href)
            key = "set:" + name.lower()
            same = next((e for e in entries if e["key"] == key), None)
            if same is None:
                cur = new(" ".join(words) or name, True, href, key)
                cur["set"] = name
            elif href not in same["links"] and len(same["links"]) < MAX_UPDATE_LINKS:
                same["links"].append(href)
                cur = same
            continue
        if mirror and cur is not None and not cur["direct"]:
            if href not in cur["links"]:
                cur["links"].append(href)
            mirror = False
            continue
        name = _PARTS_SUFFIX_RE.sub("", text).strip()
        if not name or _GENERIC_NAME_RE.match(name):
            name = " ".join(words) or name or urlsplit(href).netloc
        cur = new(name, False, href, href)
    return entries[:MAX_UPDATES]


def parse_updates(page_html: str) -> tuple[list[dict], set[str]]:
    """The post's game updates, and the keys (_link_key) of every link in any
    update box, which are not part of the repack itself.

    Boxes inside a spoiler belong to an older build kept on the page: their
    links are left out of the repack, but they aren't returned.
    """
    start = page_html.find("<article")
    end = page_html.find("</article>", start + 1) if start >= 0 else -1
    if start >= 0 and end > start:
        page_html = page_html[start:end]
    p = _UpdatesParser()
    try:
        p.feed(page_html)
        p.close()
    except Exception:          # a malformed page costs the updates, never the scrape
        return [], set()
    updates: list[dict] = []
    skip: set[str] = set()
    for in_spoiler, tokens in p.sections:
        entries = _entries(tokens)
        for e in entries:
            skip.update(_link_key(u) for u in e["links"])
        if not in_spoiler:
            updates.extend(entries)
    return updates[:MAX_UPDATES], skip


def _collect_links(page, links: list[str], seen: set[str]) -> None:
    """Append any new FuckingFast and DataNodes anchors on ``page`` into ``links`` (deduped)."""
    hrefs = page.eval_on_selector_all(
        "a[href*='fuckingfast'], a[href*='datanodes']",
        "els => els.map(e => e.href)",
    )
    for h in hrefs:
        m = FF_HREF_RE.match(h) or DN_HREF_RE.match(h)
        if not m:
            continue
        clean = h if "#" in h else m.group(0)
        key = clean.split("#", 1)[0]
        if key in seen:
            continue
        seen.add(key)
        links.append(clean)


def _scrape_once(page_url: str, timeout_ms: int) -> tuple[list[str], str | None, list[dict], str | None]:
    """One browser session. Returns whatever links, title, updates and
    release (the heading as written) it captured.

    Grabs the links the instant the page's DOM is ready — before any extra
    waits or clicks — so an intermittent post-load browser crash (common with
    these ad-heavy pages in headless mode) can't discard data we already have.
    A crash after we've collected the links is swallowed; the caller decides
    whether an empty result is worth retrying.
    """
    links: list[str] = []
    seen: set[str] = set()
    title: str | None = None
    updates: list[dict] = []
    release: str | None = None
    try:
        with Camoufox(headless=True, humanize=False, geoip=False) as browser:
            page = browser.new_page()
            page.goto(page_url, wait_until="domcontentloaded", timeout=timeout_ms)

            # The update boxes first: their links are not part of the repack,
            # so marking them seen keeps them out of the package.
            try:
                updates, skip = parse_updates(page.content())
                seen.update(skip)
            except Exception:
                updates = []

            # Primary grab: the part links are static anchors present on load.
            _collect_links(page, links, seen)

            # Game title from the H1 (falls back to <title>).
            try:
                release = " ".join((page.eval_on_selector("h1.entry-title", "e => e.textContent") or "").split()) or None
                title = _clean_title(release or "")
            except Exception:
                title = None
            if not title:
                try:
                    title = _clean_title(page.title())
                except Exception:
                    title = None

            # Best-effort: expand collapsible spoiler sections in case a repack
            # hides extra archive sets, then re-collect. Never fatal — we already
            # have the primary links, and clicking can destabilise the browser.
            try:
                page.eval_on_selector_all(
                    ".su-spoiler-title, .su-spoiler",
                    "els => els.forEach(e => { try { e.click(); } catch (_) {} })",
                )
                page.wait_for_timeout(500)
                _collect_links(page, links, seen)
            except Exception:
                pass
    except Exception:
        # A late browser/driver crash is only a problem if we got nothing.
        if not links:
            raise
    return links, title, updates, release


_ANCHOR_RE = re.compile(
    r"""href\s*=\s*["'](https?://(?:fuckingfast\.co|(?:www\.)?datanodes\.to)/[^"'\s>]+)["']""",
    re.IGNORECASE)
_NO_LINKS = ("No FuckingFast or DataNodes links found on that page. Make sure it's a game "
             "repack page (not the homepage or an 'upcoming' post).")
_H1_RE = re.compile(r'<h1[^>]*class="[^"]*entry-title[^"]*"[^>]*>(.*?)</h1>',
                    re.IGNORECASE | re.DOTALL)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")


def _html_text(fragment: str) -> str:
    return html.unescape(_TAG_RE.sub("", fragment)).strip()


def fast_scrape(page_url: str, timeout: float = 30.0) -> ScrapeResult:
    """Scrape without a browser. The part links are static anchors (spoiler
    sections are only hidden with CSS), so one Chrome-TLS GET is enough when
    Cloudflare isn't challenging. Raises ScrapeError; callers fall back to the
    browser scrape."""
    from .resolver import http_session

    page_url = page_url.strip()
    if not is_fitgirl_url(page_url):
        raise ScrapeError("Not a fitgirl-repacks.site URL")
    try:
        r = http_session().get(page_url, timeout=timeout)
    except Exception as e:
        raise ScrapeError(f"fast scrape: {type(e).__name__}: {e}") from e
    if r.status_code != 200 or r.headers.get("cf-mitigated"):
        raise ScrapeError(f"fast scrape: HTTP {r.status_code}")
    text = r.text or ""
    return parse_page(text)


def parse_page(text: str) -> ScrapeResult:
    """A FitGirl post's HTML as a ScrapeResult (the browserless path)."""
    updates, skip = parse_updates(text)
    links: list[str] = []
    seen: set[str] = set(skip)          # update links are not part of the repack
    for raw in _ANCHOR_RE.findall(text):
        h = html.unescape(raw)
        m = FF_HREF_RE.match(h) or DN_HREF_RE.match(h)
        if not m:
            continue
        key = m.group(0)
        if key in seen:
            continue
        seen.add(key)
        links.append(h if "#" in h else key)
    if not links:
        raise ScrapeError(_NO_LINKS)
    links.sort(key=_base_and_part)
    links, mirrors = pair_mirrors(links)
    title = release = None
    for rx in (_H1_RE, _TITLE_RE):
        mt = rx.search(text)
        if mt:
            heading = " ".join(_html_text(mt.group(1)).split())
            title = _clean_title(heading)
            if title:
                release = heading if rx is _H1_RE else None
                break
    return ScrapeResult(links, title, mirrors, updates, release)


def scrape_fitgirl_page(page_url: str, timeout_ms: int = 60_000,
                        attempts: int = 2) -> ScrapeResult:
    """Return the sorted, de-duplicated FuckingFast links on a FitGirl repack
    post plus the parsed game title. Raises ScrapeError on failure."""
    page_url = page_url.strip()
    if not is_fitgirl_url(page_url):
        raise ScrapeError("Not a fitgirl-repacks.site URL")

    links: list[str] = []
    title: str | None = None
    updates: list[dict] = []
    release: str | None = None
    last_err: Exception | None = None
    # Retry once: the browser can crash before we capture anything. Callers
    # that already enforce a hard timeout (app/scrape_proc.py) pass attempts=1
    # and retry the whole process instead, which halves the worst-case wait and
    # cannot retry inside a wedged process.
    for _attempt in range(attempts):
        try:
            links, title, updates, release = _scrape_once(page_url, timeout_ms)
        except Exception as e:
            last_err = e
            continue
        if links:
            break

    if not links:
        if last_err is not None:
            raise ScrapeError(f"Failed to load page: {last_err}") from last_err
        raise ScrapeError(_NO_LINKS)

    links.sort(key=_base_and_part)
    links, mirrors = pair_mirrors(links)
    return ScrapeResult(links, title, mirrors, updates, release)


def game_title_from_links(links: list[str]) -> str | None:
    """Best-effort game name from the shared filename prefix in the fragments."""
    for l in links:
        if "#" in l:
            frag = l.split("#", 1)[1]
            frag = re.split(r"_--_", frag)[0]  # "Game_--_fitgirl..." -> "Game"
            if frag and "bonus" not in frag.lower() and "optional" not in frag.lower():
                name = frag.replace("_", " ").strip()
                if name:
                    return name
    return None
