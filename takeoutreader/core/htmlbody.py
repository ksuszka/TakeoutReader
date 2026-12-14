"""
Export formatted (HTML) mail bodies as standalone files.

The parser keeps only a plain-text body (for search and the fallback view).
This module re-reads the sources and writes the original HTML part of every
mail that has one to ``output_dir/html/NNNNN.html`` (NNNNN = index in D),
so the viewer can show the mail as it was formatted.

Each file is self-contained and offline-safe:
- inline images referenced as ``cid:`` are embedded as data: URIs,
- a Content-Security-Policy blocks scripts and every remote resource
  (no tracking pixels, no network access, the archive stays offline),
- links open in a new tab.
"""

from __future__ import annotations

import base64
import logging
import mailbox
import os
import re
import time
from collections import defaultdict
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from typing import Any

log = logging.getLogger(__name__)

MailDict = dict[str, Any]

MAX_INLINE_IMAGE = 10 * 1024 * 1024  # don't embed absurdly large inline images

_HEAD = (
    '<meta charset="utf-8">'
    '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
    'img-src data:; style-src \'unsafe-inline\'; font-src data:; form-action \'none\'">'
    '<base target="_blank">'
    '<style>body{margin:8px;font-family:"Segoe UI",system-ui,sans-serif;'
    'font-size:14px;color:#222;background:#fff;word-wrap:break-word}'
    'img{max-width:100%;height:auto}</style>\n'
)

_CID_RE = re.compile(r'cid:([^"\'\s)>]+)', re.I)


def _html_part(msg: EmailMessage) -> EmailMessage | None:
    try:
        part = msg.get_body(preferencelist=("html",))
    except Exception:
        return None
    if part is None or part.get_content_type() != "text/html":
        return None
    return part


def _cid_map(msg: EmailMessage) -> dict[str, str]:
    """Content-ID -> data: URI for inline parts (images etc.)."""
    out: dict[str, str] = {}
    for part in msg.walk():
        cid = part.get("Content-ID")
        if not cid or part.is_multipart():
            continue
        try:
            data = part.get_payload(decode=True)
        except Exception:
            continue
        if not data or len(data) > MAX_INLINE_IMAGE:
            continue
        ct = part.get_content_type()
        uri = f"data:{ct};base64," + base64.b64encode(data).decode("ascii")
        out[str(cid).strip().strip("<>")] = uri
    return out


def render_html_file(msg: EmailMessage) -> str | None:
    """Return a standalone HTML document for the message, or None."""
    part = _html_part(msg)
    if part is None:
        return None
    try:
        html = part.get_content()
    except Exception:
        try:
            raw = part.get_payload(decode=True) or b""
            html = raw.decode(part.get_content_charset() or "utf-8", errors="replace")
        except Exception:
            return None
    if not isinstance(html, str) or not html.strip():
        return None

    if "cid:" in html.lower():
        cids = _cid_map(msg)
        if cids:
            def repl(m: re.Match[str]) -> str:
                return cids.get(m.group(1), m.group(0))
            html = _CID_RE.sub(repl, html)

    # Our <meta charset> comes first, so it wins over any charset
    # declared by the original mail (the content is already decoded).
    return _HEAD + html


def export_html_bodies(mails: list[MailDict], output_dir: str) -> int:
    """Write html/NNNNN.html for every mail with an HTML body.

    Sets ``m["h"] = 1`` on mails that got a file. Returns the count.
    """
    todo = [(i, m) for i, m in enumerate(mails) if m.get("_hh") and m.get("_src")]
    if not todo:
        print("    No HTML bodies to export")
        return 0

    html_dir = os.path.join(output_dir, "html")
    os.makedirs(html_dir, exist_ok=True)
    print(f"  [HTML] Exporting {len(todo):,} formatted bodies...", flush=True)

    parser = BytesParser(policy=policy.default)
    start = time.time()
    written = 0
    errors = 0

    def write(idx: int, m: MailDict, raw: bytes) -> None:
        nonlocal written
        doc = render_html_file(parser.parsebytes(raw))
        if doc is None:
            return
        with open(os.path.join(html_dir, f"{idx:05d}.html"), "w", encoding="utf-8",
                  errors="replace") as f:
            f.write(doc)
        m["h"] = 1
        written += 1

    eml = [(i, m) for i, m in todo if m.get("_src_type") == "eml"]
    groups: dict[str, list[tuple[int, MailDict]]] = defaultdict(list)
    for i, m in todo:
        if m.get("_src_type") == "mbox" and "_key" in m:
            groups[m["_src"]].append((i, m))

    for i, m in eml:
        try:
            with open(m["_src"], "rb") as f:
                write(i, m, f.read())
        except Exception as e:
            errors += 1
            if errors <= 10:
                print(f"    [!] HTML error: {e}")

    for path, items in groups.items():
        if not os.path.isfile(path):
            continue
        box = mailbox.mbox(path, create=False)
        try:
            for n, (i, m) in enumerate(sorted(items, key=lambda t: t[1]["_key"])):
                if (n + 1) % 2000 == 0:
                    print(f"    ... {n+1:,}/{len(items):,} | {time.time()-start:.0f}s", flush=True)
                try:
                    write(i, m, box.get_bytes(m["_key"]))
                except Exception as e:
                    errors += 1
                    if errors <= 10:
                        print(f"    [!] HTML error: {e}")
        finally:
            box.close()

    print(f"    {written:,} HTML bodies written ({time.time()-start:.0f}s, {errors} errors)",
          flush=True)
    return written
