#!/usr/bin/python3
"""Step 1 of the car badge catalog: every make, model and model year we can find.

Sources
  - Wikidata: automobile models (Q3231690 and subclasses) with their brand/manufacturer and production years.
    Worldwide and historical (brass era onward).
  - NHTSA vPIC: makes registered for cars / trucks / MPVs and their models per model year (1981 onward, US market).

Writes catalog/catalog.db (SQLite; catalog/ is gitignored, local only). Safe to re-run: it resumes the vPIC
crawl where it stopped and refreshes Wikidata.

Usage: catalog_build.py [--skip-wikidata] [--skip-vpic] [--years 1981-2027]
"""
import argparse, json, os, re, sqlite3, sys, time, urllib.parse, urllib.request
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CAT = os.path.join(ROOT, "catalog")
DB = os.path.join(CAT, "catalog.db")
UA = "BadgeCatalog/0.1 (personal hobby project)"
VPIC = "https://vpic.nhtsa.dot.gov/api/vehicles"
VPIC_TYPES = ["car", "truck", "multipurpose passenger vehicle (mpv)"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS makes (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, norm TEXT UNIQUE NOT NULL,
  country TEXT, founded INTEGER, defunct INTEGER, wikidata TEXT, logo_file TEXT, vpic_id INTEGER, sources TEXT);
CREATE TABLE IF NOT EXISTS models (
  id INTEGER PRIMARY KEY, make_id INTEGER NOT NULL REFERENCES makes(id), name TEXT NOT NULL, norm TEXT NOT NULL,
  first_year INTEGER, last_year INTEGER, wikidata TEXT, sources TEXT, UNIQUE(make_id, norm));
CREATE TABLE IF NOT EXISTS model_years (
  model_id INTEGER NOT NULL REFERENCES models(id), year INTEGER NOT NULL, vehicle_type TEXT, source TEXT,
  PRIMARY KEY(model_id, year));
CREATE TABLE IF NOT EXISTS vpic_done (make_id INTEGER, vtype TEXT, year INTEGER, PRIMARY KEY(make_id, vtype, year));
CREATE TABLE IF NOT EXISTS badges (
  id INTEGER PRIMARY KEY, make_id INTEGER NOT NULL, model_id INTEGER, kind TEXT NOT NULL,  -- make | model
  status TEXT NOT NULL,             -- found | none | error
  original TEXT, clean TEXT, source_url TEXT, file_page TEXT, author TEXT, license TEXT,
  note TEXT, checked TEXT, UNIQUE(make_id, model_id, kind));
"""


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def norm(s):
    s = re.sub(r"\(.*?\)", " ", s.lower())
    return re.sub(r"[^a-z0-9]+", "", s)


def get_json(url, data=None, headers=None, tries=8):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, **(headers or {})})
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.load(r)
        except Exception as e:
            if i == tries - 1:
                raise
            wait = 10 * (i + 1)
            if getattr(e, "code", None) == 429:  # told to slow down: do what the server says, at least a minute
                try:
                    wait = max(60, int(e.headers.get("Retry-After") or 0))
                except ValueError:
                    wait = 120
            log(f"  retry {i + 1} in {wait}s ({e})")
            time.sleep(wait)


def cached(name, fn):
    """Keep finished download stages in catalog/cache/ so a crash or re-run doesn't fetch them again."""
    path = os.path.join(CAT, "cache", name + ".json")
    if os.path.exists(path):
        return json.load(open(path))
    data = fn()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    json.dump(data, open(path, "w"))
    return data


def open_db():
    os.makedirs(CAT, exist_ok=True)
    db = sqlite3.connect(DB)
    db.executescript(SCHEMA)
    return db


def add_source(old, src):
    s = set(filter(None, (old or "").split(",")))
    s.add(src)
    return ",".join(sorted(s))


def upsert_make(db, name, src, **kw):
    n = norm(name)
    if not n:
        return None
    row = db.execute("SELECT id, sources FROM makes WHERE norm=?", (n,)).fetchone()
    if row:
        sets = {k: v for k, v in kw.items() if v is not None}
        sets["sources"] = add_source(row[1], src)
        # keep the nicer spelling (Wikidata's mixed case over vPIC's ALL CAPS)
        if src == "wikidata":
            sets["name"] = name
        db.execute(f"UPDATE makes SET {', '.join(k + '=?' for k in sets)} WHERE id=?", (*sets.values(), row[0]))
        return row[0]
    cols = {"name": name, "norm": n, "sources": src, **{k: v for k, v in kw.items() if v is not None}}
    cur = db.execute(f"INSERT INTO makes ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", tuple(cols.values()))
    return cur.lastrowid


def upsert_model(db, make_id, name, src, first=None, last=None, wikidata=None):
    n = norm(name)
    if not n:
        return None
    row = db.execute("SELECT id, sources, first_year, last_year FROM models WHERE make_id=? AND norm=?",
                     (make_id, n)).fetchone()
    if row:
        f = min(x for x in (row[2], first) if x) if (row[2] or first) else None
        l = max(x for x in (row[3], last) if x) if (row[3] or last) else None
        db.execute("UPDATE models SET sources=?, first_year=?, last_year=?, wikidata=COALESCE(wikidata, ?) WHERE id=?",
                   (add_source(row[1], src), f, l, wikidata, row[0]))
        return row[0]
    return db.execute("INSERT INTO models (make_id, name, norm, first_year, last_year, wikidata, sources) "
                      "VALUES (?,?,?,?,?,?,?)", (make_id, name, n, first, last, wikidata, src)).lastrowid


# ── Wikidata ─────────────────────────────────────────────────────────────────

WD_ALL = """
SELECT ?m ?brand ?maker ?start ?end ?inc WHERE {
  ?m wdt:P31/wdt:P279* wd:Q3231690 .
  OPTIONAL { ?m wdt:P1716 ?brand } OPTIONAL { ?m wdt:P176 ?maker }
  OPTIONAL { ?m wdt:P2031 ?start }  OPTIONAL { ?m wdt:P2032 ?end }  OPTIONAL { ?m wdt:P571 ?inc }
}"""
WD_BRANDS = """
SELECT ?b ?bLabel ?countryLabel ?founded ?dissolved ?logo WHERE {
  VALUES ?b { %s }
  OPTIONAL { ?b wdt:P17 ?country }  OPTIONAL { ?b wdt:P571 ?founded }  OPTIONAL { ?b wdt:P576 ?dissolved }
  OPTIONAL { ?b wdt:P154 ?logo }
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en,de,fr,it,es,ja". }
}"""


def sparql(q):
    data = urllib.parse.urlencode({"query": q}).encode()
    return get_json("https://query.wikidata.org/sparql", data,
                    {"Accept": "application/sparql-results+json",
                     "Content-Type": "application/x-www-form-urlencoded"})["results"]["bindings"]


def year(v):
    m = re.match(r"-?(\d{4})", v or "")
    return int(m.group(1)) if m else None


def qid(uri):
    return uri.rsplit("/", 1)[-1]


LANGS = ["en", "de", "fr", "it", "es", "ja"]


def labels(ids):
    """Wikidata labels via the wbgetentities API, 50 ids per call."""
    out, ids = {}, list(ids)
    for i in range(0, len(ids), 50):
        q = urllib.parse.urlencode({"action": "wbgetentities", "ids": "|".join(ids[i:i + 50]), "props": "labels",
                                    "languages": "|".join(LANGS), "format": "json"})
        for k, e in get_json("https://www.wikidata.org/w/api.php?" + q).get("entities", {}).items():
            ls = e.get("labels", {})
            for lang in LANGS:
                if lang in ls:
                    out[k] = ls[lang]["value"]
                    break
        time.sleep(0.2)
    return out


def brand_info(ids):
    info = {}
    for i in range(0, len(ids), 100):
        for r in sparql(WD_BRANDS % " ".join("wd:" + x for x in ids[i:i + 100])):
            q = qid(r["b"]["value"])
            d = info.setdefault(q, {})
            d.setdefault("name", r["bLabel"]["value"])
            d.setdefault("country", r.get("countryLabel", {}).get("value"))
            d.setdefault("founded", year(r.get("founded", {}).get("value")))
            d.setdefault("defunct", year(r.get("dissolved", {}).get("value")))
            if r.get("logo"):
                d.setdefault("logo_file", urllib.parse.unquote(r["logo"]["value"].rsplit("/", 1)[-1]))
        time.sleep(3)
    return info


def wikidata(db):
    rows = cached("wd_models", lambda: sparql(WD_ALL))
    log(f"wikidata: {len(rows)} rows")
    models = {}
    for r in rows:
        m = models.setdefault(qid(r["m"]["value"]), {"brands": set(), "makers": set(), "years": []})
        if r.get("brand"):
            m["brands"].add(qid(r["brand"]["value"]))
        if r.get("maker"):
            m["makers"].add(qid(r["maker"]["value"]))
        for k in ("start", "end", "inc"):
            if r.get(k):
                m.setdefault(k, year(r[k]["value"]))
    # brand (P1716, e.g. Chevrolet) beats manufacturer (P176, e.g. General Motors)
    for m in models.values():
        m["make"] = sorted(m["brands"] or m["makers"])[:1]
    brand_ids = {x for m in models.values() for x in m["make"]}
    log(f"wikidata: {len(models)} models, {len(brand_ids)} makes; fetching details")
    info = cached("wd_makes", lambda: brand_info(sorted(brand_ids)))
    names = cached("wd_names", lambda: labels([q for q, m in models.items() if m["make"]]))
    log(f"wikidata: {len(names)} model names")
    make_ids, n = {}, 0
    for q, m in models.items():
        if not m["make"] or q not in names:
            continue
        b = m["make"][0]
        d = dict(info.get(b, {}))
        brand = d.pop("name", None)
        if not brand or re.fullmatch(r"Q\d+", brand):
            continue
        if b not in make_ids:
            make_ids[b] = upsert_make(db, brand, "wikidata", wikidata=b, **d)
        if not make_ids[b]:
            continue  # name with no Latin letters at all
        name = names[q]
        # "Ford Mustang" -> "Mustang" under make Ford
        if name.lower().startswith(brand.lower() + " ") and len(name) > len(brand) + 1:
            name = name[len(brand) + 1:]
        if upsert_model(db, make_ids[b], name, "wikidata", m.get("start") or m.get("inc"), m.get("end"), q):
            n += 1
    db.commit()
    log(f"wikidata: {len(make_ids)} makes, {n} model rows")


# ── NHTSA vPIC ───────────────────────────────────────────────────────────────

def vpic(db, y0, y1):
    makes = {}
    for t in VPIC_TYPES:
        for r in get_json(f"{VPIC}/GetMakesForVehicleType/{urllib.parse.quote(t)}?format=json")["Results"]:
            makes.setdefault(r["MakeId"], (r["MakeName"].strip(), set()))[1].add(t)
    log(f"vpic: {len(makes)} makes")
    done = set(db.execute("SELECT make_id, vtype, year FROM vpic_done").fetchall())
    jobs = [(mid, t, y) for mid, (_, ts) in makes.items() for t in sorted(ts) for y in range(y0, y1 + 1)
            if (mid, t, y) not in done]
    log(f"vpic: {len(jobs)} make/type/year lookups to do ({len(done)} already done)")
    make_rows = {mid: upsert_make(db, name.title() if name.isupper() and len(name) > 3 else name, "vpic", vpic_id=mid)
                 for mid, (name, _) in makes.items()}
    db.commit()
    for i, (mid, t, y) in enumerate(jobs):
        url = f"{VPIC}/GetModelsForMakeIdYear/makeId/{mid}/modelyear/{y}/vehicletype/{urllib.parse.quote(t)}?format=json"
        for r in get_json(url)["Results"]:
            m = upsert_model(db, make_rows[mid], r["Model_Name"].strip(), "vpic", y, y)
            if m:
                db.execute("INSERT OR IGNORE INTO model_years VALUES (?,?,?,?)", (m, y, t, "vpic"))
        db.execute("INSERT OR IGNORE INTO vpic_done VALUES (?,?,?)", (mid, t, y))
        if i % 100 == 0:
            db.commit()
            log(f"  vpic {i}/{len(jobs)}")
        time.sleep(0.25)
    db.commit()


def summary(db):
    q = lambda s: db.execute(s).fetchone()[0]
    return (f"{q('SELECT COUNT(*) FROM makes')} makes, {q('SELECT COUNT(*) FROM models')} models, "
            f"{q('SELECT COUNT(*) FROM model_years')} model-years")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-wikidata", action="store_true")
    ap.add_argument("--skip-vpic", action="store_true")
    ap.add_argument("--years", default=f"1981-{datetime.now().year + 1}")
    a = ap.parse_args()
    db = open_db()
    if not a.skip_wikidata:
        wikidata(db)
    if not a.skip_vpic:
        y0, y1 = map(int, a.years.split("-"))
        vpic(db, y0, y1)
    log("done: " + summary(db))
