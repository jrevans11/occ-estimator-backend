"""Preliminary Ballpark Tool: read the plan PDFs stored on a JobTread job.

For a job whose files (or its location's files) include plan sets, this:
  1. picks the plan PDFs (skips inspection reports, estimates, contracts and
     duplicate uploads);
  2. renders every sheet with pdfium as sharp grayscale images, in a child
     process with a memory cap, one page at a time. Floor plans
     and window/door schedules are cut into overlapping 150 dpi tiles so
     small dimension text stays readable; other sheets get fewer pixels;
  3. keeps each page's PDF text layer and any printed scale (1/4" = 1'-0");
  4. asks Claude for a takeoff where every number cites its sheet and says
     how it was found (printed, dimension string, schedule, count, scaled
     from a labeled dimension, or estimated);
  5. checks the takeoff in code: room areas against the printed square
     footage, each room's L x W against its stated SF, impossible sizes,
     and anything scaled or estimated;
  6. returns the takeoff and the flags for ballpark_scope.py to use.

Off switch: set BALLPARK_PLANS=off on Render. Every failure here is caught,
added to the run's warnings, and the run goes on without plans. Nothing here
writes anywhere.
"""

import base64
import io
import json
import math
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.request

import scope_quickpass as qp

# ── Limits ───────────────────────────────────────────────────────────────────
MAX_FILES = 4
MAX_FILE_BYTES = 60_000_000
MAX_PAGES_PER_FILE = 40
MAX_IMAGES = 60                    # images in the takeoff call
MAX_IMAGE_BYTES = 16_000_000       # raw image bytes in the call (base64 adds a third; API cap is 32 MB)
RESERVE_PER_PAGE = 250_000         # bytes kept back for each later sheet's overview
MAX_TEXT_PER_PAGE = 6000
MAX_TEXT_TOTAL = 60_000
TILE_W, TILE_H = 1988, 1344        # <= 2000 px a side and 71x48 = 3408 visual tokens
OVERLAP = 0.08
MAX_TOKENS = 32000
DOWNLOAD_TIMEOUT = 90
# Sheets pdfium can't handle within the cap are cut out with pypdf and sent to
# Claude as the PDF itself (Files API), so Claude reads them directly.
MAX_PDF_FALLBACK_PAGES = 40
FILES_API_BETA = "files-api-2025-04-14"
# The PDF reader runs in a child process so a heavy sheet can't take the
# server down (Render's 512 MB plan). The child is killed past CHILD_RSS_MB of
# real memory, and can't reserve more than CHILD_AS_MB of address space.
# Measured Dec 17 2026: the web process sits near 45 MB, so a 300 MB child
# still leaves the server well under 512 MB. (180 MB was too tight to open the
# 11 MB La Grace plan set.)
CHILD_RSS_MB = int(os.environ.get("BALLPARK_PLANS_CHILD_MB", "300"))
CHILD_AS_MB = int(os.environ.get("BALLPARK_PLANS_CHILD_AS_MB", "700"))
CHILD_TIMEOUT = 300
MAX_CHILD_RESTARTS = 4
_CHILD_LOCK = threading.Lock()      # one plan reader per server at a time

DETAIL_DPI = {"floor_plan": 150, "schedule": 150, "no_text": 110, "elevation": 100,
              "foundation": 100, "site": 100, "roof": 100}
PRIORITY = {"floor_plan": 1, "schedule": 2, "elevation": 3, "no_text": 3, "foundation": 4, "site": 4,
            "roof": 4, "mep": 5, "other": 6}

SKIP_NAME_WORDS = ("inspection", "addendum", "estimate", "invoice", "contract", "proposal", "cl-100", "cl100",
                   "receipt", "quote", "bid", "warranty", "agreement", "change order", "permit application",
                   "w-9", "w9", "insurance", "survey report")
PLAN_NAME_WORDS = ("plan", "plans", "drawing", "drawings", "design", "architect", "elevation", "floor", "sheet",
                   "permit set", "construction set", "cd set", "blueprint", "layout", "cottage", "house")

_KINDS = (  # first match wins; checked against the page's text layer
    ("schedule", ("window schedule", "door schedule", "window & door", "window and door", "opening schedule")),
    ("floor_plan", ("floor plan", "first floor", "second floor", "main level", "upper level", "lower level",
                    "basement plan", "dimension plan", "demolition plan", "demo plan", "existing plan",
                    "proposed plan", "level plan", "loft plan")),
    ("elevation", ("elevation",)),
    ("foundation", ("foundation plan", "foundation", "crawl space", "crawlspace", "slab plan", "footing")),
    ("roof", ("roof plan", "roof framing")),
    ("site", ("site plan", "plot plan", "survey")),
    ("mep", ("electrical", "lighting plan", "power plan", "mechanical", "plumbing", "hvac", "reflected ceiling")),
    ("other", ("section", "detail", "cover", "general notes", "specifications", "index", "rendering")),
)

_SCALE_RE = re.compile(
    r"(\d+\s*/\s*\d+|\d+(?:\.\d+)?|\d+\s+\d+\s*/\s*\d+)\s*(?:\"|”|''|in\.?|inch)\s*=\s*1\s*(?:'|’|ft\.?)\s*"
    r"(?:-?\s*0\s*(?:\"|”|'')?)?", re.I)
_RATIO_RE = re.compile(r"scale\s*:?\s*1\s*:\s*(\d{1,4})\b", re.I)


class PlanError(Exception):
    pass


def enabled():
    return os.environ.get("BALLPARK_PLANS", "on").strip().lower() not in ("off", "0", "false", "no")


# ── Finding the plan files ───────────────────────────────────────────────────

_FILE_NODES = {"id": {}, "name": {}, "size": {}, "type": {}, "url": {}, "createdAt": {}}


def job_files(jobtread_query, job_id):
    """PDFs on the job and on its location, merged by id."""
    data = jobtread_query({"job": {"$": {"id": job_id},
                                   "files": {"$": {"size": 100}, "nodes": _FILE_NODES},
                                   "location": {"files": {"$": {"size": 100}, "nodes": _FILE_NODES}}}})
    job = (data or {}).get("job") or {}
    seen, out = set(), []
    for f in ((job.get("files") or {}).get("nodes") or []) + \
             (((job.get("location") or {}).get("files") or {}).get("nodes") or []):
        if f.get("id") and f["id"] not in seen:
            seen.add(f["id"])
            out.append(f)
    return out


def _is_pdf(f):
    return (f.get("type") or "").lower() == "application/pdf" or (f.get("name") or "").lower().endswith(".pdf")


