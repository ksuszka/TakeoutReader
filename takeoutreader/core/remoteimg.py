"""
One-time download of remote images referenced by HTML bodies.

Newsletters usually reference their images on the sender's servers. The
archive blocks all network access (CSP in every html/NNNNN.html), so such
images show as empty boxes. With ``--fetch-images`` this step downloads
every remote image once, stores it in ``output_dir/img/`` (deduplicated by
URL), rewrites the references to the local copies and relaxes the CSP to
allow local files only. The archive stays fully offline afterwards.

Privacy note: downloading sends one request per image to the sender's
servers (they may register the mails as "opened"). Obvious tracking pixels
(1x1 / 0x0 images) are skipped.

Results are cached in ``img/_map.json`` so re-running (or re-exporting into
the same folder) never downloads the same URL twice. Failed URLs are
remembered too (reason in img/_status.json); retry them with

    python -m takeoutreader.core.remoteimg <Mail_Archive folder> --retry

"""

from __future__ import annotations

import concurrent.futures as cf
import gzip
import hashlib
import html as html_mod
import json
import os
import random
import re
import socket
import threading
import time
import urllib.parse
import urllib.request

TIMEOUT = 20
MAX_BYTES = 15 * 1024 * 1024
WORKERS = 16          # servers fetched in parallel
HOST_DELAY = 1.0      # seconds between two requests to the same server
MAX_RETRIES = 4       # extra attempts after 429/503
BREAKER = 25          # give up a server after this many failures in a row...
TIMEOUT_BREAKER = 5   # ...or this many timeouts in a row (if nothing worked)
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/140.0 Safari/537.36")

CSP_OFFLINE = "img-src data:;"
CSP_LOCAL = "img-src data: file:;"

_IMG_TAG = re.compile(r'<img\b[^>]*>', re.I)
_IMG_SRC = re.compile(r'\bsrc\s*=\s*(["\']?)(https?://[^"\'\s>]+)\1', re.I)
_PIXEL = re.compile(r'\b(?:width|height)\s*=\s*["\']?[01](?:px)?["\'\s>/]', re.I)
_CSS_URL = re.compile(r'url\(\s*(["\']?)(https?://[^"\')\s]+)\1\s*\)', re.I)
_BG_ATTR = re.compile(r'\bbackground\s*=\s*(["\']?)(https?://[^"\'\s>]+)\1', re.I)

_EXT = {
    "image/jpeg": ".jpg", "image/jpg": ".jpg", "image/pjpeg": ".jpg", "image/png": ".png",
    "image/gif": ".gif", "image/webp": ".webp", "image/svg+xml": ".svg", "image/bmp": ".bmp",
    "image/x-icon": ".ico", "image/vnd.microsoft.icon": ".ico", "image/avif": ".avif",
    "image/tiff": ".tif",
}


def _sniff(data: bytes) -> str | None:
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:2] == b"BM":
        return ".bmp"
    head = data[:300].lstrip().lower()
    if head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in data[:1000].lower()):
        return ".svg"
    return None


def urls_in_html(doc: str) -> set[str]:
    """Remote image URLs in one document (tracking pixels excluded)."""
    found: set[str] = set()
    for tag in _IMG_TAG.findall(doc):
        m = _IMG_SRC.search(tag)
        if m and not _PIXEL.search(tag):
            found.add(m.group(2))
    for rx in (_CSS_URL, _BG_ATTR):
        for m in rx.finditer(doc):
            found.add(m.group(2))
    return found


def collect_urls(html_dir: str) -> dict[str, list[str]]:
    """URL -> list of html file names referencing it."""
    refs: dict[str, list[str]] = {}
    for fn in sorted(os.listdir(html_dir)):
        if not fn.endswith(".html"):
            continue
        try:
            with open(os.path.join(html_dir, fn), encoding="utf-8", errors="replace") as f:
                doc = f.read()
        except OSError:
            continue  # e.g. removed/locked by an antivirus (malicious mail)
        for u in urls_in_html(doc):
            refs.setdefault(u, []).append(fn)
    return refs


