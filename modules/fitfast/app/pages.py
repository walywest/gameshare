"""The link grabber's page reader: any web page in, supported file links out.

It knows no site. It fetches the page's HTML once, as a plain client that says
what it is, and keeps the links that a plugin in hosts.py handles. A page that
wants a login, a captcha or a browser is reported and not worked around.

The homelab has no login and sits on a private network, so only public
addresses are fetched: otherwise anyone who can paste a link could make the
server read the router's or another machine's pages.
"""
from __future__ import annotations

import html
import http.client
import ipaddress
import re
import socket
import ssl
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from .hosts import host_for

MAX_PAGE = 4 * 1024 * 1024
_URL_RE = re.compile(r"https?://[^\s\"'<>\\`]+", re.IGNORECASE)


class PageError(Exception):
    pass


def links_in(page_html: str) -> list[str]:
    """Supported links anywhere in the HTML (hrefs, attributes, scripts, text), in order."""
    text = html.unescape(page_html).replace("\\/", "/")   # JSON in a page escapes its slashes
    out: dict[str, str] = {}
    for u in _URL_RE.findall(text):
        u = re.split(r"&quot;|[\"'<>]", u)[0].rstrip(").,;:]}")
        if host_for(u) is not None:
            out.setdefault(u.split("#", 1)[0].rstrip("/"), u)
    return list(out.values())


def check_public(url: str) -> None:
    p = urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise PageError("only http and https pages can be read")
    try:
        found = socket.getaddrinfo(p.hostname, p.port or (443 if p.scheme == "https" else 80),
                                   type=socket.SOCK_STREAM)
    except (OSError, ValueError) as e:
        raise PageError(f"can't find {p.hostname}") from e
    if not all(ipaddress.ip_address(a[4][0].split("%")[0]).is_global for a in found):
        raise PageError(f"{p.hostname} is a private address")


class _Redirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_public(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url: str) -> str:
    check_public(url)
    try:
        import certifi   # comes with curl_cffi
        ctx = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        ctx = ssl.create_default_context()
    opener = urllib.request.build_opener(_Redirects, urllib.request.HTTPSHandler(context=ctx))
    where = urlsplit(url).hostname
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; link-grabber)",
                                                   "Accept": "text/html,*/*;q=0.5"})
        with opener.open(req, timeout=20) as r:
            kind = r.headers.get_content_type()
            if not (kind.startswith("text/") or "html" in kind or "json" in kind):
                raise PageError(f"{where} sent a file ({kind}), not a page")
            body = r.read(MAX_PAGE + 1)
            if len(body) > MAX_PAGE:
                raise PageError(f"the page on {where} is too big")
            try:
                return body.decode(r.headers.get_content_charset() or "utf-8", "replace")
            except LookupError:
                return body.decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        e.close()
        raise PageError(f"{where} answered HTTP {e.code}; open it yourself and paste its links") from e
    except (OSError, ValueError, http.client.HTTPException) as e:
        raise PageError(f"couldn't read {where}: {getattr(e, 'reason', None) or e}") from e


def grab(url: str) -> list[str]:
    return links_in(fetch(url))