def pick_plan_files(files):
    """(chosen, skipped) - PDFs that may be plans, newest first, duplicates and
    paperwork removed. Whether a PDF really is a plan set is decided from its
    page sizes once it's open (plan_like)."""
    chosen, skipped, seen = [], [], set()
    for f in sorted(files, key=lambda f: f.get("createdAt") or "", reverse=True):
        name = (f.get("name") or "").strip()
        low = name.lower()
        if not _is_pdf(f):
            continue
        if any(w in low for w in SKIP_NAME_WORDS):
            skipped.append(f"{name} (not a plan set, by its name)")
            continue
        key = (low, f.get("size"))
        if key in seen:
            skipped.append(f"{name} (duplicate upload)")
            continue
        if (f.get("size") or 0) > MAX_FILE_BYTES:
            skipped.append(f"{name} (over {MAX_FILE_BYTES // 1_000_000} MB)")
            continue
        seen.add(key)
        chosen.append(f)
    # Files named like plans first, then the rest.
    chosen.sort(key=lambda f: 0 if any(w in (f.get("name") or "").lower() for w in PLAN_NAME_WORDS) else 1)
    if len(chosen) > MAX_FILES:
        skipped += [f"{f.get('name')} (more than {MAX_FILES} PDFs)" for f in chosen[MAX_FILES:]]
        chosen = chosen[:MAX_FILES]
    return chosen, skipped


def download(url, limit=MAX_FILE_BYTES):
    req = urllib.request.Request(url, headers={"User-Agent": "occ-estimator"})
    with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT) as r:
        data = r.read(limit + 1)
    if len(data) > limit:
        raise PlanError("file is too large")
    return data


# ── Reading pages ────────────────────────────────────────────────────────────

def classify(text):
    low = (text or "").lower()
    if len(low.strip()) < 15:
        return "no_text"
    hits = {}
    for kind, words in _KINDS:
        n = sum(low.count(w) for w in words)
        if n:
            hits[kind] = n
    if not hits:
        return "other"
    if "floor_plan" in hits:          # a floor plan sheet often also says "elevation" in a callout
        return "floor_plan"
    if "schedule" in hits:
        return "schedule"
    return max(hits, key=lambda k: (hits[k], -PRIORITY[k]))


def scales(text):
    """Printed scales on a page: [(label, inches_per_foot)]."""
    out, seen = [], set()
    for m in _SCALE_RE.finditer(text or ""):
        raw = re.sub(r"\s+", " ", m.group(1)).strip()
        try:
            if " " in raw and "/" in raw:                      # 1 1/2
                whole, frac = raw.split(" ", 1)
                n, d = frac.replace(" ", "").split("/")
                val = float(whole) + float(n) / float(d)
            elif "/" in raw:
                n, d = raw.replace(" ", "").split("/")
                val = float(n) / float(d)
            else:
                val = float(raw)
        except (ValueError, ZeroDivisionError):
            continue
        if 0 < val <= 3 and raw not in seen:
            seen.add(raw)
            out.append((f'{raw}" = 1\'-0"', val))
    for m in _RATIO_RE.finditer(text or ""):
        ratio = int(m.group(1))
        if ratio and f"1:{ratio}" not in seen:
            seen.add(f"1:{ratio}")
            out.append((f"1:{ratio}", 12.0 / ratio))
    return out


_SHEET_RE = re.compile(r"\b([ASEMPCDL]-?\d{1,2}(?:\.\d{1,2})?)\b")


def sheet_number(text):
    found = _SHEET_RE.findall(text or "")
    return found[-1] if found else None   # title blocks sit at the bottom/right, read last


def plan_like(w_pt, h_pt):
    """Plan sheets are 11x17 and up."""
    return max(w_pt, h_pt) >= 1000


def tile_grid(w_in, h_in, dpi):
    """(cols, rows, dpi) so overlapping TILE_W x TILE_H tiles cover the page.
    The dpi is nudged down so the grid fits exactly."""
    tw, th = (TILE_W, TILE_H) if w_in >= h_in else (TILE_H, TILE_W)
    W, H = w_in * dpi, h_in * dpi
    cols = max(1, math.ceil((W - tw * OVERLAP) / (tw * (1 - OVERLAP)))) if W > tw else 1
    rows = max(1, math.ceil((H - th * OVERLAP) / (th * (1 - OVERLAP)))) if H > th else 1
    return cols, rows, dpi, tw, th


def overview_dpi(w_in, h_in):
    tw, th = (TILE_W, TILE_H) if w_in >= h_in else (TILE_H, TILE_W)
    return min(tw / w_in, th / h_in, 150)


