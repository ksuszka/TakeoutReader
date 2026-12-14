"""
Shrink the downloaded remote images of an archive (``output_dir/img/``).

1. Duplicates (same bytes under different URLs) are merged into one file.
2. Every image is re-encoded as WebP at the same pixel size (animations
   keep their frames and timings), both lossless and lossy:
   - the lossless result replaces the file whenever it has fewer bytes;
   - the lossy result replaces it only when it occupies fewer disk blocks
     (BLOCK bytes), so files that already fit in one block never lose
     quality.

References in ``html/*.html`` and the URL map ``img/_map.json`` are updated.
Files already handled are listed in ``img/_shrink.json`` and skipped on the
next run, so images are never re-encoded twice.

    python -m takeoutreader.core.imgshrink <Mail_Archive folder>
"""

from __future__ import annotations

import concurrent.futures as cf
import hashlib
import io
import json
import os
import re
import time

QUALITY_STILL = 60
QUALITY_ANIM = 50
BLOCK = 4096                       # file system allocation unit (NTFS, ext4, APFS)
LOSSLESS_MAX_PIXELS = 16_000_000   # lossless WebP of huge photos is slow and never wins
MAX_PIXELS = 200_000_000           # refuse decompression bombs
SKIP_EXT = {".svg", ".ico"}        # vector / icon files: nothing to gain

_REF = re.compile(r"\.\./img/([0-9a-f]{20}\.[a-z]+)")