def _download(url: str, img_dir: str) -> tuple[str, str | None, str]:
    """Fetch one URL. Returns (url, local file name or None, status)."""
    real = html_mod.unescape(url)
    try:
        req = urllib.request.Request(real, headers={"User-Agent": USER_AGENT,
                                                    "Accept": "image/*,*/*;q=0.5"})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            data = r.read(MAX_BYTES + 1)
            ctype = (r.headers.get_content_type() or "").lower()
            if r.headers.get("Content-Encoding", "").lower() == "gzip":  # sent even if not asked for
                data = gzip.decompress(data)
        if len(data) > MAX_BYTES:
            return url, None, "too large"
        ext = _sniff(data) or (_EXT.get(ctype) if ctype.startswith("image/") else None)
        if not ext or not data:
            return url, None, f"not an image ({ctype or '?'})"
        name = hashlib.sha1(url.encode("utf-8")).hexdigest()[:20] + ext
        with open(os.path.join(img_dir, name), "wb") as f:
            f.write(data)
        return url, name, "ok"
    except Exception as e:  # HTTP errors, DNS, timeouts, TLS...
        msg = str(getattr(e, "code", "") or getattr(e, "reason", "") or e)
        return url, None, msg[:80]


def _host(url: str) -> str:
    return (urllib.parse.urlsplit(html_mod.unescape(url)).hostname or "").lower()


def _resolves(host: str) -> bool:
    for _ in range(2):
        try:
            socket.getaddrinfo(host, None)
            return True
        except UnicodeError:  # malformed name, e.g. "www..example.com"
            return False
        except OSError:
            time.sleep(1)
    return False


def _host_job(host: str, urls: list[str], img_dir: str, report) -> None:
    """Download all URLs of one host one after another, politely.

    - one request at a time per host, HOST_DELAY seconds apart
    - 429/503 ("too many requests"): wait 15/30/60/120 s and retry, slow down
    - a host whose name no longer resolves is skipped without requests
    - after BREAKER failures in a row (TIMEOUT_BREAKER for timeouts) with no
      success at all, the remaining URLs of that host are skipped
    """
    if not host or not _resolves(host):
        for u in urls:
            report(u, None, "host gone (DNS)")
        return
    delay = HOST_DELAY
    fails = timeouts = 0
    any_ok = False
    for i, u in enumerate(urls):
        if not any_ok and (fails >= BREAKER or timeouts >= TIMEOUT_BREAKER):
            for x in urls[i:]:
                report(x, None, "skipped (host keeps failing)")
            return
        for attempt in range(MAX_RETRIES + 1):
            url, name, status = _download(u, img_dir)
            if status in ("429", "503") and attempt < MAX_RETRIES:
                delay = min(delay * 2, 30)
                time.sleep(15 * 2 ** attempt)
                continue
            break
        report(url, name, status)
        if name:
            any_ok, fails, timeouts = True, 0, 0
        else:
            fails += 1
            timeouts = timeouts + 1 if "timed out" in status else 0
        time.sleep(delay)


def download_urls(urls: list[str], img_dir: str, cache: dict[str, str | None],
                  workers: int = WORKERS, progress_every: int = 500) -> dict[str, int]:
    """Download URLs not yet in cache. Updates cache; returns status counts.

    URLs are grouped by host: different hosts are fetched in parallel, the
    URLs of one host sequentially with a pause (see _host_job), so a single
    server never gets a burst of requests.
    """
    os.makedirs(img_dir, exist_ok=True)
    todo = [u for u in urls if u not in cache]
    by_host: dict[str, list[str]] = {}
    for u in todo:
        by_host.setdefault(_host(u), []).append(u)
    stats: dict[str, int] = {}
    status_path = os.path.join(img_dir, "_status.json")
    try:
        with open(status_path, encoding="utf-8") as f:
            statuses = json.load(f)
    except Exception:
        statuses = {}
    lock = threading.Lock()
    start = time.time()
    done = 0
    map_path = os.path.join(img_dir, "_map.json")

    def report(url: str, name: str | None, status: str) -> None:
        nonlocal done
        with lock:
            cache[url] = name
            statuses[url] = "ok" if name else status
            key = "ok" if name else status.split(":")[0]
            stats[key] = stats.get(key, 0) + 1
            done += 1
            if done % progress_every == 0:
                print(f"    ... {done:,}/{len(todo):,} | {stats.get('ok', 0):,} ok | "
                      f"{time.time()-start:.0f}s", flush=True)
                _save_cache(map_path, cache)
                _save_cache(status_path, statuses)

    print(f"    {len(by_host):,} servers, max {HOST_DELAY:g}s between requests "
          f"to the same server", flush=True)
    hosts = sorted(by_host, key=lambda h: -len(by_host[h]))  # biggest first
    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(lambda h: _host_job(h, by_host[h], img_dir, report), hosts))
    _save_cache(map_path, cache)
    _save_cache(status_path, statuses)
    return stats