def _encode(pil):
    """Smaller of PNG (16 grays) and JPEG q85."""
    png = io.BytesIO()
    pil.point(lambda v: (v // 16) * 17).save(png, "PNG", optimize=True)
    jpg = io.BytesIO()
    pil.save(jpg, "JPEG", quality=85, optimize=True)
    if png.tell() <= jpg.tell():
        return "image/png", png.getvalue()
    return "image/jpeg", jpg.getvalue()


def _render(page, scale, crop=(0, 0, 0, 0)):
    bitmap = page.render(scale=scale, crop=crop, grayscale=True, may_draw_forms=True)
    try:
        pil = bitmap.to_pil().convert("L")
    finally:
        bitmap.close()
    return pil


def render_tiles(page, w_pt, h_pt, dpi):
    """Yield (row, col, PIL image) tiles covering the page at about dpi."""
    w_in, h_in = w_pt / 72, h_pt / 72
    cols, rows, dpi, tw, th = tile_grid(w_in, h_in, dpi)
    scale = dpi / 72
    tw_pt, th_pt = min(tw / scale, w_pt), min(th / scale, h_pt)
    step_x = (w_pt - tw_pt) / (cols - 1) if cols > 1 else 0
    step_y = (h_pt - th_pt) / (rows - 1) if rows > 1 else 0
    for r in range(rows):
        for c in range(cols):
            left = c * step_x
            top = r * step_y
            crop = (left, h_pt - top - th_pt, w_pt - left - tw_pt, top)   # points cut from left, bottom, right, top
            crop = tuple(max(0.0, v) for v in crop)
            yield r, c, _render(page, scale, crop)


def _caption(p, extra):
    bits = [f"FILE '{p['file']}' page {p['page']}"]
    if p.get("sheet"):
        bits.append(f"sheet {p['sheet']}")
    bits.append(f"{p['w_in']:.0f}x{p['h_in']:.0f} in")
    if p.get("scales"):
        bits.append("printed scale " + ", ".join(s for s, _ in p["scales"]))
    return ", ".join(bits) + ". " + extra


def _px_per_ft(p, dpi):
    if p.get("scales") and len(p["scales"]) == 1:
        return f" At the printed scale, 1 ft is about {p['scales'][0][1] * dpi:.0f} px in this image " \
               "(only if the sheet is printed full size: check it against a labeled dimension first)."
    return ""


# ── Pages: scan, plan, render ────────────────────────────────────────────────
# All pdfium work runs in a child process (see _run_child) with a memory cap,
# one page at a time, each page closed before the next. If a page is too heavy
# (a huge embedded photo or scan), the child dies, not the server: that page
# goes in as text only and the child restarts on the next page.

def page_record(name, file_index, i, w_pt, h_pt, text):
    text = re.sub(r"[ \t]+", " ", text or "").strip()
    return {"fi": file_index, "index": i, "file": name, "page": i + 1, "w_pt": w_pt, "h_pt": h_pt,
            "w_in": w_pt / 72, "h_in": h_pt / 72, "text": text[:MAX_TEXT_PER_PAGE],
            "kind": classify(text), "scales": scales(text), "sheet": sheet_number(text)}


def scan_one(pdf, i, name, file_index):
    """Size, text layer, kind, scales and sheet number for one page (no rendering)."""
    page = pdf[i]
    try:
        w_pt, h_pt = page.get_size()
        try:
            tp = page.get_textpage()
            text = tp.get_text_range() or ""
            tp.close()
        except Exception:
            text = ""
    finally:
        page.close()
    return page_record(name, file_index, i, w_pt, h_pt, text)


def scan_pages(pdf, name, file_index):
    """scan_one for every page (in-process; tests and local use)."""
    n = len(pdf)
    pages = [scan_one(pdf, i, name, file_index) for i in range(min(n, MAX_PAGES_PER_FILE))]
    return pages, max(0, n - MAX_PAGES_PER_FILE)


def plan_layout(pages):
    """Detail tiles in priority order while at least one image stays for every
    later page; otherwise an overview; otherwise skip. Sets p["plan"]."""
    for p in pages:
        if p.get("heavy"):                  # killed the reader while scanning: goes as a PDF instead
            p["plan"] = ["skip", 0, 0]
    order = sorted((k for k in range(len(pages)) if not pages[k].get("heavy")),
                   key=lambda k: (PRIORITY[pages[k]["kind"]], k))
    used = 0
    for n, k in enumerate(order):
        p = pages[k]
        later = len(order) - n - 1
        dpi = DETAIL_DPI.get(p["kind"])
        if dpi:
            cols, rows, _, _, _ = tile_grid(p["w_in"], p["h_in"], dpi)
            if cols * rows > 1 and used + cols * rows + min(later, MAX_IMAGES) <= MAX_IMAGES:
                p["plan"] = ["tiles", dpi, cols * rows]
                used += cols * rows
                continue
        if used + 1 <= MAX_IMAGES:
            p["plan"] = ["overview", overview_dpi(p["w_in"], p["h_in"]), 1]
            used += 1
        else:
            p["plan"] = ["skip", 0, 0]


def _label(p):
    return f"{p['file']} page {p['page']}" + (f" ({p['sheet']})" if p.get("sheet") else "")


def _budgets(pages, n, total_bytes):
    """(bytes for this page's tiles, bytes for an overview) once later pages keep their reserve."""
    later = sum(1 for q in pages[n + 1:] if q["plan"][0] != "skip")
    room = MAX_IMAGE_BYTES - total_bytes
    return room - later * RESERVE_PER_PAGE, room


def render_page(page, p, tile_budget, room):
    """Images for one page: [(caption, media, bytes)] and how it was shown."""
    mode, dpi, _ = p["plan"]
    label = _label(p)
    images = []
    if mode == "tiles":
        cols, rows, dpi2, _, _ = tile_grid(p["w_in"], p["h_in"], dpi)
        size = 0
        for r, c, pil in render_tiles(page, p["w_pt"], p["h_pt"], dpi2):
            media, data = _encode(pil)
            pil.close()
            size += len(data)
            if size > tile_budget:
                images = []
                break
            images.append((f"{label}: tile row {r + 1} col {c + 1} of {rows}x{cols} (tiles overlap about "
                           f"8%), {dpi2:.0f} dpi." + _px_per_ft(p, dpi2), media, data))
        if images:
            return images, f"{rows}x{cols} tiles at {dpi2:.0f} dpi"
        mode, dpi = "overview", overview_dpi(p["w_in"], p["h_in"])
    if mode == "overview":
        pil = _render(page, dpi / 72)
        media, data = _encode(pil)
        pil.close()
        if len(data) <= room:
            return [(f"{label}: whole sheet at {dpi:.0f} dpi." + _px_per_ft(p, dpi), media, data)], \
                f"whole sheet at {dpi:.0f} dpi"
    return [], None


def build_blocks(pages, rendered, failed=()):
    """Content blocks for the takeoff call, in file and page order.
    rendered: {n: (images, shown)}; failed: page numbers that couldn't be rendered."""
    blocks, not_shown = [], []
    text_left = MAX_TEXT_TOTAL
    for n, p in enumerate(pages):
        label = _label(p)
        text = p["text"][:max(0, text_left)]
        text_left -= len(text)
        if p.get("pdf_sent"):               # read by Claude from the PDF itself (document block)
            p["shown"] = "sent as PDF (too heavy to render here)"
            continue
        images, shown = rendered.get(n) or ([], None)
        if not images:
            why = ("too heavy to render within the memory limit" if n in failed or p.get("heavy")
                   else "too many sheets")
            not_shown.append(label)
            p["shown"] = f"not shown ({why})"
            if text:
                blocks.append({"type": "text", "text": _caption(p, f"Not shown as an image ({why}). "
                                                                  "Its text layer:\n" + text)})
            continue
        p["shown"] = shown
        header = (f"Kind guessed from its text: {p['kind']}. "
                  + ("Text layer (from the PDF itself; exact):\n" + text if text else "No text layer (scanned)."))
        blocks.append({"type": "text", "text": _caption(p, header)})
        for caption, media, data in images:
            blocks.append({"type": "text", "text": caption})
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": media,
                                                       "data": base64.b64encode(data).decode("ascii")}})
    return blocks, not_shown


