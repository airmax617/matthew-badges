"""Export the badge catalog's pictures to public/library/ for matthewspivak.com/library.

Includes every found badge not marked Wrong (same rule as the local /tv screen). Writes
public/library/library.json, img/<id>.jpg (1000px) and thumb/<id>.jpg (160px); drops pictures that left the list.
With --push it commits and pushes public/library (the site reads it from GitHub raw, no redeploy).
"""
import argparse, csv, hashlib, json, os, sqlite3, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CAT = os.path.join(ROOT, "catalog")
OUT = os.path.join(ROOT, "public", "library")
NAMES = {"People's Republic of China": "China", "United States of America": "United States"}


def pid(folder):
    return hashlib.sha1(folder.encode()).hexdigest()[:12]


def resized(src, dst, size, quality):
    if os.path.isfile(dst) and os.path.getmtime(dst) >= os.path.getmtime(src):
        return
    from PIL import Image
    im = Image.open(src).convert("RGB")
    im.thumbnail((size, size))
    im.save(dst, "JPEG", quality=quality, optimize=True, progressive=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--push", action="store_true")
    a = ap.parse_args()
    rows = {r["Folder"]: r for r in csv.DictReader(open(os.path.join(CAT, "badges-to-find.csv")))}
    db = sqlite3.connect(os.path.join(CAT, "images.db"))
    db.row_factory = sqlite3.Row
    for d in ("img", "thumb"):
        os.makedirs(os.path.join(OUT, d), exist_ok=True)
    makes, keep = {}, set()
    for r in db.execute("""SELECT folder, make, model, author, license, file_page FROM badges
                           WHERE status IN ('found','found_crop') AND (review IS NULL OR review = 'keep')"""):
        c = rows.get(r["folder"])
        src = os.path.join(CAT, r["folder"], "screen.jpg")
        if not c or not os.path.isfile(src):
            continue
        i = pid(r["folder"])
        resized(src, os.path.join(OUT, "img", i + ".jpg"), 1000, 80)
        resized(src, os.path.join(OUT, "thumb", i + ".jpg"), 160, 75)
        keep.add(i)
        country = NAMES.get(c["Country"], c["Country"])
        m = makes.setdefault(r["make"], {"make": r["make"], "country": country, "emblem": None, "models": [], "matthew": False})
        it = {"id": i, "years": c["Years"], "credit": {"author": r["author"], "license": r["license"], "page": r["file_page"]}}
        if r["model"]:
            m["models"].append({**it, "model": r["model"], "matthew": c["Matthew has it"] in ("yes", "probably")})
        else:
            m["emblem"] = it
            m["matthew"] = c["Matthew has it"] == "yes"
            m["years"] = c["Years"]
    for d in ("img", "thumb"):
        for f in os.listdir(os.path.join(OUT, d)):
            if f.endswith(".jpg") and f[:-4] not in keep:
                os.remove(os.path.join(OUT, d, f))
    for m in makes.values():
        m["models"].sort(key=lambda x: x["model"].lower())
    out = sorted(makes.values(), key=lambda m: m["make"].lower())
    with open(os.path.join(OUT, "library.json"), "w") as f:
        json.dump({"makes": out, "badges": len(keep)}, f, separators=(",", ":"), ensure_ascii=False)
    print(f"library: {len(keep)} badges, {len(out)} makes")
    if a.push:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import publish
        ok = publish.commit_and_push([OUT], f"Badge library: {len(keep)} badges", print)
        print("pushed" if ok else "push FAILED")
        return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main() or 0)
