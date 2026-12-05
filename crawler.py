"""Permission-aware public-page scanner and reader text extractor.

Only fetches publicly accessible HTML. Obeys robots.txt and restricts private IPs,
redirects, size, the host boundary, and request rate. No paywall/login bypass.
"""
from __future__ import annotations

import base64
import io
import hashlib
import json
from pathlib import Path
from collections import Counter
import ipaddress
import os
import re
import socket
import threading
import time
from collections import deque
from dataclasses import dataclass
from html import unescape
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode
from urllib.robotparser import RobotFileParser
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup, UnicodeDammit, NavigableString, Tag, Comment
from PIL import Image

USER_AGENT = "PageHarborArchiver/4.0 (+respect-robots; personal backups)"
MAX_HTML_BYTES = 3 * 1024 * 1024
ROBOTS_BYTES = 256 * 1024
MAX_IMAGE_BYTES = 1024 * 1024
MAX_IMAGE_PIXELS = 8_000_000
NEXT_LABEL_RE = re.compile(r"^(?:next(?:\s+page)?|下一[页頁]|下[页頁]|后页|後頁|继续阅读|繼續閱讀|[›»→])\s*[›»→>]*$", re.I)
FRACTION_RE = re.compile(r"(?<!\d)(\d{1,4})\s*[/／]\s*(\d{1,4})(?!\d)")
CHAPTER_RE = re.compile(r"(?:^\s*(?:chapter\b|ch\.\s*\d+|part\s*\d+|episode\s*\d+|volume\s*\d+|extra\b|prologue\b|epilogue\b|分卷阅读\s*\d+|第[^\s]{1,12}[章回节卷]|番外|序章))", re.I)
PAGING_RE = re.compile(r"^(?:next|next page|older|下一页|下页|下一章|下一頁|后页|後頁|\d+)$", re.I)
AVOID_LINK_RE = re.compile(r"(?:/logout|/login|/register|/cart|/checkout|/account|/admin|/search|/contact|/privacy|/terms)", re.I)
PAGE_EXT_RE = re.compile(r"\.(?:jpg|jpeg|png|webp|gif|svg|pdf|zip|rar|7z|mp3|mp4|css|js|json|xml|woff2?|ttf|otf)$", re.I)
CONTENT_SELECTORS = [
    "article", "main article", ".chapter-content", "#chapter-content", ".read-content",
    "#read-content", ".entry-content", ".post-content", ".novel-content",
    "#content", ".content", ".chapter", ".reading-content", ".read", "main",
]


class CrawlError(Exception):
    pass


class PermissionBlocked(CrawlError):
    pass


def canonical_url(raw: str) -> str:
    raw = raw.strip()
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise CrawlError("Enter a complete public HTTP or HTTPS link.")
    if parts.username or parts.password:
        raise CrawlError("URLs containing usernames or passwords are not accepted.")
    if parts.port not in (None, 80, 443):
        local_test = os.getenv("PAGEHARBOR_TEST_LOCAL") == "1" and parts.hostname in ("127.0.0.1", "localhost", "::1")
        if not local_test:
            raise CrawlError("Only the standard HTTP/HTTPS ports are supported.")
    hostname = parts.hostname.lower().rstrip(".")
    netloc = hostname if parts.port is None else f"{hostname}:{parts.port}"
    # Drop tracking parameters, keep parameters necessary for real navigation.
    clean_params = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                    if not k.lower().startswith(("utm_", "fbclid", "gclid"))]
    query = urlencode(clean_params)
    return urlunsplit((parts.scheme.lower(), netloc, parts.path or "/", query, ""))


def assert_public_url(raw: str) -> str:
    url = canonical_url(raw)
    host = urlsplit(url).hostname
    if not host:
        raise CrawlError("Invalid hostname")
    if host == "localhost" or host.endswith(".localhost"):
        if os.getenv("PAGEHARBOR_TEST_LOCAL", "") == "1":
            return url
        raise CrawlError("Local and private network addresses are not permitted.")
    try:
        ip = ipaddress.ip_address(host)
        if os.getenv("PAGEHARBOR_TEST_LOCAL") == "1" and ip.is_loopback:
            return url
        if not ip.is_global:
            raise CrawlError("Private, local, or reserved IP addresses are not permitted.")
    except ValueError:
        try:
            answers = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise CrawlError(f"Could not resolve the website: {exc}") from exc
        if not answers:
            raise CrawlError("The website does not resolve to an IP address.")
        for entry in answers:
            addr = ipaddress.ip_address(entry[4][0])
            if not addr.is_global:
                raise CrawlError("The domain resolves to a private or reserved network address.")
    return url