def plan_images(docs):
    """In-process version (tests and local use): docs [{name, pdf}] with open
    pypdfium2 documents. Returns (pages, blocks, not_shown)."""
    pages = []
    for fi, d in enumerate(docs):
        ps, cut = scan_pages(d["pdf"], d["name"], fi)
        pages += ps
        if cut:
            d["cut_pages"] = cut
    plan_layout(pages)
    rendered, total = {}, 0
    for n, p in enumerate(pages):
        if p["plan"][0] == "skip":
            continue
        tile_budget, room = _budgets(pages, n, total)
        page = docs[p["fi"]]["pdf"][p["index"]]
        try:
            images, shown = render_page(page, p, tile_budget, room)
        finally:
            page.close()
        rendered[n] = (images, shown)
        total += sum(len(d) for _, _, d in images)
    blocks, not_shown = build_blocks(pages, rendered)
    return pages, blocks, not_shown


# ── The child process ────────────────────────────────────────────────────────

def _cap_own_memory():
    """Child only: hard cap on address space, so one huge allocation fails here."""
    try:
        import resource
        cap = CHILD_AS_MB * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
    except Exception:
        pass


def _child(cmd, job_path):
    _cap_own_memory()
    import pypdfium2 as pdfium
    with open(job_path) as fh:
        job = json.load(fh)
    if cmd == "scan":                   # one file, pages from job["start"] on, one JSON line each
        pdf = pdfium.PdfDocument(job["path"])
        try:
            n = len(pdf)
            with open(job["out"], "a") as man:
                if job.get("start", 0) == 0:
                    sizes = [list(pdf.get_page_size(i)) for i in range(min(n, MAX_PAGES_PER_FILE))]
                    man.write(json.dumps({"head": True, "pages_total": n, "sizes": sizes}) + "\n")
                    man.flush()
                for i in range(job.get("start", 0), min(n, MAX_PAGES_PER_FILE)):
                    man.write(json.dumps(scan_one(pdf, i, job["name"], job["fi"])) + "\n")
                    man.flush()
        finally:
            pdf.close()
        return 0
    if cmd == "render":                                 # pages from job["start"] on
        pages, total, docs = job["pages"], job["total"], {}
        with open(job["out"], "a") as man:
            try:
                for n in range(job["start"], len(pages)):
                    p = pages[n]
                    rec = {"n": n, "images": []}
                    if p["plan"][0] != "skip":
                        fi = p["fi"]
                        if fi not in docs:
                            for d in docs.values():     # one file open at a time
                                d.close()
                            docs = {fi: pdfium.PdfDocument(job["files"][fi])}
                        tile_budget, room = _budgets(pages, n, total)
                        page = docs[fi][p["index"]]
                        try:
                            images, shown = render_page(page, p, tile_budget, room)
                        finally:
                            page.close()
                        rec["shown"] = shown
                        for k, (caption, media, data) in enumerate(images):
                            path = os.path.join(job["dir"], f"img_{n}_{k}.{media.split('/')[1]}")
                            with open(path, "wb") as fh:
                                fh.write(data)
                            rec["images"].append({"caption": caption, "media": media, "path": path,
                                                  "size": len(data)})
                            total += len(data)
                        del images
                    man.write(json.dumps(rec) + "\n")
                    man.flush()
            finally:
                for d in docs.values():
                    d.close()
        return 0
    return 2


def _extract_child(job):
    """Child step (pypdf, no rendering): copy the listed pages (0-based; None =
    the first MAX_PDF_FALLBACK_PAGES) into a new PDF at job["out"]."""
    _cap_own_memory()
    from pypdf import PdfReader, PdfWriter
    reader = PdfReader(job["path"])
    n = len(reader.pages)
    idx = job.get("pages")
    if idx is None:
        idx = list(range(min(n, MAX_PDF_FALLBACK_PAGES)))
    idx = [i for i in idx if 0 <= i < n][:MAX_PDF_FALLBACK_PAGES]
    writer = PdfWriter()
    for i in idx:
        writer.add_page(reader.pages[i])
    with open(job["out"], "wb") as fh:
        writer.write(fh)
    with open(job["out"] + ".json", "w") as fh:
        json.dump({"pages_total": n, "pages": idx}, fh)
    return 0


def _rss_mb(pid):
    try:
        with open(f"/proc/{pid}/status") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except (OSError, ValueError):
        pass
    return 0


def _run_child(cmd, job, tmpdir, timeout=CHILD_TIMEOUT):
    """Run one child step. (ok, reason, peak_mb). The child is killed if its
    memory passes CHILD_RSS_MB or it runs past the timeout."""
    import subprocess
    import sys
    job_path = os.path.join(tmpdir, f"job_{cmd}_{time.time_ns()}.json")
    with open(job_path, "w") as fh:
        json.dump(job, fh)
    err_path = job_path + ".err"
    here = os.path.dirname(os.path.abspath(__file__))
    with open(err_path, "w") as err:
        proc = subprocess.Popen([sys.executable, os.path.join(here, "ballpark_plans.py"), cmd, job_path],
                                cwd=here, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err)
    deadline, peak, reason = time.time() + timeout, 0.0, None
    while proc.poll() is None:
        rss = _rss_mb(proc.pid)
        peak = max(peak, rss)
        if rss > CHILD_RSS_MB:
            reason = f"it needed more than {CHILD_RSS_MB} MB of memory"
        elif time.time() > deadline:
            reason = f"it took longer than {timeout // 60} minutes"
        if reason:
            proc.kill()
            proc.wait()
            return False, reason, peak
        time.sleep(0.05)
    if proc.returncode != 0:
        try:
            with open(err_path) as fh:
                tail = fh.read()[-300:]
        except OSError:
            tail = ""
        if proc.returncode < 0 or "MemoryError" in tail or "bad_alloc" in tail or "Cannot allocate" in tail:
            return False, f"it ran out of its {CHILD_AS_MB} MB memory allowance", peak
        return False, f"the PDF reader failed ({tail.strip().splitlines()[-1] if tail.strip() else proc.returncode})", peak
    return True, None, peak