def _blocks(size: int) -> int:
    return -(-size // BLOCK)


def _pick(old: int, lossless: bytes | None, lossy: bytes | None) -> bytes | None:
    """The replacement for a file of ``old`` bytes, or None to keep it."""
    if lossy is not None and _blocks(len(lossy)) < _blocks(old):
        if lossless is not None and len(lossless) <= len(lossy):
            return lossless
        return lossy
    if lossless is not None and len(lossless) < old:
        return lossless
    return None


def _encode(im, **kw) -> bytes:
    buf = io.BytesIO()
    im.save(buf, "WEBP", **kw)
    return buf.getvalue()


def _shrink_one(path: str) -> tuple[str, str | None, int, int, str]:
    """Encode one image. Returns (path, tmp file or None, old size, new size, note).

    Runs in a worker process; writes the result next to the original as
    ``<path>.tmp`` and leaves replacing to the caller.
    """
    from PIL import Image, ImageFile, ImageOps, ImageSequence, PngImagePlugin

    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    ImageFile.LOAD_TRUNCATED_IMAGES = True  # browsers show what is there, so do we
    PngImagePlugin.MAX_TEXT_CHUNK = 64 * 1024 * 1024
    old = os.path.getsize(path)
    try:
        im = Image.open(path)
        lossless = lossy = None
        if getattr(im, "n_frames", 1) > 1:
            durations = [fr.info.get("duration", im.info.get("duration", 100))
                         for fr in ImageSequence.Iterator(im)]
            im.seek(0)
            # background: GIFs may name a palette index that does not exist
            anim = {"save_all": True, "duration": durations, "loop": im.info.get("loop", 0),
                    "background": (0, 0, 0, 0)}
            lossy = _encode(im, quality=QUALITY_ANIM, method=4, **anim)
            if _blocks(len(lossy)) >= _blocks(old):
                im.seek(0)
                lossless = _encode(im, lossless=True, method=4, **anim)
        else:
            # an ICC profile only stays valid if the pixels stay RGB
            icc = im.info.get("icc_profile") if im.mode in ("RGB", "RGBA", "P") else None
            extra = {"icc_profile": icc} if icc else {}
            try:
                im = ImageOps.exif_transpose(im)  # the orientation is applied to the pixels
            except Exception:  # unreadable EXIF block
                pass
            alpha = "A" in im.getbands() or "transparency" in im.info
            im = im.convert("RGBA" if alpha else "RGB")
            if im.width * im.height <= LOSSLESS_MAX_PIXELS:
                lossless = _encode(im, lossless=True, method=4, **extra)
            if old > BLOCK:
                lossy = _encode(im, quality=QUALITY_STILL, method=6, **extra)
        best = _pick(old, lossless, lossy)
        if best is None:
            return path, None, old, old, "kept"
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(best)
        return path, tmp, old, len(best), "lossless" if best is lossless else "lossy"
    except Exception as e:  # unreadable/odd files stay as they are
        return path, None, old, old, f"error: {type(e).__name__}: {str(e)[:80]}"


def _dedupe(img_dir: str, names: list[str]) -> tuple[dict[str, str], int]:
    """Merge files with identical bytes. Returns (old name -> kept name, bytes freed)."""
    by_hash: dict[str, str] = {}
    renames: dict[str, str] = {}
    freed = 0
    for n in sorted(names):
        p = os.path.join(img_dir, n)
        h = hashlib.sha1()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        key = h.hexdigest()
        if key in by_hash:
            renames[n] = by_hash[key]
            freed += os.path.getsize(p)
            os.remove(p)
        else:
            by_hash[key] = n
    return renames, freed


def _rewrite_refs(html_dir: str, renames: dict[str, str]) -> int:
    changed = 0
    for fn in os.listdir(html_dir):
        if not fn.endswith(".html"):
            continue
        p = os.path.join(html_dir, fn)
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                doc = f.read()
        except OSError:
            continue
        if "../img/" not in doc:
            continue
        new = _REF.sub(lambda m: "../img/" + renames.get(m.group(1), m.group(1)), doc)
        if new != doc:
            try:
                with open(p, "w", encoding="utf-8") as f:
                    f.write(new)
                changed += 1
            except OSError:
                pass
    return changed


def _save_json(path: str, data) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def shrink_images(output_dir: str, workers: int | None = None) -> dict:
    """Deduplicate and re-encode ``output_dir/img``; update html/ and _map.json."""
    img_dir = os.path.join(output_dir, "img")
    html_dir = os.path.join(output_dir, "html")
    if not os.path.isdir(img_dir):
        print("    No img/ folder, nothing to do")
        return {}
    map_path = os.path.join(img_dir, "_map.json")
    done_path = os.path.join(img_dir, "_shrink.json")
    try:
        with open(map_path, encoding="utf-8") as f:
            url_map: dict[str, str | None] = json.load(f)
    except Exception:
        url_map = {}
    try:
        with open(done_path, encoding="utf-8") as f:
            done: dict[str, int] = json.load(f)   # name -> original size
    except Exception:
        done = {}

    names = [n for n in os.listdir(img_dir)
             if not n.startswith("_") and not n.endswith(".tmp")]
    before = sum(os.path.getsize(os.path.join(img_dir, n)) for n in names)
    print(f"  [IMG] Shrinking {len(names):,} images ({before / 1e6:,.1f} MB)", flush=True)

    dupes, freed = _dedupe(img_dir, names)
    print(f"    {len(dupes):,} duplicates merged ({freed / 1e6:,.1f} MB)", flush=True)
    names = [n for n in names if n not in dupes]
    for n in dupes:
        done.pop(n, None)
    converted: dict[str, str] = {}

    todo = [n for n in names if n not in done
            and os.path.splitext(n)[1].lower() not in SKIP_EXT]
    workers = workers or max(1, min(os.cpu_count() or 1, 16))
    print(f"    Re-encoding {len(todo):,} images as WebP "
          f"({len(names) - len(todo):,} already done or skipped, {workers} processes)...",
          flush=True)
    t0 = time.time()
    saved = 0
    errors = 0
    # biggest first: the slow animations start early instead of at the end
    todo.sort(key=lambda n: -os.path.getsize(os.path.join(img_dir, n)))
    with cf.ProcessPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(_shrink_one, os.path.join(img_dir, n)) for n in todo]
        for i, fut in enumerate(cf.as_completed(futs), 1):
            path, tmp, old, new, note = fut.result()
            name = os.path.basename(path)
            if note.startswith("error"):
                errors += 1
                if errors <= 5:
                    print(f"    {name}: {note}", flush=True)
            if tmp:
                new_name = os.path.splitext(name)[0] + ".webp"
                os.replace(tmp, os.path.join(img_dir, new_name))
                if new_name != name:
                    os.remove(path)
                    converted[name] = new_name
                saved += old - new
                done[new_name] = old
            else:
                done[name] = old
            if i % 500 == 0 or i == len(todo):
                print(f"    ... {i:,}/{len(todo):,} | {saved / 1e6:,.1f} MB saved | "
                      f"{time.time() - t0:.0f}s", flush=True)
                _save_json(done_path, done)
    _save_json(done_path, done)

    renames = {n: converted.get(k, k) for n, k in dupes.items()}
    renames.update(converted)
    if renames:
        for u, n in url_map.items():
            if n in renames:
                url_map[u] = renames[n]
        _save_json(map_path, url_map)
        n_html = _rewrite_refs(html_dir, renames) if os.path.isdir(html_dir) else 0
    else:
        n_html = 0
    after = sum(os.path.getsize(os.path.join(img_dir, n)) for n in os.listdir(img_dir)
                if not n.startswith("_") and not n.endswith(".tmp"))
    print(f"    {before / 1e6:,.1f} MB -> {after / 1e6:,.1f} MB "
          f"({n_html:,} mails updated, {errors:,} unreadable files kept)", flush=True)
    return {"before": before, "after": after, "mails": n_html, "errors": errors}


if __name__ == "__main__":
    import sys
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if len(args) != 1:
        print("usage: python -m takeoutreader.core.imgshrink <Mail_Archive folder>")
        sys.exit(2)
    shrink_images(os.path.abspath(args[0]))