def same_site(a: str, b: str) -> bool:
    return urlsplit(a).hostname == urlsplit(b).hostname


class JobCache:
    """Bounded, per-job disk cache. No shared/private account cache."""
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.hits = 0
        self.sizes = {}
        self.counts = {}
        self.limits = {"html": (32 * 1024 * 1024, 500), "image": (24 * 1024 * 1024, 4000)}
        for kind in self.limits:
            files = list(self.directory.glob(kind + "-*.cache"))
            self.sizes[kind] = sum(f.stat().st_size for f in files)
            self.counts[kind] = len(files)

    def path(self, kind, key):
        return self.directory / (kind + "-" + hashlib.sha256(key.encode()).hexdigest() + ".cache")

    def get(self, kind, key):
        try:
            data = self.path(kind, key).read_bytes()
            self.hits += 1
            return data
        except FileNotFoundError:
            return None

    def put(self, kind, key, data):
        file = self.path(kind, key)
        if file.exists(): return
        byte_cap, count_cap = self.limits[kind]
        if self.sizes[kind] + len(data) > byte_cap or self.counts[kind] >= count_cap:
            return
        try:
            file.write_bytes(data)
            self.sizes[kind] += len(data)
            self.counts[kind] += 1
        except OSError:
            file.unlink(missing_ok=True)


class ImageBudget:
    """Limit distinct assets and network lookups, not repeated placements."""
    def __init__(self, asset_limit=1500, byte_limit=24*1024*1024, progress=None):
        self.asset_limit = asset_limit
        self.byte_limit = byte_limit
        self.occurrence_limit = 30000
        self.by_source = {}
        self.assets = {}
        self.failed_sources = {}
        self.failure_counts = Counter()
        self.attempts = 0
        self.saved = 0
        self.missing = 0
        self.reused = 0
        self.bytes = 0
        self.progress = progress

    def stats(self):
        return {"image_occurrences_saved": self.saved, "image_occurrences_missing": self.missing,
                "unique_image_assets": len(self.assets), "image_source_attempts": self.attempts,
                "image_reuses": self.reused, "image_bytes": self.bytes,
                "image_failure_reasons": dict(self.failure_counts),
                "image_asset_limit": self.asset_limit, "image_byte_limit": self.byte_limit,
                "image_occurrence_limit": self.occurrence_limit}

    def notify(self):
        if self.progress and (self.saved + self.missing) % 25 == 0:
            self.progress(self.stats())

    def load(self, src, base, origin, fetcher):
        key = None
        try:
            if not src: raise CrawlError("Image has no accessible source URL.")
            if src.startswith("data:image/"):
                if len(src) > MAX_IMAGE_BYTES*2 + 100: raise CrawlError("Unsupported embedded image.")
                key = "data:" + hashlib.sha256(src.encode()).hexdigest()
            else:
                key = canonical_url(urljoin(base, src))
                if not same_site(key, origin): raise CrawlError("External image host not included.")
            if self.saved >= self.occurrence_limit: raise CrawlError("Safe image placement limit reached.")
            if key in self.by_source:
                self.reused += 1
                data = self.by_source[key]
            else:
                if key in self.failed_sources: raise CrawlError(self.failed_sources[key])
                if self.attempts >= self.asset_limit:
                    raise CrawlError("Distinct image source limit reached.")
                if self.bytes >= self.byte_limit:
                    raise CrawlError("Image byte budget reached.")
                self.attempts += 1
                if src.startswith("data:image/"):
                    prefix, encoded = src.split(",",1)
                    if not prefix.endswith(";base64"): raise CrawlError("Unsupported embedded image.")
                    data = normalize_image(base64.b64decode(encoded,validate=True))
                else:
                    data = fetcher.get_image(key, origin)
                digest = hashlib.sha256(data).hexdigest()
                if digest in self.assets:
                    data = self.assets[digest]
                    self.reused += 1
                else:
                    if self.bytes + len(data) > self.byte_limit:
                        raise CrawlError("Image byte budget reached.")
                    self.assets[digest] = data
                    self.bytes += len(data)
                self.by_source[key] = data
            self.saved += 1
            self.notify()
            return data
        except (CrawlError, ValueError, TypeError) as exc:
            reason = str(exc)
            # Do not retain a huge list of failed URLs after resource limits.
            if key and len(self.failed_sources) < self.asset_limit and not reason.endswith("limit reached."):
                self.failed_sources[key] = reason
            self.missing += 1
            self.failure_counts[reason] += 1
            self.notify()
            raise CrawlError(reason) from exc


