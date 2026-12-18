#!/usr/bin/python3
"""Step 2 of the car badge catalog: find a badge picture for each row of badges-to-find.csv.

Per badge:
  1. search Wikimedia Commons ("<make> emblem", "<make> <model> badge", ...) + the make's Wikidata logo as a fallback
  2. Claude Haiku looks at up to 12 thumbnails, picks the best picture of the actual badge and boxes it
  3. download the original, crop to the box, cut out the background (rembg), and have Haiku check the cut-out;
     if it's bad, try the next-best picture
  4. save into the badge's folder: original.<ext>, clean.png (transparent), screen.jpg (1600px on dark, for the TV),
     info.json (source page, author, license, what was picked and why)

Resumable: progress lives in the `badges` table of catalog/catalog.db; finished rows are skipped.
Usage: catalog_images.py [--tier 1] [--kind make|model|all] [--limit N] [--only "Make" ["Model"]] [--no-telegram]
"""
import argparse, csv, io, json, os, re, sqlite3, sys, time, traceback, urllib.parse, urllib.request
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from PIL import Image, ImageOps

import claude_vision as cv
import render_badge as rb
from catalog_build import CAT, DB, UA, get_json, log, norm

API = "https://commons.wikimedia.org/w/api.php"
HAIKU = cv.HAIKU
SONNET = "claude-sonnet-5-5"   # better at exact boxes and before/after checks; used for those two steps
FINE = os.environ.get("CATALOG_FINE_MODEL", SONNET)
PRICES = {HAIKU: (0.10, 0.50), "claude-sonnet-5-5": (2.0, 10.0)}  # $ per million tokens (in, out)
SCREEN = 1600
Image.MAX_IMAGE_PIXELS = 200_000_000

PICK_SCHEMA = {
    "type": "object",
    "properties": {
        "best": {"type": "integer", "description": "index of the best image, or -1 if none shows the badge"},
        "backup": {"type": "integer", "description": "second-best index, or -1"},
        "kind": {"type": "string", "enum": ["badge_closeup", "badge_on_car", "logo_drawing", "none"]},
        "box": {"type": "object", "description": "badge position in the best image, 0-1000 scale",
                "properties": {k: {"type": "integer"} for k in ("x0", "y0", "x1", "y1")},
                "required": ["x0", "y0", "x1", "y1"], "additionalProperties": False},
        "backup_box": {"type": "object",
                       "properties": {k: {"type": "integer"} for k in ("x0", "y0", "x1", "y1")},
                       "required": ["x0", "y0", "x1", "y1"], "additionalProperties": False},
        "note": {"type": "string"},
    },
    "required": ["best", "backup", "kind", "box", "backup_box", "note"],
    "additionalProperties": False,
}
PICK_PROMPT = """We are building a picture library of car badges for a boy who collects them. Wanted: {what}.

Above are {n} candidate images (numbered from 0, in order). Pick the one that best shows that exact badge:
- best: a sharp close-up photo of the real metal/plastic badge or emblem as mounted on the car;
- fine: a car photo where the badge is clearly visible and large enough to crop out;
- fallback: a clean logo drawing of the same mark.
Reject images where it's the wrong make or model, the badge is tiny or blurry, or it's only text in a document.
Box the badge tightly in the chosen image (0-1000 coordinates, x left->right, y top->bottom). Also give a backup
choice and its box. If nothing qualifies, best = -1."""

CHECK_SCHEMA = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}, "problem": {"type": "string"}},
    "required": ["ok", "problem"],
    "additionalProperties": False,
}
CHECK_PROMPT = """Image 1 is a photo; image 2 is our cut-out of {what} from it, shown on a dark background.
Compare them. Judge only that one badge (the photo may show other badges or lettering too; ignore those).
ok = true only if the cut-out contains that WHOLE badge (no letters, wings, rims or other parts of it chopped off) and is not covered by big chunks of leftover car paint, grille or background.
Small edge imperfections are fine. Otherwise ok = false and say what's wrong in a few words."""


IMAGES_DB = os.path.join(CAT, "images.db")