def _render_in_children(paths, pages, tmpdir, warnings, stats):
    """Render every planned page in a capped child. A page that kills the child
    is marked failed and the child restarts on the next page."""
    rendered, failed = {}, set()
    n0, total, restarts = 0, 0, 0
    while n0 < len(pages):
        manifest = os.path.join(tmpdir, f"render_{restarts}.jsonl")
        ok, reason, peak = _run_child("render", {"files": paths, "pages": pages, "start": n0, "total": total,
                                                  "out": manifest, "dir": tmpdir}, tmpdir)
        stats["peak_mb"] = max(stats.get("peak_mb", 0), peak)
        last = n0 - 1
        try:
            with open(manifest) as fh:
                lines = fh.read().splitlines()
        except OSError:
            lines = []
        for line in lines:
            try:
                rec = json.loads(line)
            except ValueError:
                break                                   # cut off mid-line when the child died
            imgs = []
            for im in rec["images"]:
                with open(im["path"], "rb") as fh:
                    imgs.append((im["caption"], im["media"], fh.read()))
                os.remove(im["path"])
            rendered[rec["n"]] = (imgs, rec.get("shown"))
            total += sum(len(d) for _, _, d in imgs)
            last = rec["n"]
        if ok and last >= len(pages) - 1:
            break
        bad = last + 1
        failed.add(bad)
        warnings.append(f"Plans: {_label(pages[bad])} was too big to turn into a picture, so it was read "
                        "as the PDF page instead.")
        n0 = bad + 1
        restarts += 1
        if restarts >= MAX_CHILD_RESTARTS and n0 < len(pages):
            rest = [k for k in range(n0, len(pages)) if pages[k]["plan"][0] != "skip"]
            failed.update(rest)
            if rest:
                warnings.append(f"Plans: stopped rendering after {restarts} sheets failed; the last {len(rest)} "
                                "sheet(s) were sent to Claude as the PDF itself.")
            break
    return rendered, failed


def _scan_in_children(path, name, fi, tmpdir, warnings, stats):
    """Scan one file in capped children, one page per line. A page that kills
    the child is marked heavy (it goes to Claude as the PDF itself) and the
    child restarts on the next page. Returns (head, pages, reason) where head is
    None when the file couldn't be opened at all."""
    head, pages, n0, restarts, reason = None, [], 0, 0, None
    while True:
        manifest = os.path.join(tmpdir, f"scan_{fi}_{restarts}.jsonl")
        ok, reason, peak = _run_child("scan", {"path": path, "name": name, "fi": fi, "out": manifest,
                                               "start": n0}, tmpdir)
        stats["peak_mb"] = max(stats.get("peak_mb", 0), peak)
        try:
            with open(manifest) as fh:
                lines = fh.read().splitlines()
        except OSError:
            lines = []
        for line in lines:
            try:
                rec = json.loads(line)
            except ValueError:
                break                                   # cut off mid-line when the child died
            if rec.get("head"):
                head = rec
            else:
                pages.append(rec)
                n0 = rec["index"] + 1
        if head is None:
            return None, [], reason
        last = min(head["pages_total"], MAX_PAGES_PER_FILE)
        if ok or n0 >= last:
            return head, pages, None
        w, h = (head["sizes"][n0] if n0 < len(head["sizes"]) else (0, 0))
        bad = page_record(name, fi, n0, w, h, "")
        bad["heavy"] = True
        pages.append(bad)
        warnings.append(f"Plans: {_label(bad)} was too heavy for the image reader ({reason}); "
                        "it was sent to Claude as the PDF page itself.")
        n0 += 1
        restarts += 1
        if n0 >= last:
            return head, pages, None
        if restarts >= MAX_CHILD_RESTARTS:
            for i in range(n0, last):
                w, h = head["sizes"][i] if i < len(head["sizes"]) else (0, 0)
                rec = page_record(name, fi, i, w, h, "")
                rec["heavy"] = True
                pages.append(rec)
            warnings.append(f"Plans: '{name}' kept stopping the image reader; its last {last - n0} page(s) "
                            "were sent to Claude as the PDF itself.")
            return head, pages, None


def _upload_file(path, filename, timeout=300):
    """Stream a PDF from disk to the Anthropic Files API; returns its file_id."""
    import http.client
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        raise PlanError("ANTHROPIC_API_KEY is not set on this server")
    boundary = "----OCCPlans" + os.urandom(12).hex()
    safe = re.sub(r'[^A-Za-z0-9._ -]', "_", filename or "plans.pdf")
    pre = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{safe}\"\r\n"
           "Content-Type: application/pdf\r\n\r\n").encode()
    post = f"\r\n--{boundary}--\r\n".encode()
    size = os.path.getsize(path)
    conn = http.client.HTTPSConnection("api.anthropic.com", timeout=timeout)
    try:
        conn.putrequest("POST", "/v1/files")
        conn.putheader("x-api-key", key)
        conn.putheader("anthropic-version", "2023-06-01")
        conn.putheader("anthropic-beta", FILES_API_BETA)
        conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
        conn.putheader("Content-Length", str(len(pre) + size + len(post)))
        conn.endheaders()
        conn.send(pre)
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(256 * 1024)
                if not chunk:
                    break
                conn.send(chunk)
        conn.send(post)
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", "replace")
    finally:
        conn.close()
    if resp.status >= 300:
        raise PlanError(f"Files API upload answered HTTP {resp.status}: {body[:300]}")
    try:
        return json.loads(body)["id"]
    except (ValueError, KeyError):
        raise PlanError("Files API upload gave no file id")


def _delete_file(file_id, timeout=30):
    """Best effort: remove an uploaded plan PDF once the takeoff is done."""
    import http.client
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key or not file_id:
        return
    conn = http.client.HTTPSConnection("api.anthropic.com", timeout=timeout)
    try:
        conn.request("DELETE", f"/v1/files/{file_id}", headers={
            "x-api-key": key, "anthropic-version": "2023-06-01", "anthropic-beta": FILES_API_BETA})
        conn.getresponse().read()
    except Exception:
        pass
    finally:
        conn.close()


def pdf_fallback_blocks(heavy, tmpdir, warnings, stats, upload_fn=None):
    """heavy: [{"path", "name", "fi", "pages": [0-based] or None (whole file), "labels": [...]}].
    Cuts those pages out with pypdf (capped child) and uploads them. Returns
    (blocks, file_ids, sent) where sent is {(fi, index)} of pages now in a PDF block
    (index None = the whole file)."""
    blocks, file_ids, sent = [], [], set()
    for h in heavy:
        out = os.path.join(tmpdir, f"cut_{h['fi']}.pdf")
        ok, reason, peak = _run_child("extract", {"path": h["path"], "pages": h["pages"], "out": out}, tmpdir)
        stats["peak_mb"] = max(stats.get("peak_mb", 0), peak)
        upload_path, idx, total = out, h["pages"], None
        if ok:
            try:
                with open(out + ".json") as fh:
                    meta = json.load(fh)
                idx, total = meta["pages"], meta["pages_total"]
            except (OSError, ValueError, KeyError):
                ok = False
        if not ok:
            if h["pages"] is not None or os.path.getsize(h["path"]) > 30_000_000:
                warnings.append(f"Plans: couldn't cut the heavy pages out of '{h['name']}' ({reason}); "
                                "those pages went in as text only. Check them by hand.")
                continue
            upload_path, idx = h["path"], None          # whole file as it is
        try:
            file_id = (upload_fn or _upload_file)(upload_path, h["name"])
        except Exception as e:
            warnings.append(f"Plans: couldn't send '{h['name']}' to Claude as a PDF ({e}); "
                            "its heavy pages went in as text only. Check them by hand.")
            continue
        file_ids.append(file_id)
        if idx is None or h["pages"] is None:
            what = (f"the whole file ({total} pages; only the first {len(idx)} included)"
                    if total and idx and total > len(idx) else "the whole file")
            for i in (idx or [None]):
                sent.add((h["fi"], i))
        else:
            what = "page(s) " + ", ".join(str(i + 1) for i in idx) + " of the original file, in that order"
            sent.update((h["fi"], i) for i in idx)
        blocks.append({"type": "text", "text": (
            f"=== PDF: {h['name']}, {what} ===\nThese sheets were too heavy for our image renderer, so this is "
            "the PDF itself. Read them the same way as the images: cite them by sheet number, or as "
            f"\"{h['name']} p.N\" using the ORIGINAL page number.")})
        blocks.append({"type": "document", "source": {"type": "file", "file_id": file_id}, "title": h["name"]})
    return blocks, file_ids, sent