class PublicFetcher:
    def __init__(self, delay_seconds: float = 0.9, cache=None):
        self.cache = cache
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"})
        self.robot_cache = {}
        self.delay = max(0.5, delay_seconds)
        self.last_request = 0.0
        self.lock = threading.Lock()

    def _pace(self):
        with self.lock:
            remaining = self.last_request + self.delay - time.monotonic()
            if remaining > 0:
                time.sleep(remaining)
            self.last_request = time.monotonic()

    def _request(self, url: str, limit: int, is_robot: bool = False, is_image: bool = False):
        current = assert_public_url(url)
        for _ in range(5):
            if not is_robot:
                rules = self._robots(current)
                if not rules.can_fetch(USER_AGENT, current):
                    raise PermissionBlocked("robots.txt disallows this URL for the downloader.")
                crawl_delay = rules.crawl_delay(USER_AGENT) or rules.crawl_delay("*")
                if crawl_delay:
                    self.delay = max(self.delay, float(crawl_delay))
            for attempt in range(3):
                self._pace()
                try:
                    resp = self.session.get(current, timeout=(7, 25), allow_redirects=False, stream=True, headers={"Accept": "image/png,image/jpeg,image/gif,image/webp"} if is_image else None)
                except requests.RequestException as exc:
                    if attempt < 2 and isinstance(exc, (requests.Timeout, requests.ConnectionError)):
                        time.sleep(2 ** attempt); continue
                    raise CrawlError(f"Connection failed ({type(exc).__name__}); verify the URL and server availability.") from exc
                if resp.headers.get("cf-mitigated", "").lower() == "challenge":
                    resp.close()
                    raise PermissionBlocked("Cloudflare verification challenge detected. Automated access stopped.")
                if resp.status_code in (429, 500, 502, 503, 504):
                    retry_after = resp.headers.get("Retry-After", "")
                    code=resp.status_code; resp.close()
                    try: delay=float(retry_after)
                    except ValueError:
                        try: delay=(parsedate_to_datetime(retry_after)-datetime.now(timezone.utc)).total_seconds()
                        except (ValueError,TypeError,OverflowError): delay=None
                    if code == 429 and delay is None:
                        raise PermissionBlocked("HTTP 429: rate limited. No retry delay specified; try again later.")
                    if delay is not None and delay > 10:
                        raise CrawlError(f"HTTP {code}: server requests a longer retry delay; try again later.")
                    if attempt < 2:
                        time.sleep(max(2 ** attempt, delay or 0)); continue
                    raise CrawlError(f"HTTP {code}: server unavailable or rate limited after retries.")
                break
            if resp.is_redirect:
                location = resp.headers.get("Location", "")
                resp.close()
                if not location:
                    raise CrawlError("The website returned an invalid redirect.")
                nxt = assert_public_url(urljoin(current, location))
                if not same_site(url, nxt):
                    raise CrawlError("Redirects to another website are not followed.")
                current = nxt
                continue
            if resp.status_code in (401, 403):
                code = resp.status_code; resp.close()
                raise PermissionBlocked(f"HTTP {code}: site denied access; automated downloading stopped.")
            if resp.status_code == 404:
                resp.close()
                if is_robot:
                    return current, b"", 404
                raise CrawlError("Page not found (404).")
            if resp.status_code >= 400:
                code = resp.status_code
                resp.close()
                raise CrawlError(f"The website returned HTTP {code}.")
            if not is_robot:
                content_type = resp.headers.get("Content-Type", "").lower()
                if is_image and content_type.split(";")[0] not in ("image/png", "image/jpeg", "image/gif", "image/webp"):
                    resp.close()
                    raise CrawlError("Unsupported image type (safe raster images only).")
                if not is_image and content_type and not any(x in content_type for x in ("html", "text/plain", "xhtml")):
                    resp.close()
                    raise CrawlError(f"Unsupported page type: {content_type.split(';')[0]}")
            chunks, size = [], 0
            for chunk in resp.iter_content(chunk_size=64 * 1024):
                size += len(chunk)
                if size > limit:
                    resp.close()
                    raise CrawlError("The page exceeds the allowed download size.")
                chunks.append(chunk)
            raw = b"".join(chunks)
            if is_robot and (b"<html" in raw[:4096].lower() or b"<!doctype html" in raw[:4096].lower()):
                resp.close()
                raise PermissionBlocked("robots.txt returned an HTML page instead of a policy; access not verified.")
            if is_image:
                resp.close()
                return current, raw, content_type.split(";")[0]
            encoding = (resp.encoding if resp.encoding and resp.encoding.lower() not in ("iso-8859-1", "latin-1")
                        else UnicodeDammit(raw).original_encoding or "utf-8")
            resp.close()
            return current, raw, encoding
        raise CrawlError("Too many redirects.")

    def _robots(self, url: str) -> RobotFileParser:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin in self.robot_cache:
            return self.robot_cache[origin]
        robots_url = origin + "/robots.txt"
        try:
            _, raw, code = self._request(robots_url, ROBOTS_BYTES, is_robot=True)
        except PermissionBlocked as exc:
            raise PermissionBlocked(f"robots.txt access denied: {exc} Use Browser Import only for files you are authorized to save.") from exc
        except CrawlError as exc:
            # Fail closed on an unavailable or ambiguous robots policy.
            raise PermissionBlocked(f"Could not verify robots.txt: {exc} Automated access stopped.") from exc
        rp = RobotFileParser()
        rp.set_url(robots_url)
        if code == 404:
            rp.parse([])
        else:
            rp.parse(raw.decode(code, errors="replace").splitlines())
        self.robot_cache[origin] = rp
        return rp

    def get_html(self, raw_url: str):
        url = assert_public_url(raw_url)
        if not self._robots(url).can_fetch(USER_AGENT, url):
            raise PermissionBlocked("robots.txt disallows this URL for the downloader.")
        cached = self.cache.get("html", url) if self.cache else None
        if cached is not None:
            final, text = json.loads(cached)
            if not self._robots(final).can_fetch(USER_AGENT, final):
                raise PermissionBlocked("The cached page is blocked by robots.txt.")
            return final, text
        final, raw, encoding = self._request(url, MAX_HTML_BYTES)
        if final != url and not self._robots(final).can_fetch(USER_AGENT, final):
            raise PermissionBlocked("The redirected page is blocked by robots.txt.")
        # BeautifulSoup / charset_normalizer can fix mislabeled HTML.
        text = raw.decode(encoding if isinstance(encoding, str) else "utf-8", errors="replace")
        if self.cache: self.cache.put("html", url, json.dumps([final, text], ensure_ascii=False).encode())
        return final, text

    def get_image(self, raw_url: str, origin: str):
        url = assert_public_url(raw_url)
        if not same_site(url, origin):
            raise CrawlError("External image host not included.")
        if not self._robots(url).can_fetch(USER_AGENT, url):
            raise PermissionBlocked("robots.txt disallows this image.")
        cached = self.cache.get("image", url) if self.cache else None
        if cached is not None: return cached
        _, raw, _ = self._request(url, MAX_IMAGE_BYTES, is_image=True)
        data = normalize_image(raw)
        if self.cache: self.cache.put("image", url, data)
        return data