def open_images_db():
    """Picture progress lives in its own file so it never waits on catalog.db's writer (the vPIC crawl)."""
    db = sqlite3.connect(IMAGES_DB, timeout=60)
    db.execute("""CREATE TABLE IF NOT EXISTS badges (folder TEXT PRIMARY KEY, make TEXT, model TEXT, kind TEXT,
        status TEXT, original TEXT, clean TEXT, source_url TEXT, file_page TEXT, author TEXT, license TEXT,
        note TEXT, checked TEXT)""")
    # review page (:8282/catalog-review): keep / wrong / retry (+ note); rejected = JSON list of Commons file titles
    cols = {r[1] for r in db.execute("PRAGMA table_info(badges)")}
    for c in ("review", "review_note", "reviewed_at", "rejected"):
        if c not in cols:
            db.execute(f"ALTER TABLE badges ADD COLUMN {c} TEXT")
    return db


def make_logo(make):
    try:
        return json.load(open(os.path.join(CAT, "make-logos.json"))).get(make)
    except (OSError, ValueError):
        return None


def download_url(ii):
    """Wikimedia asks bots to fetch its standard thumbnail widths, not big originals."""
    if ii.get("mime") == "image/svg+xml" or ii.get("width", 0) > 1920:
        return ii["thumburl"].replace("/330px-", "/1920px-")
    return ii["url"]


def commons_search(q, limit=8):
    params = {"action": "query", "format": "json", "generator": "search", "gsrsearch": q, "gsrnamespace": 6,
              "gsrlimit": limit, "prop": "imageinfo", "iiprop": "url|size|mime|extmetadata", "iiurlwidth": 330}
    d = get_json(API + "?" + urllib.parse.urlencode(params))
    pages = sorted(d.get("query", {}).get("pages", {}).values(), key=lambda p: p.get("index", 99))
    return [p for p in pages if p.get("imageinfo")]


def commons_file(title):
    params = {"action": "query", "format": "json", "titles": "File:" + title, "prop": "imageinfo",
              "iiprop": "url|size|mime|extmetadata", "iiurlwidth": 330}
    d = get_json(API + "?" + urllib.parse.urlencode(params))
    return [p for p in d.get("query", {}).get("pages", {}).values() if p.get("imageinfo")]


_last_fetch = [0.0]


def fetch(url, tries=4):
    for i in range(tries):
        time.sleep(max(0, 2.0 - (time.time() - _last_fetch[0])))  # at most one download every 2s (Wikimedia throttles)
        _last_fetch[0] = time.time()
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=90) as r:
                return r.read()
        except Exception as e:
            if i == tries - 1:
                raise
            time.sleep(90 * (i + 1) if getattr(e, "code", None) == 429 else 5 * (i + 1))


def meta(ii):
    em = ii.get("extmetadata", {})
    strip = lambda v: re.sub(r"<[^>]+>", "", (v or {}).get("value", "")).strip()
    return {"author": strip(em.get("Artist"))[:200], "license": strip(em.get("LicenseShortName"))[:80]}


def candidates(make, model, logo_file, rejected=()):
    # model badges are rarely photographed alone: fall back to photos of the car (rear shows the nameplate)
    qs = ([f"{make} {model} emblem", f"{make} {model} badge", f"{make} {model} nameplate", f"{make} {model} rear",
           f"{make} {model}"]
          if model else [f"{make} emblem", f"{make} badge", f"{make} hood ornament", f"{make} logo car"])
    seen, out = set(), []
    for q in qs:
        for p in commons_search(q):
            ii = p["imageinfo"][0]
            if p["title"] in seen or p["title"] in rejected or ii.get("mime") not in ("image/jpeg", "image/png", "image/webp", "image/svg+xml"):
                continue
            if ii.get("width", 0) < 300 and ii.get("mime") != "image/svg+xml":
                continue
            seen.add(p["title"])
            out.append(p)
        time.sleep(0.5)
        if len(out) >= 10:
            break
    if not model and logo_file and len(out) < 10:
        for p in commons_file(logo_file):
            if p["title"] not in seen and p["title"] not in rejected:
                out.append(p)
    return out[:10]


def crop_box(img, box, margin=0.35):
    """Loose crop around the badge (the boxes come back tight; the cut-out removes the extra anyway)."""
    w, h = img.size
    x0, y0, x1, y1 = (max(0, min(1000, box[k])) for k in ("x0", "y0", "x1", "y1"))
    if x1 - x0 < 15 or y1 - y0 < 15 or (x1 - x0) * (y1 - y0) > 0.55 * 1000 * 1000:
        return img  # bad box, or a close-up that already fills the frame
    bw, bh = (x1 - x0) * w / 1000, (y1 - y0) * h / 1000
    l = max(0, x0 * w / 1000 - bw * margin); t = max(0, y0 * h / 1000 - bh * margin)
    r = min(w, x1 * w / 1000 + bw * margin); b = min(h, y1 * h / 1000 + bh * margin)
    return img.crop((int(l), int(t), int(r), int(b)))


