#!/usr/bin/python3
"""Step 1b: turn catalog/catalog.db into the badge checklist + empty folder structure.

  catalog/Badge-Checklist.xlsx   Summary · Makes · Badges to find (one row per badge, with its folder)
  catalog/badges-to-find.csv     same rows as the big sheet
  catalog/badges/<Make>/_make/           brand emblem (original + clean go here later)
  catalog/badges/<Make>/<Model>/         model nameplate

"Have" = Matthew already has a badge of that make (or that model, best guess by name) in his vault.
Usage: catalog_export.py [--no-folders]
"""
import argparse, csv, json, os, re, sqlite3, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from catalog_build import CAT, DB, ROOT, norm
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

BADGES = os.path.join(CAT, "badges")


def safe(name):
    s = re.sub(r'[/\\:*?"<>|]+', "-", name).strip(" .")
    return s[:80] or "_"


CORP = re.compile(r"[,\s]+(motor car company|motor company|motor corporation|motor cars|motor vehicle|motorenwerke|motors?"
                  r"( corporation| limited| ltd)?|automobiles?|automobili|automobile company|car company|company( ltd)?"
                  r"|corporation|ag|s\.?p\.?a\.?|gmbh|inc\.?|ltd\.?|limited|co\.?)$", re.I)
GENERIC = {"general", "british", "american", "north german", "neue", "standard", "daimler"}
SKIP = re.compile(r"\b(platform|transmission|engine|chassis|concept|prototype|race car|racing car|rally car|show car"
                  r"|study|design study|bus|tractor)\b", re.I)
GEN = re.compile(r"\b((first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|eleventh|twelfth|thirteenth"
                 r"|fourteenth|\d+(st|nd|rd|th)) generation|mk\.?\s*[ivx0-9]+|facelift|series \d+)\b", re.I)
BODY = re.compile(r"\b(convertible|cabriolet|coup[eé]|estate|wagon|sedan|saloon|hatchback|roadster|spider|spyder"
                  r"|pickup|van|shooting brake|targa|limousine|tourer)\b\s*$", re.I)


def make_name(name, known):
    """'Morgan Motor Company' -> 'Morgan', unless that would leave a generic word."""
    short = re.sub(r"\s*\([^)]*\)", "", name)
    short = re.sub(r"^AB\s+", "", short)
    short = re.sub(r"\s+(cars|car|auto|marque|group|bicycles|automotive)$", "", short, flags=re.I)
    short = CORP.sub("", short).strip(" ,") or name
    if short != name and short.lower() in GENERIC:
        return name
    return short


def nameplate(name, prefixes):
    n = re.sub(r"^Category:", "", name).strip()
    for p in sorted(prefixes, key=len, reverse=True):
        if p and n.lower().startswith(p.lower() + " ") and len(n) > len(p) + 1:
            n = n[len(p) + 1:]
            break
    base = re.sub(r"\s*\([^)]*\)", "", n)
    base = GEN.sub("", base)
    for _ in range(2):
        base = BODY.sub("", base).strip(" -,")
    base = re.sub(r"\s+(typ|type)\s+\w+$", "", base, flags=re.I)
    base = re.sub(r"(?<=\D)\s+(18|19|20)\d\d$", "", base)  # "Catalina 1959" -> "Catalina" (not "1959 Ford")
    base = re.sub(r"\s{2,}", " ", base).strip(" -,")
    return base or n


def vault():
    c = json.load(open(os.path.join(ROOT, "state", "badge-collection.json")))
    have = {}
    for b in c.get("badges", c):
        have.setdefault(norm(b.get("make") or ""), []).append(norm(" ".join(filter(None, [b.get("model"), b.get("badge_name")]))))
    return have