def normalize_image(raw):
    if len(raw) > MAX_IMAGE_BYTES:
        raise CrawlError("Image exceeds the one-megabyte source limit.")
    try:
        with Image.open(io.BytesIO(raw)) as picture:
            if picture.width * picture.height > MAX_IMAGE_PIXELS:
                raise CrawlError("Image exceeds the safe pixel limit.")
            if picture.format not in ("PNG", "JPEG", "GIF", "WEBP"):
                raise CrawlError("Unsupported raster image format.")
            picture.thumbnail((1600, 1600))
            out = io.BytesIO()
            picture.convert("RGBA").save(out, format="PNG", optimize=True)
            data = out.getvalue()
            if len(data) > MAX_IMAGE_BYTES:
                raise CrawlError("Converted image exceeds the size limit.")
            return data
    except CrawlError:
        raise
    except Exception as exc:
        raise CrawlError("Invalid or unreadable image.") from exc


@dataclass
class Page:
    id: int
    title: str
    url: str
    kind: str = "page"

    def to_dict(self):
        return {"id": self.id, "title": self.title, "url": self.url, "kind": self.kind}


def extract_links(html: str, origin: str, base: str):
    soup = BeautifulSoup(html, "html.parser")
    output, seen = [], set()
    for link in soup.select("a[href]"):
        href = link.get("href", "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
            continue
        try:
            url = canonical_url(urljoin(base, href))
        except Exception:
            continue
        if not same_site(url, origin) or PAGE_EXT_RE.search(urlsplit(url).path):
            continue
        if AVOID_LINK_RE.search(urlsplit(url).path):
            continue
        if url in seen:
            continue
        seen.add(url)
        label = link.get_text(" ", strip=True) or link.get("title", "") or urlsplit(url).path.rsplit("/", 1)[-1]
        label = re.sub(r"\s+", " ", label).strip()[:160]
        if not label:
            continue
        is_chapter = bool(CHAPTER_RE.search(label))
        is_pager = bool(PAGING_RE.search(label))
        output.append({"url": url, "title": label, "kind": "chapter" if is_chapter else "page", "pager": is_pager})
    return output


def discover(url: str, max_pages: int, depth: int, progress, cache=None, quick=False):
    url = canonical_url(url)
    fetcher = PublicFetcher(cache=cache)
    _, root_html = fetcher.get_html(url)
    soup = BeautifulSoup(root_html, "html.parser")
    name = soup.title.get_text(" ", strip=True)[:160] if soup.title else urlsplit(url).hostname
    direct = extract_links(root_html, url, url)
    chapters = [x for x in direct if x["kind"] == "chapter"]
    if quick:
        items = direct[:max_pages]
        pages = [Page(i+1, item["title"], item["url"], item["kind"]) for i,item in enumerate(items)]
        if not pages: pages = [Page(1,name,url)]
        progress("Direct links found",100)
        return name,pages,"direct-links"
    # Chapter-directory mode prioritizes reading links and limited index pagination,
    # rather than wandering into homepages, profiles, and unrelated sections.
    if len(chapters) >= 3:
        found = {x["url"]: x for x in chapters}
        index_pages = {url}
        queue = deque([(x["url"], 1) for x in direct if x["pager"] and x["kind"] != "chapter"])
        while queue and len(index_pages) < min(12, depth + 1):
            next_url, level = queue.popleft()
            if next_url in index_pages or level > depth:
                continue
            try:
                _, html = fetcher.get_html(next_url)
                index_pages.add(next_url)
                for row in extract_links(html, url, next_url):
                    if row["kind"] == "chapter":
                        found.setdefault(row["url"], row)
                    elif row["pager"] and level + 1 <= depth:
                        queue.append((row["url"], level + 1))
            except CrawlError:
                continue
            progress("Scanning chapter indexes", min(80, int(len(index_pages) * 8)))
        items = list(found.values())[:max_pages]
        pages = [Page(i + 1, item["title"], item["url"], item["kind"]) for i, item in enumerate(items)]
        progress("Found chapter links", 100)
        return name, pages, "chapter-directory"

    # Normal website mode: bounded breadth-first search, same-host only.
    visited = set()
    discovered = {url: {"title": name, "url": url, "kind": "page"}}
    queue = deque([(url, 0, root_html)])
    while queue and len(visited) < max_pages:
        current, level, prefetched = queue.popleft()
        if current in visited:
            continue
        visited.add(current)
        if level > depth:
            continue
        try:
            html = prefetched if prefetched is not None else fetcher.get_html(current)[1]
        except CrawlError:
            continue
        for row in extract_links(html, url, current):
            link = row["url"]
            if link not in discovered and len(discovered) < max_pages:
                discovered[link] = row
            if link not in visited and level < depth and len(visited) + len(queue) < max_pages:
                queue.append((link, level + 1, None))
        progress(f"Scanning linked pages ({len(visited)} visited)", min(95, int(95 * len(visited) / max_pages)))
    pages = [Page(i + 1, row["title"], row["url"], row.get("kind", "page"))
             for i, row in enumerate(discovered.values())]
    progress("Scan complete", 100)
    return name, pages, "website"


def extract_reader(html: str, fallback_title: str):
    soup = BeautifulSoup(html, "html.parser")
    for bad in soup.select("script,style,noscript,iframe,form,svg,footer,header,nav,aside,.advertisement,.ads,.ad,.share,.breadcrumbs,.pagination"):
        bad.decompose()
    title_node = soup.select_one("h1") or soup.select_one("h2") or soup.title
    title = title_node.get_text(" ", strip=True) if title_node else fallback_title
    candidates = []
    for selector in CONTENT_SELECTORS:
        for node in soup.select(selector)[:8]:
            text = node.get_text("\n", strip=True)
            if len(text) > 100:
                candidates.append((len(text), node, selector))
        if candidates and selector not in ("#content", ".content", ".chapter", "main"):
            break
    if candidates:
        # Prefer the most substantial relevant content container.
        _, content_node, _ = max(candidates, key=lambda row: row[0])
    else:
        content_node = soup.body or soup
    for bad in content_node.select("button, form, script, style, .navigation, .pager, .footer"):
        bad.decompose()
    raw_lines = content_node.get_text("\n", strip=True).splitlines()
    lines = []
    for line in raw_lines:
        clean = unescape(line).strip()
        if not clean:
            continue
        if clean in ("上一章", "下一章", "返回目录", "回目录", "目录", "首页"):
            continue
        if lines and clean == lines[-1]:
            continue
        lines.append(clean)
    if lines and lines[0] == title:
        lines.pop(0)
    content = "\n\n".join(lines)
    return title.strip() or fallback_title, content


def pagination_info(html, base, origin):
    """Return visible page fraction and an explicit, unambiguous next-page link."""
    soup = BeautifulSoup(html, "html.parser")
    counters = set()
    # Prefer counters in headings, page navigation, or isolated short text nodes.
    for node in soup.select("h1,h2,title,nav,.pagination,.pager,.page-info,.page-count,[class*=pagination],[class*=pager]"):
        text = node.get_text(" ", strip=True)
        if len(text) <= 300:
            for match in FRACTION_RE.finditer(text):
                a, b = map(int, match.groups())
                if 1 <= a <= b <= 1000:
                    counters.add((a,b))
    if not counters:
        for node in soup.find_all(string=True):
            text = str(node).strip()
            m = FRACTION_RE.fullmatch(text)
            if m and 1 <= int(m[1]) <= int(m[2]) <= 1000:
                counters.add((int(m[1]),int(m[2])))
    counter = next(iter(counters)) if len(counters) == 1 else None
    if counter and counter[0] == counter[1]:
        return counter, None, None
    next_links = set()
    number_links = set()
    for node in soup.select("a[href],link[href][rel~=next]"):
        label = node.get_text(" ", strip=True) or node.get("aria-label", "") or node.get("title", "")
        label = re.sub(r"\s+", " ", label).strip()
        rel = node.get("rel", [])
        rel = rel.split() if isinstance(rel, str) else rel
        explicit = bool(NEXT_LABEL_RE.fullmatch(label) or "next" in rel)
        if re.search(r"下一章|下章|next chapter|next article", label, re.I):
            continue
        numbered = bool(counter and label == str(counter[0]+1) and node.find_parent(lambda tag: tag.name == "nav" or any(re.search(r"pag(?:e|er|ination)", str(c), re.I) for c in tag.get("class", []))))
        if not (explicit or numbered):
            continue
        try:
            nxt = canonical_url(urljoin(base, node["href"]))
        except (CrawlError, ValueError):
            continue
        if not same_site(origin, nxt) or AVOID_LINK_RE.search(urlsplit(nxt).path) or PAGE_EXT_RE.search(urlsplit(nxt).path):
            continue
        if explicit: next_links.add(nxt)
        if numbered: number_links.add(nxt)
    choices = next_links or number_links
    if len(choices) > 1:
        return counter, None, "Multiple different next-page links; no guess was made."
    if choices:
        return counter, next(iter(choices)), None
    if counter and counter[0] < counter[1]:
        return counter, None, "Page counter indicates missing continuation, but no supported next-page link was found."
    return counter, None, None


def extract_reader_rich(html, fallback_title, base, origin, fetcher, image_budget):
    """Extract reading blocks in order, replacing images with safe raster assets."""
    soup = BeautifulSoup(html, "html.parser")
    for bad in soup.select("script,style,noscript,iframe,form,svg,footer,header,nav,aside,.advertisement,.ads,.ad,.share,.breadcrumbs,.pagination,.navigation,.pager,button"):
        bad.decompose()
    title_node = soup.select_one("h1") or soup.select_one("h2") or soup.title
    title = title_node.get_text(" ", strip=True) if title_node else fallback_title
    candidates=[]
    for selector in CONTENT_SELECTORS:
        for node in soup.select(selector)[:8]:
            size = len(node.get_text(" ", strip=True)) + 25 * len(node.find_all("img"))
            if size > 100: candidates.append((size,node))
        if candidates and selector not in ("#content", ".content", ".chapter", "main"): break
    content_node = max(candidates,key=lambda row:row[0])[1] if candidates else (soup.body or soup)
    blocks=[]; line=[]; warnings=[]; images=0
    def flush():
        nonlocal line
        if line:
            if any(isinstance(x,dict) or x.strip() for x in line):
                blocks.append(line)
            line=[]
    def visit(node):
        nonlocal images
        if isinstance(node,Comment): return
        if isinstance(node,NavigableString):
            if node.parent and node.parent.name in ("script","style"): return
            line.append(re.sub(r"\s+", " ", str(node)))
            return
        if not isinstance(node,Tag): return
        if node.name in ("h1","h2","title") and node.get_text(" ",strip=True)==title: return
        if node.name == "a" and (NEXT_LABEL_RE.fullmatch(node.get_text(" ",strip=True)) or node.get_text(" ",strip=True) in ("上一章","下一章","返回目录","回目录","目录","首页")): return
        if node.name == "br": flush(); return
        if node.name == "img":
            alt=str(node.get("alt", "")).strip()[:160]
            src=next((node.get(k) for k in ("data-src","data-original","data-lazy-src","src") if node.get(k)),None)
            try:
                data = image_budget.load(src, base, origin, fetcher)
                images += 1
                line.append({"data":data,"alt":alt})
            except (CrawlError, ValueError, TypeError) as exc:
                warning = "Inline image not saved: "+str(exc)
                if warning not in warnings: warnings.append(warning)
                line.append("[Image unavailable" + (": "+alt if alt else "") + "]")
            return
        block = node.name in ("p","div","section","article","main","li","blockquote","h1","h2","h3","pre","tr")
        if block: flush()
        for child in node.children: visit(child)
        if block: flush()
    visit(content_node);flush()
    # Keep image positions and do not guess missing characters or pinyin.
    text="\n\n".join("".join(x if isinstance(x,str) else ("[Image: "+x["alt"]+"]" if x["alt"] else "[Image]") for x in b).strip() for b in blocks)
    if re.search(r"[\u3400-\u9fff]",text) and re.search(r"[\u3400-\u9fff][A-Za-z]+[\u3400-\u9fff]",text):
        warnings.append("Mixed Chinese/Roman letters detected; source preserved without guessing.")
    if "\ufffd" in text: warnings.append("Replacement characters detected; source encoding may be incomplete.")
    return title.strip() or fallback_title, text, blocks, images, warnings