def make_clean(raw, mime, box):
    """-> (clean RGBA, screen RGB)"""
    img = Image.open(io.BytesIO(raw))
    img = ImageOps.exif_transpose(img)
    if mime == "image/svg+xml" or (img.mode in ("RGBA", "LA", "P") and "transparency" in img.info or img.mode == "RGBA"):
        rgba = img.convert("RGBA")
        if rgba.getchannel("A").getextrema()[0] < 250:  # already has a transparent background (a logo drawing)
            bbox = rgba.getchannel("A").point(lambda v: 255 if v > 20 else 0).getbbox()
            rgba = rgba.crop(bbox) if bbox else rgba
            return rgba, rb.tile(rgba, SCREEN, 0.78)
    rgb = crop_box(img.convert("RGB"), box)
    cut = rb.cutout(rgb, "isnet-general-use")
    bbox = cut.getchannel("A").point(lambda v: 255 if v > 40 else 0).getbbox()
    if not bbox:
        raise ValueError("cut-out came back empty")
    cut = cut.crop(bbox)
    return cut, rb.tile(cut, SCREEN, 0.78)


REFINE_SCHEMA = {
    "type": "object",
    "properties": {"visible": {"type": "boolean"},
                   "box": {"type": "object", "properties": {k: {"type": "integer"} for k in ("x0", "y0", "x1", "y1")},
                           "required": ["x0", "y0", "x1", "y1"], "additionalProperties": False}},
    "required": ["visible", "box"],
    "additionalProperties": False,
}
REFINE_PROMPT = """This is a zoomed-in part of a car photo. Find {what} in it and box the WHOLE badge tightly (all letters,
wings, rims), 0-1000 coordinates of this image. visible = false if it isn't in this picture."""


def refine(img, box, what):
    """Zoom into the rough box at full resolution and ask again for a tight box. -> tight crop (RGB) or None."""
    w, h = img.size
    x0, y0, x1, y1 = (max(0, min(1000, box[k])) for k in ("x0", "y0", "x1", "y1"))
    if (x1 - x0) * (y1 - y0) > 0.55 * 1000 * 1000:
        return None  # already a close-up
    zoom = crop_box(img, box, margin=2.0)  # first boxes are often a bit off: leave room to find it
    r = cv.ask_json([cv.image_block(zoom, 1000, 85), {"type": "text", "text": REFINE_PROMPT.format(what=what)}],
                    REFINE_SCHEMA, effort="low", max_tokens=4000, model=FINE)
    if not r["visible"]:
        return False
    return crop_box(zoom, r["box"], margin=0.12)