def years(a, b):
    if a and b:
        return f"{a}" if a == b else f"{a}-{b}"
    return f"{a}-" if a else (f"-{b}" if b else "")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-folders", action="store_true")
    a = ap.parse_args()
    db = sqlite3.connect(DB)
    have = vault()
    # 1) merge makes on their cleaned-up name
    groups = {}
    raw = db.execute("SELECT id, name, country, founded, defunct, sources FROM makes").fetchall()
    logos = dict(db.execute("SELECT id, logo_file FROM makes WHERE logo_file IS NOT NULL").fetchall())
    known = {norm(r[1]) for r in raw}
    for mid, name, country, founded, defunct, src in raw:
        disp = make_name(name, known)
        g = groups.setdefault(norm(disp) or norm(name), {"name": disp, "ids": [], "names": set(), "country": None,
                                                       "founded": None, "defunct": None, "src": set()})
        g["ids"].append(mid)
        if mid in logos and (not g.get("logo") or name == disp):
            g["logo"] = logos[mid]
        g["names"].update({name, disp})
        g["country"] = g["country"] or country
        g["founded"] = min(x for x in (g["founded"], founded) if x) if (g["founded"] or founded) else None
        g["defunct"] = max(x for x in (g["defunct"], defunct) if x) if (g["defunct"] or defunct) else None
        g["src"].update((src or "").split(","))
        if name == disp and not name.isupper():
            g["name"] = disp  # prefer the clean, mixed-case spelling

    # 2) collapse models into nameplates per make
    rows, make_rows, folders, skipped = [], [], {}, 0
    for key, g in sorted(groups.items(), key=lambda kv: kv[1]["name"].lower()):
        q = ",".join("?" * len(g["ids"]))
        plates = {}
        for mo_id, mo_name, f, l, msrc in db.execute(
                f"SELECT id, name, first_year, last_year, sources FROM models WHERE make_id IN ({q})", g["ids"]):
            if SKIP.search(mo_name):
                skipped += 1
                continue
            plate = nameplate(mo_name, g["names"])
            p = plates.setdefault(norm(plate), {"name": plate, "variants": set(), "f": None, "l": None, "src": set()})
            yr = db.execute("SELECT MIN(year), MAX(year) FROM model_years WHERE model_id=?", (mo_id,)).fetchone()
            ys = [y for y in (f, l, yr[0], yr[1]) if y]
            if ys:
                p["f"] = min([p["f"]] + ys if p["f"] else ys)
                p["l"] = max([p["l"]] + ys if p["l"] else ys)
            if mo_name != plate:
                p["variants"].add(mo_name)
            p["src"].update((msrc or "").split(","))
            if len(plate) < len(p["name"]) or (p["name"].isupper() and not plate.isupper()):
                p["name"] = plate
        plates.pop("", None)
        if not plates:
            continue  # a make with no known models is usually a parent company; skip
        name, country = g["name"], g["country"] or ""
        mf = safe(name)
        while mf.lower() in folders:
            mf += "_"
        folders[mf.lower()] = key
        ys = [p[k] for p in plates.values() for k in ("f", "l") if p[k]]
        got_make = key in have or any(norm(n) in have for n in g["names"])
        src = ",".join(sorted(filter(None, g["src"])))
        tier = 1 if len(plates) >= 20 else 2 if len(plates) >= 5 else 3
        make_rows.append([tier, name, country, g["founded"] or "", g["defunct"] or "", len(plates),
                          years(min(ys), max(ys)) if ys else "", "yes" if got_make else "", src])
        rows.append([tier, name, "", "Make emblem", years(g["founded"], g["defunct"]) or (years(min(ys), max(ys)) if ys else ""),
                     country, "yes" if got_make else "", f"badges/{mf}/_make", "", src])
        seen = set()
        hv = [h for n in g["names"] for h in have.get(norm(n), [])]
        for pk, p in sorted(plates.items(), key=lambda kv: kv[1]["name"].lower()):
            d = safe(p["name"])
            while d.lower() in seen or d.lower() == "_make":
                d += "_"
            seen.add(d.lower())
            got = len(pk) >= 3 and any(pk in h for h in hv)
            rows.append([tier, name, p["name"], "Model nameplate", years(p["f"], p["l"]), country, "probably" if got else "",
                         f"badges/{mf}/{d}", "; ".join(sorted(p["variants"]))[:500],
                         ",".join(sorted(filter(None, p["src"])))])
    json.dump({g["name"]: g.get("logo") for g in groups.values() if g.get("logo")},
              open(os.path.join(CAT, "make-logos.json"), "w"), indent=1, ensure_ascii=False)
    print(f"skipped {skipped} non-car entries (platforms, engines, concepts, race cars)")

    hdr = ["Tier", "Make", "Model", "Badge", "Years", "Country", "Matthew has it", "Folder", "Also listed as", "Source"]
    with open(os.path.join(CAT, "badges-to-find.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(hdr)
        w.writerows(rows)

    wb = Workbook()
    bold, head = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="2C3238")
    s = wb.active
    s.title = "Summary"
    n_make = sum(1 for r in rows if r[3] == "Make emblem")
    summary = [("Badges to find", len(rows)), ("Make emblems", n_make), ("Model nameplates", len(rows) - n_make),
               ("Makes Matthew already has", sum(1 for r in make_rows if r[7])),
               ("Model badges he probably has", sum(1 for r in rows if r[6] == "probably")),
               ("Tier 1 makes (20+ models)", sum(1 for r in make_rows if r[0] == 1)),
               ("Tier 2 makes (5-19 models)", sum(1 for r in make_rows if r[0] == 2)),
               ("Tier 3 makes (1-4 models)", sum(1 for r in make_rows if r[0] == 3)),
               ("Model-years on file (NHTSA)", db.execute("SELECT COUNT(*) FROM model_years").fetchone()[0]),
               ("Sources", "Wikidata (worldwide, all eras) + NHTSA vPIC (US, 1981 onward)")]
    for r in summary:
        s.append(r)
    s.column_dimensions["A"].width = 30
    s.column_dimensions["B"].width = 60

    def sheet(title, h, data, widths):
        ws = wb.create_sheet(title)
        ws.append(h)
        for c in ws[1]:
            c.font, c.fill = bold, head
        for r in data:
            ws.append(r)
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        for i, wdt in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(i)].width = wdt

    sheet("Makes", ["Tier", "Make", "Country", "Founded", "Ended", "Models", "Model years", "Matthew has one", "Source"],
          make_rows, [6, 26, 18, 10, 10, 9, 13, 16, 14])
    sheet("Badges to find", hdr, rows, [6, 24, 30, 16, 12, 18, 15, 40, 50, 14])
    wb.save(os.path.join(CAT, "Badge-Checklist.xlsx"))

    if not a.no_folders:
        for r in rows:
            os.makedirs(os.path.join(CAT, r[7]), exist_ok=True)
    print(f"{len(make_rows)} makes, {len(rows)} badges to find -> {CAT}/Badge-Checklist.xlsx")


if __name__ == "__main__":
    main()