def download_to(url, path, limit=MAX_FILE_BYTES):
    """Stream a file to disk (never all in memory)."""
    req = urllib.request.Request(url, headers={"User-Agent": "occ-estimator"})
    got = 0
    with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT) as r, open(path, "wb") as fh:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            got += len(chunk)
            if got > limit:
                raise PlanError("file is too large")
            fh.write(chunk)
    return got

# ── The takeoff call ─────────────────────────────────────────────────────────

TAKEOFF_PROMPT = """You are doing a plan takeoff for Owners Choice Construction (OCC), a design-build \
renovation contractor. You are given every sheet of the plan set(s) stored on one job: each page's PDF \
text layer (exact text from the file) and sharp images. Floor plans and schedules come as overlapping \
tiles; read across tiles and count each item once where tiles overlap.

YOUR JOB: write down the sizes and counts a ballpark budget needs, with no guessing presented as fact.

RULES (these matter more than completeness):
- Use numbers written on the plans. Every number gets the sheet it came from ("A1.1" or "file p.3") and a \
method: printed (an area or total printed on the sheet), dimension (from dimension strings), schedule \
(window/door/fixture schedule), count (you counted symbols), scaled (measured against a labeled dimension \
on the same sheet), estimated (anything else). Never mark a value printed or dimension unless you read \
those digits.
- Scaling: only when a length is not labeled. Measure it against a labeled dimension on the same sheet \
(not the printed scale alone, since sets are often printed at half size), say which labeled dimension \
you used in note, and use method scaled.
- Text layer vs image: when the text layer has the number, trust it over your reading of the image.
- If you can't read something, put it in unreadable; do not fill it in.
- Existing vs new: for renovations, mark each room and area existing, new or renovated from demo/proposed \
labels, wall hatching and notes. Say what the plans show; the scope decides what's in the job.
- Two plan sets that disagree: use the newer one (date in the title block or file name) and put the \
difference in conflicts.
- If the set covers several buildings (cottages, units), list each building; when identical units repeat, \
give the count.
- Room sf: from its labeled dimensions (L x W) when shown; otherwise printed sf; otherwise leave null.

Measure object M = {"value": number|null, "sheet": "...", "method": "printed|dimension|schedule|count|\
scaled|estimated", "note": "..."}.

Reply with ONE JSON object, nothing else:
{
 "plan_set": {"files": [{"name": "", "date": "", "designer": "", "sheets": [{"page": 1, "sheet": "", \
"title": "", "scale": ""}]}], "newest": ""},
 "buildings": [{"name": "", "count": 1, "stories": M, "heated_sf": M, "total_under_roof_sf": M, \
"garage_sf": M, "porch_sf": M, "deck_sf": M, "addition_sf": M, "renovated_sf": M, "footprint": \
{"length_ft": M, "width_ft": M}, "levels": [{"name": "", "printed_sf": M, "overall_length_ft": M, \
"overall_width_ft": M}], "ceiling_heights": [{"where": "", "height_ft": M}]}],
 "rooms": [{"building": "", "level": "", "name": "", "status": "existing|new|renovated", "length_ft": M, \
"width_ft": M, "sf": M}],
 "windows": {"count": M, "schedule": [{"mark": "", "size": "", "type": "", "qty": 1, "sheet": ""}]},
 "exterior_doors": [{"type": "", "size": "", "qty": 1, "sheet": ""}],
 "interior_doors": {"count": M, "pocket": M, "bifold_or_closet": M},
 "plumbing_fixtures": [{"room": "", "fixture": "", "qty": 1, "sheet": ""}],
 "kitchen": {"cabinet_lf_base": M, "cabinet_lf_upper": M, "island": "", "countertop_sf": M},
 "built_ins": [{"where": "", "lf": M}],
 "fireplaces": M,
 "roof": {"pitch": "", "material": "", "area_sf": M},
 "exterior": {"siding": "", "siding_sf": M, "trim_notes": ""},
 "foundation": {"type": "", "perimeter_lf": M, "area_sf": M},
 "structural_notes": [""], "demo_notes": [""], "other_notes": [""],
 "conflicts": [""], "unreadable": [""]
}
Leave out keys you have nothing for rather than filling them with nulls."""


def call_takeoff(blocks, attempts=3):
    body = {"model": qp.model(), "max_tokens": MAX_TOKENS, "stream": True, "system": TAKEOFF_PROMPT,
            "messages": [{"role": "user", "content": blocks + [{"type": "text", "text": "Write the JSON now."}]}],
            "output_config": {"effort": "high"}, "fallbacks": "default"}
    betas = [qp.FALLBACK_BETA]
    if any(b.get("type") == "document" for b in blocks):
        betas.append(FILES_API_BETA)
    last = None
    for attempt in range(1, attempts + 1):
        try:
            return qp._post_stream(body, betas)
        except qp.ClaudeError as e:
            last = e
            if "fallback" in str(e).lower() and qp.FALLBACK_BETA in betas:
                body.pop("fallbacks", None)
                betas = [b for b in betas if b != qp.FALLBACK_BETA]
                continue
            if not e.retryable or attempt == attempts:
                break
            time.sleep(10 * attempt)
    raise PlanError(f"plan takeoff call failed: {last}")


def parse_takeoff(text):
    start, end = (text or "").find("{"), (text or "").rfind("}")
    if start < 0 or end <= start:
        raise PlanError("the plan takeoff had no JSON object")
    try:
        obj = json.loads(text[start:end + 1])
    except ValueError as e:
        raise PlanError(f"the plan takeoff was not valid JSON: {e}")
    if not isinstance(obj, dict):
        raise PlanError("the plan takeoff was not a JSON object")
    return obj