def plain_screen(crop):
    """Badge crop without background removal, letterboxed on the dark screen background."""
    c = crop.copy()
    c.thumbnail((int(SCREEN * 0.86), int(SCREEN * 0.86)), Image.LANCZOS)
    if max(c.size) < SCREEN * 0.5:  # small crops: scale up so the badge fills the screen
        f = SCREEN * 0.7 / max(c.size)
        c = crop.resize((max(1, int(crop.width * f)), max(1, int(crop.height * f))), Image.LANCZOS)
    bg = Image.new("RGB", (SCREEN, SCREEN), rb.BG)
    bg.paste(c, ((SCREEN - c.width) // 2, (SCREEN - c.height) // 2))
    return bg


CROP_PROMPT = """Image 1 is a photo; image 2 is a rectangular crop of {what} from it (background left in on purpose).
ok = true only if the crop shows the WHOLE badge, readable, as the main subject (not a wiper, plate, wheel or plain
paint). Otherwise ok = false and say what's wrong in a few words."""


def process(db, row, log, hint="", rejected=()):
    tier, make, model, kind, folder = row["Tier"], row["Make"], row["Model"], row["Badge"], row["Folder"]
    what = f"the {model} model nameplate/badge from {make}" if model else f"the {make} brand emblem/badge"
    if hint:
        what += f" (reviewer's note about the last try: {hint})"
    logo = None if model else make_logo(make)
    if logo and ("File:" + logo) in rejected:
        logo = None
    cands = candidates(make, model, logo, rejected)
    if not cands:
        return {"status": "none", "note": "no pictures found on Wikimedia Commons"}
    thumbs = []
    for p in cands:
        try:
            thumbs.append(Image.open(io.BytesIO(fetch(p["imageinfo"][0]["thumburl"]))).convert("RGB"))
        except Exception:
            thumbs.append(Image.new("RGB", (64, 64)))
    content = []
    for i, t in enumerate(thumbs):
        content += [{"type": "text", "text": f"Image {i}:"}, cv.image_block(t, 400, 80)]
    content.append({"type": "text", "text": PICK_PROMPT.format(what=what, n=len(thumbs))})
    pick = cv.ask_json(content, PICK_SCHEMA, effort="low", max_tokens=4000, model=HAIKU)
    tries = [(pick["best"], pick["box"]), (pick["backup"], pick["backup_box"])]
    problems = []
    for idx, box in tries:
        if not (0 <= idx < len(cands)):
            continue
        p = cands[idx]
        ii = p["imageinfo"][0]
        url = download_url(ii)
        raw = fetch(url)
        tight = None
        if ii.get("mime") != "image/svg+xml":
            try:
                tight = refine(ImageOps.exif_transpose(Image.open(io.BytesIO(raw))).convert("RGB"), box, what)
            except Exception as e:
                problems.append(f"#{idx} zoom: {e}")
            if tight is False:
                problems.append(f"#{idx}: badge not visible when zoomed in")
                continue
        full = {"x0": 0, "y0": 0, "x1": 1000, "y1": 1000}
        clean, screen, chk = None, None, {"ok": False, "problem": ""}
        try:
            if tight is not None:
                buf = io.BytesIO(); tight.save(buf, "PNG")
                clean, screen = make_clean(buf.getvalue(), "image/png", full)
            else:
                clean, screen = make_clean(raw, ii.get("mime"), box)
            chk = cv.ask_json([{"type": "text", "text": "Image 1:"}, cv.image_block(thumbs[idx], 400, 80),
                               {"type": "text", "text": "Image 2:"}, cv.image_block(screen, 600, 80),
                               {"type": "text", "text": CHECK_PROMPT.format(what=what)}],
                              CHECK_SCHEMA, effort="low", max_tokens=4000, model=FINE)
        except Exception as e:
            chk = {"ok": False, "problem": str(e)}
        if not chk["ok"] and tight is not None:
            # the cut-out failed (chrome letters on paint often do): keep a tight plain crop instead
            problems.append(f"#{idx} cut-out: {chk['problem']}")
            screen, clean = plain_screen(tight), None
            chk = cv.ask_json([{"type": "text", "text": "Image 1:"}, cv.image_block(thumbs[idx], 400, 80),
                               {"type": "text", "text": "Image 2:"}, cv.image_block(screen, 600, 80),
                               {"type": "text", "text": CROP_PROMPT.format(what=what)}],
                              CHECK_SCHEMA, effort="low", max_tokens=4000, model=FINE)
        if not chk["ok"]:
            problems.append(f"#{idx}: {chk['problem']}")
            continue
        d = os.path.join(CAT, folder)
        os.makedirs(d, exist_ok=True)
        ext = {"image/png": "png", "image/webp": "webp", "image/svg+xml": "png"}.get(ii.get("mime"), "jpg")
        open(os.path.join(d, f"original.{ext}"), "wb").write(raw)
        if clean is not None:
            clean.save(os.path.join(d, "clean.png"), optimize=True)
        else:
            tight.save(os.path.join(d, "crop.jpg"), quality=90)
        screen.save(os.path.join(d, "screen.jpg"), quality=88, optimize=True, progressive=True)
        info = {"make": make, "model": model, "badge": kind, "tier": tier, "picked": pick["kind"],
                "background_removed": clean is not None,
                "source_page": ii.get("descriptionurl"), "file": p["title"], **meta(ii), "note": pick["note"],
                "found": datetime.now().isoformat(timespec="seconds")}
        json.dump(info, open(os.path.join(d, "info.json"), "w"), indent=2)
        return {"status": "found" if clean is not None else "found_crop", "original": f"{folder}/original.{ext}",
                "clean": f"{folder}/clean.png" if clean is not None else f"{folder}/crop.jpg",
                "source_url": url, "file_page": ii.get("descriptionurl"), "note": pick["note"], **meta(ii)}
    if logo:  # no photo passed: the make's official logo drawing is better than nothing
        for p in commons_file(logo):
            ii = p["imageinfo"][0]
            url = download_url(ii)
            try:
                raw = fetch(url)
                clean, screen = make_clean(raw, ii.get("mime"), {"x0": 0, "y0": 0, "x1": 1000, "y1": 1000})
            except Exception as e:
                problems.append(f"logo: {e}")
                break
            d = os.path.join(CAT, folder)
            os.makedirs(d, exist_ok=True)
            ext = "png" if ii.get("mime") in ("image/svg+xml", "image/png") else "jpg"
            open(os.path.join(d, f"original.{ext}"), "wb").write(raw)
            clean.save(os.path.join(d, "clean.png"), optimize=True)
            screen.save(os.path.join(d, "screen.jpg"), quality=88, optimize=True, progressive=True)
            note = "logo drawing (no badge photo passed: " + "; ".join(problems)[:200] + ")"
            json.dump({"make": make, "model": model, "badge": kind, "tier": tier, "picked": "logo_drawing",
                       "source_page": ii.get("descriptionurl"), "file": p["title"], **meta(ii), "note": note,
                       "found": datetime.now().isoformat(timespec="seconds")}, open(os.path.join(d, "info.json"), "w"), indent=2)
            return {"status": "found", "original": f"{folder}/original.{ext}", "clean": f"{folder}/clean.png",
                    "source_url": url, "file_page": ii.get("descriptionurl"), "note": note, **meta(ii)}
    return {"status": "none", "note": ("; ".join(problems) or pick["note"])[:400]}


def save(db, row, res, review=None):
    """New result -> back to 'needs review' (review NULL). The rejected-pictures list is kept."""
    db.execute("""INSERT INTO badges (folder, make, model, kind, status, original, clean, source_url,
                  file_page, author, license, note, checked, review) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                  ON CONFLICT(folder) DO UPDATE SET make=excluded.make, model=excluded.model, kind=excluded.kind,
                  status=excluded.status, original=excluded.original, clean=excluded.clean,
                  source_url=excluded.source_url, file_page=excluded.file_page, author=excluded.author,
                  license=excluded.license, note=excluded.note, checked=excluded.checked, review=excluded.review""",
               (row["Folder"], row["Make"], row["Model"], "model" if row["Model"] else "make", res["status"],
                res.get("original"), res.get("clean"), res.get("source_url"), res.get("file_page"),
                res.get("author"), res.get("license"), res.get("note"), datetime.now().isoformat(timespec="seconds"),
                review))
    db.commit()


def review_queue(log):
    """Badges marked Wrong / Try again on the review page, one at a time, until none are left."""
    if not cv.api_ready():
        log("review queue: Claude API not ready (out of credit?); badges stay queued, nothing deleted")
        return
    db = open_images_db()
    rows = {r["Folder"]: r for r in csv.DictReader(open(os.path.join(CAT, "badges-to-find.csv")))}
    done = set()
    while True:
        q = db.execute("SELECT folder, review_note, rejected FROM badges WHERE review = 'retry' ORDER BY reviewed_at").fetchall()
        q = [x for x in q if x[0] not in done]
        if not q:
            break
        folder, note, rejected = q[0]
        done.add(folder)
        row = rows.get(folder)
        if not row:
            db.execute("UPDATE badges SET review = 'gone' WHERE folder = ?", (folder,)); db.commit()
            continue
        d = os.path.join(CAT, folder)
        for f in os.listdir(d) if os.path.isdir(d) else []:  # old picture out, so a miss doesn't leave it behind
            if f.split(".")[0] in ("original", "clean", "crop", "screen", "thumb", "info"):
                os.remove(os.path.join(d, f))
        label = f"{row['Make']} {row['Model']}".strip()
        try:
            res = process(db, row, log, hint=note or "", rejected=set(json.loads(rejected or "[]")))
        except Exception as e:
            res = {"status": "error", "note": str(e)[:300]}
        save(db, row, res, review=None if res["status"] in ("found", "found_crop") else "gave_up")
        log(f"  review retry {label}: {res['status']}  ({res.get('note', '')[:90]})  ${cost():.3f}")


def telegram(text):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from image_agent import telegram as tg
    try:
        tg(text)
    except Exception as e:
        log(f"telegram failed: {e}")


def cost():
    return sum(u["input"] / 1e6 * PRICES.get(m, (4, 20))[0] + u["output"] / 1e6 * PRICES.get(m, (4, 20))[1]
               for m, u in cv.usage_by_model.items())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tier", type=int, default=1)
    ap.add_argument("--kind", choices=["make", "model", "all"], default="all")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--only", nargs="+")
    ap.add_argument("--retry-none", action="store_true", help="also retry badges marked 'none'")
    ap.add_argument("--no-telegram", action="store_true")
    ap.add_argument("--budget", type=float, default=0, help="stop once Claude spend reaches this many dollars")
    ap.add_argument("--us-first", action="store_true", help="American makes first")
    ap.add_argument("--reverse", action="store_true", help="work from the end of the list (a second worker)")
    ap.add_argument("--review-queue", action="store_true", help="redo badges marked Wrong / Try again, then exit")
    a = ap.parse_args()
    if a.review_queue:
        return review_queue(log)
    db = open_images_db()
    rows = list(csv.DictReader(open(os.path.join(CAT, "badges-to-find.csv"))))
    done = {f: s for f, s in db.execute("SELECT folder, status FROM badges")}
    todo = [r for r in rows
            if (r["Make"] == a.only[0] and (len(a.only) == 1 or r["Model"] == a.only[1]) if a.only
                else int(r["Tier"]) <= a.tier)
            and (a.kind == "all" or (a.kind == "make") == (r["Badge"] == "Make emblem"))]
    # make emblems first, then models
    todo.sort(key=lambda r: (r["Badge"] != "Make emblem", int(r["Tier"]),
                             a.us_first and r["Country"] != "United States", r["Make"], r["Model"]))
    todo = [r for r in todo if a.only or done.get(r["Folder"]) not in ("found", "found_crop") and
            (a.retry_none or done.get(r["Folder"]) != "none")]
    if a.reverse:
        todo.reverse()
    if a.limit:
        todo = todo[:a.limit]
    started = datetime.now().isoformat(timespec="seconds")
    log(f"badge images: {len(todo)} to look for (tier <= {a.tier}, {a.kind})")
    if not a.no_telegram and len(todo) > 20:
        telegram(f"🔎 Badge catalog: starting pictures for {len(todo)} badges (tier {a.tier}, {a.kind}).")
    found = none = err = 0
    t0 = time.time()
    for i, r in enumerate(todo, 1):
        if a.budget and cost() >= a.budget:
            log(f"budget ${a.budget:.2f} reached after {i - 1} badges; stopping")
            todo = todo[:i - 1]
            break
        label = f"{r['Make']} {r['Model']}".strip()
        prev = db.execute("SELECT checked FROM badges WHERE folder = ?", (r["Folder"],)).fetchone()
        if not a.only and prev and prev[0] and prev[0] >= started:
            log(f"  [{i}/{len(todo)}] {label}: already done by the other worker; stopping")
            break  # the two workers met in the middle
        try:
            res = process(db, r, log)
        except Exception as e:
            res = {"status": "error", "note": str(e)[:300]}
            log(f"  error on {label}: {e}")
            traceback.print_exc()
        save(db, r, res)
        found += res["status"] in ("found", "found_crop")
        none += res["status"] == "none"
        err += res["status"] == "error"
        log(f"  [{i}/{len(todo)}] {label}: {res['status']}  ({res.get('note', '')[:90]})")
        if i % 25 == 0:
            log(f"  progress {i}/{len(todo)}: {found} found, {none} none, {err} errors, "
                f"${cost():.2f} so far, {(time.time() - t0) / i:.1f}s per badge")
        if not a.no_telegram and i % 500 == 0:
            telegram(f"🔎 Badge catalog: {i}/{len(todo)} checked, {found} pictures found, ${cost():.2f} spent.")
    msg = (f"Badge catalog pass done: {len(todo)} checked, {found} pictures found, {none} not found, {err} errors. "
           f"Claude cost ${cost():.2f}.")
    log(msg)
    if not a.no_telegram and len(todo) > 20:
        telegram("✅ " + msg)


if __name__ == "__main__":
    main()