def _save_cache(path: str, cache: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False)
    os.replace(tmp, path)


def _load_cache(path: str) -> dict[str, str | None]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        # forget entries whose file vanished
        d = os.path.dirname(path)
        return {u: n for u, n in data.items() if n is None or os.path.isfile(os.path.join(d, n))}
    except Exception:
        return {}


def rewrite_html(html_dir: str, files: set[str], cache: dict[str, str | None]) -> int:
    """Point references to local copies and allow local images in the CSP."""
    changed = 0
    for fn in sorted(files):
        p = os.path.join(html_dir, fn)
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                doc = f.read()
        except OSError:
            continue
        new = doc
        for u in sorted(urls_in_html(doc), key=len, reverse=True):
            name = cache.get(u)
            if name:
                new = new.replace(u, "../img/" + name)
        if new != doc:
            new = new.replace(CSP_OFFLINE, CSP_LOCAL, 1)
            try:
                with open(p, "w", encoding="utf-8") as f:
                    f.write(new)
                changed += 1
            except OSError:
                pass
    return changed


def fetch_remote_images(output_dir: str, sample: int = 0, seed: int = 1,
                        retry_failed: bool = False) -> dict:
    """Download remote images for an archive and rewrite its HTML bodies.

    sample > 0: only test a random sample of URLs (no HTML is modified).
    retry_failed: try again the URLs that failed in an earlier run.
    """
    html_dir = os.path.join(output_dir, "html")
    img_dir = os.path.join(output_dir, "img")
    if not os.path.isdir(html_dir):
        print("    No html/ folder, nothing to do")
        return {}
    print("  [IMG] Scanning formatted bodies for remote images...", flush=True)
    refs = collect_urls(html_dir)
    print(f"    {len(refs):,} unique remote images in "
          f"{len({f for v in refs.values() for f in v}):,} mails", flush=True)
    urls = sorted(refs)
    if sample:
        random.Random(seed).shuffle(urls)
        urls = urls[:sample]
    os.makedirs(img_dir, exist_ok=True)
    cache = _load_cache(os.path.join(img_dir, "_map.json"))
    if retry_failed:
        cache = {u: n for u, n in cache.items() if n}
    cached = sum(1 for u in urls if u in cache)
    print(f"  [IMG] Downloading {len(urls) - cached:,} images "
          f"({cached:,} already cached)...", flush=True)
    t0 = time.time()
    stats = download_urls(urls, img_dir, cache)
    ok = sum(1 for u in urls if cache.get(u))
    size = sum(os.path.getsize(os.path.join(img_dir, cache[u])) for u in urls if cache.get(u))
    print(f"    {ok:,}/{len(urls):,} images available locally "
          f"({size / (1024*1024):.1f} MB, {time.time()-t0:.0f}s)", flush=True)
    print(f"    status: {sorted(stats.items(), key=lambda kv: -kv[1])[:8]}", flush=True)
    result = {"urls": len(urls), "ok": ok, "bytes": size, "stats": stats}
    if not sample:
        files = {f for u in urls if cache.get(u) for f in refs[u]}
        n = rewrite_html(html_dir, files, cache)
        print(f"    {n:,} mails now show their downloaded images", flush=True)
        result["mails"] = n
    return result


if __name__ == "__main__":
    import sys
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if len(args) != 1:
        print("usage: python -m takeoutreader.core.remoteimg <Mail_Archive folder> [--retry]")
        sys.exit(2)
    fetch_remote_images(os.path.abspath(args[0]), retry_failed="--retry" in sys.argv)