# ── Checks in code ───────────────────────────────────────────────────────────

def _val(m):
    if isinstance(m, dict):
        m = m.get("value")
    try:
        return float(m) if m is not None and m != "" else None
    except (TypeError, ValueError):
        return None


def _where(m):
    return f" ({m.get('sheet')})" if isinstance(m, dict) and m.get("sheet") else ""


_UNITS = {"sf": "SF", "lf": "LF", "ft": "ft", "sy": "SY", "cy": "CY"}


def _plain_path(path):
    """'buildings[Duplex].total_under_roof_sf' -> 'Total under roof SF';
    'rooms[Kitchen].width_ft' -> 'Kitchen width ft'. Building and level names
    are dropped (the flag is read for one job), room names are kept."""
    words = []
    for key, name in re.findall(r"([A-Za-z_]+)(?:\[([^\]]*)\])?", path or ""):
        if key in ("buildings", "levels"):
            continue
        if key == "rooms":
            if name:
                words.append(name)
            continue
        words.extend(_UNITS.get(w, w) for w in key.split("_") if w)
    text = " ".join(words) or "A size"
    return text[0].upper() + text[1:]


def _walk_measures(node, path=""):
    if isinstance(node, dict):
        if "method" in node and "value" in node:
            yield path, node
            return
        for k, v in node.items():
            yield from _walk_measures(v, f"{path}.{k}" if path else k)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            name = v.get("name") if isinstance(v, dict) and v.get("name") else str(i)
            yield from _walk_measures(v, f"{path}[{name}]")


def check(takeoff):
    """Flags (plain sentences) for anything that doesn't add up or wasn't read
    off the plans. Also writes them into takeoff['checks']."""
    flags = []
    rooms = [r for r in takeoff.get("rooms") or [] if isinstance(r, dict)]

    for r in rooms:
        name = f"{r.get('building') + ' ' if r.get('building') else ''}{r.get('name') or 'a room'}"
        L, W, sf = _val(r.get("length_ft")), _val(r.get("width_ft")), _val(r.get("sf"))
        for dim, v in (("length", L), ("width", W)):
            if v is not None and (v < 3 or v > 60):
                flags.append(f"Plans: {name} {dim} of {v:g} ft looks wrong{_where(r.get(dim + '_ft'))}.")
        if L and W and sf and abs(L * W - sf) / sf > 0.10:
            flags.append(f"Plans: {name} is {L:g} x {W:g} ft ({L * W:.0f} SF) but its SF reads {sf:.0f}"
                         f"{_where(r.get('sf'))}.")

    for b in takeoff.get("buildings") or []:
        if not isinstance(b, dict):
            continue
        bname = b.get("name") or "the building"
        heated = _val(b.get("heated_sf"))
        mine = [r for r in rooms if not r.get("building") or r.get("building") == b.get("name")
                or len(takeoff.get("buildings") or []) == 1]
        room_sum = 0.0
        for r in mine:
            sf = _val(r.get("sf"))
            if sf is None and _val(r.get("length_ft")) and _val(r.get("width_ft")):
                sf = _val(r.get("length_ft")) * _val(r.get("width_ft"))
            room_sum += sf or 0
        if heated and room_sum:
            ratio = room_sum / heated
            if ratio < 0.80 or ratio > 1.05:
                flags.append(f"Plans: {bname} rooms add up to {room_sum:.0f} SF against {heated:.0f} heated SF "
                             f"printed{_where(b.get('heated_sf'))} ({ratio:.0%}; rooms normally come to 80-100% "
                             "because walls and halls aren't counted). Check the room sizes.")
        for lv in b.get("levels") or []:
            if not isinstance(lv, dict):
                continue
            ps, L, W = _val(lv.get("printed_sf")), _val(lv.get("overall_length_ft")), _val(lv.get("overall_width_ft"))
            if ps and L and W and ps > L * W * 1.02:
                flags.append(f"Plans: {bname} {lv.get('name') or 'level'} prints {ps:.0f} SF but its overall "
                             f"{L:g} x {W:g} ft box is only {L * W:.0f} SF.")

    guessed = [(p, m) for p, m in _walk_measures(takeoff) if m.get("method") in ("scaled", "estimated")
               and m.get("value") not in (None, "")]
    for p, m in guessed[:25]:
        how = "measured off the drawing" if m.get("method") == "scaled" else "estimated"
        sheet = f" on {m['sheet']}" if m.get("sheet") else ""
        note = str(m.get("note") or "").strip().rstrip(".")
        flags.append(f"{_plain_path(p)}: about {m.get('value')} ({how}{sheet})."
                     f"{' ' + note + '.' if note else ''}")
    if len(guessed) > 25:
        flags.append(f"Plans: {len(guessed) - 25} more values were scaled or estimated.")
    for c in takeoff.get("conflicts") or []:
        if c:
            flags.append(f"Plans conflict: {c}")
    for u in takeoff.get("unreadable") or []:
        if u:
            flags.append(f"Plans unreadable: {u}")
    takeoff["checks"] = flags
    return flags


# ── The whole read ───────────────────────────────────────────────────────────

def _empty(note=None, **extra):
    out = {"used": False, "files": [], "skipped": [], "pages": [], "not_shown": [], "takeoff": None,
           "flags": [], "cost_usd": None, "note": note}
    out.update(extra)
    return out


def read_for_job(job_id, jobtread_query, warnings, download_fn=None, call_fn=None,
                 upload_fn=None, delete_fn=None):
    """Read the job's plans. Never raises: problems go to warnings and the
    result says used=False. PDFs are streamed to a temp folder and every pdfium
    step runs in a memory-capped child process, one at a time per server."""
    if not enabled():
        return _empty("Plan reading is switched off (BALLPARK_PLANS=off).")
    try:
        files = job_files(jobtread_query, job_id)
    except Exception as e:
        warnings.append(f"Couldn't list the job's files to look for plans: {e}")
        return _empty("couldn't list files")
    chosen, skipped = pick_plan_files(files)
    if not chosen:
        return _empty("No plan PDFs on the job.", skipped=skipped)

    stats = {}
    with _CHILD_LOCK, tempfile.TemporaryDirectory(prefix="plans_") as tmpdir:
        paths, pages, used_files, heavy = [], [], [], []
        for k, f in enumerate(chosen):
            name = f.get("name")
            path = os.path.join(tmpdir, f"file_{k}.pdf")
            try:
                if download_fn:
                    with open(path, "wb") as fh:
                        fh.write(download_fn(f["url"]))
                else:
                    download_to(f["url"], path)
            except Exception as e:
                warnings.append(f"Couldn't download plan file '{name}': {e}")
                continue
            named_plan = any(w in (name or "").lower() for w in PLAN_NAME_WORDS)
            fi = len(paths)
            head, fpages, reason = _scan_in_children(path, name, fi, tmpdir, warnings, stats)
            if head is None:
                if not named_plan:
                    warnings.append(f"Couldn't open '{name}' as a PDF: {reason}.")
                    continue
                warnings.append(f"Plans: '{name}' was too heavy for the image reader ({reason}); "
                                "it was sent to Claude as the PDF itself.")
                heavy.append({"path": path, "name": name, "fi": f"x{k}", "pages": None})
                used_files.append({"name": name, "pages": None, "uploaded": f.get("createdAt"), "sent_as_pdf": True})
                continue
            sizes = head["sizes"]
            if not any(plan_like(w, h) for w, h in sizes) and not named_plan:
                skipped.append(f"{name} (letter-size pages, not a plan set)")
                continue
            cut = max(0, head["pages_total"] - MAX_PAGES_PER_FILE)
            if cut:
                warnings.append(f"Plans: only the first {MAX_PAGES_PER_FILE} pages of '{name}' were read "
                                f"({cut} more not read).")
            paths.append(path)
            pages += fpages
            hv = [q["index"] for q in fpages if q.get("heavy")]
            if hv:
                heavy.append({"path": path, "name": name, "fi": fi, "pages": hv})
            used_files.append({"name": name, "pages": head["pages_total"], "uploaded": f.get("createdAt")})
        if not pages and not heavy:
            return _empty("No readable plan PDFs on the job.", skipped=skipped)
        plan_layout(pages)
        rendered, failed = _render_in_children(paths, pages, tmpdir, warnings, stats) if pages else ({}, set())
        for n in sorted(failed):            # too heavy to render: send those sheets as the PDF too
            p = pages[n]
            h = next((h for h in heavy if h["fi"] == p["fi"]), None)
            if h is None:
                h = {"path": paths[p["fi"]], "name": p["file"], "fi": p["fi"], "pages": []}
                heavy.append(h)
            if p["index"] not in h["pages"]:
                h["pages"].append(p["index"])
        for h in heavy:
            if h["pages"]:
                h["pages"].sort()
        doc_blocks, file_ids, sent = pdf_fallback_blocks(heavy, tmpdir, warnings, stats, upload_fn)
        for p in pages:
            if (p["fi"], p["index"]) in sent:
                p["pdf_sent"] = True
    blocks, not_shown = build_blocks(pages, rendered, failed)
    blocks = doc_blocks + blocks
    rendered = None

    page_list = [{"file": p["file"], "page": p["page"], "sheet": p.get("sheet"), "kind": p["kind"],
                  "size_in": f"{p['w_in']:.0f}x{p['h_in']:.0f}", "scales": [s for s, _ in p.get("scales") or []],
                  "shown": p.get("shown") or "not shown"} for p in pages]
    too_many = [p for p in pages if "too many sheets" in (p.get("shown") or "")]
    if too_many:
        warnings.append(f"Plans: {len(too_many)} sheet(s) weren't shown as images (too many sheets): "
                        + ", ".join(_label(p) for p in too_many[:8]) + ("..." if len(too_many) > 8 else ""))
    if not any(b["type"] in ("image", "document") for b in blocks) and not any(p["text"] for p in pages):
        warnings.append("Plans: no sheet could be read (no images and no text). The budget was built without them.")
        _cleanup_files(file_ids, delete_fn)
        return _empty("nothing readable", files=used_files, skipped=skipped, pages=page_list, not_shown=not_shown)
    try:
        try:
            text, stop, usage, served = _takeoff(blocks, call_fn)
        except Exception as e:
            if not file_ids:
                raise
            # The PDF pages may be what broke it: try once more with the images and text only.
            warnings.append(f"Plans: the takeoff failed with the PDF pages included ({e}); "
                            "retried without them, so those sheets went in as text only.")
            blocks = [b for b in blocks if b["type"] != "document" and not b.get("text", "").startswith("=== PDF:")]
            if not blocks:
                raise
            text, stop, usage, served = _takeoff(blocks, call_fn)
        takeoff = parse_takeoff(text)
    except Exception as e:
        warnings.append(f"The plans were found but couldn't be read: {e}. The budget was built without them.")
        return _empty("takeoff failed", files=used_files, skipped=skipped, pages=page_list, not_shown=not_shown)
    finally:
        blocks = None
        _cleanup_files(file_ids, delete_fn)
    try:
        cost = qp.run_cost(usage, served)
    except Exception:
        cost = None
    flags = check(takeoff)
    warnings.extend(flags)
    return {"used": True, "files": used_files, "skipped": skipped, "pages": page_list, "not_shown": not_shown,
            "takeoff": takeoff, "flags": flags, "cost_usd": cost, "model": served, "note": None,
            "reader_peak_mb": round(stats.get("peak_mb", 0))}

def _takeoff(blocks, call_fn):
    text, stop, usage, served = (call_fn or call_takeoff)(blocks)
    if stop == "max_tokens":
        raise PlanError("the plan takeoff was cut off (max tokens)")
    return text, stop, usage, served


def _cleanup_files(file_ids, delete_fn=None):
    for fid in file_ids or ():
        try:
            (delete_fn or _delete_file)(fid)
        except Exception:
            pass


def scope_text(plans):
    """The takeoff as a block for the scope extraction (ballpark_scope)."""
    if not plans or not plans.get("used") or not plans.get("takeoff"):
        return None
    t = dict(plans["takeoff"])
    t.pop("checks", None)
    body = json.dumps(t, indent=1)[:40000]
    flags = plans.get("flags") or []
    lines = ["PLAN TAKEOFF (read from the plan PDFs stored in JobTread: "
             + "; ".join(f"{f['name']} ({f['pages'] or '?'} pages)" for f in plans.get("files") or []) + ").",
             "Every value says its sheet and how it was found. printed/dimension/schedule/count values were read "
             "off the plans; scaled/estimated values are not.",
             body]
    if flags:
        lines.append("CHECKS ON THE TAKEOFF (code-run; treat flagged values as estimates and ask about them):\n"
                     + "\n".join(f"- {f}" for f in flags))
    return "\n".join(lines)


if __name__ == "__main__":          # the capped child process (see _run_child)
    import sys
    if sys.argv[1] == "extract":
        with open(sys.argv[2]) as fh:
            sys.exit(_extract_child(json.load(fh)))
    sys.exit(_child(sys.argv[1], sys.argv[2]))

