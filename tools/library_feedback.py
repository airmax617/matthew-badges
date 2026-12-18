"""Pick up visitor feedback from the badge library (matthewspivak.com/library and :8282/tv) and act on it.

Feedback sits in the Cloudflare Worker badge-feedback (feedback-worker/); ~/.config/badge-hunter/feedback.json holds its
URL and read token. Every run (launchd every 15 min):
  - "wrong" / "unclear": the badge goes into the re-find queue like Wrong on the review page (the shown Commons
    picture is rejected, the visitor's note becomes the hint), and catalog_images.py --review-queue is started.
    The badge leaves the site at the next export and comes back once a new picture is found.
  - "other": logged only (Max / a Claude session reads it).
Everything is kept in state/library-feedback.jsonl (gitignored) and summed up on Telegram. At most 20 badges re-queued per run.
"""
import hashlib, json, os, sqlite3, subprocess, sys, time, urllib.parse, urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CAT = os.path.join(ROOT, "catalog")
LOG = os.path.join(ROOT, "state", "library-feedback.jsonl")
CFG = os.path.expanduser("~/.config/badge-hunter/feedback.json")
MAX_REQUEUE = 20
LABEL = {"wrong": "wrong badge", "unclear": "picture unclear", "other": "other"}


def call(cfg, path, body=None):
    req = urllib.request.Request(cfg["url"] + path, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": "Bearer " + cfg["token"], "Content-Type": "application/json",
                                          "User-Agent": "badge-feedback-reader"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def requeue(db, folder, note):
    r = db.execute("SELECT file_page, rejected, review FROM badges WHERE folder = ?", (folder,)).fetchone()
    if not r or r["review"] in ("retry", "gave_up"):
        return False
    rejected = json.loads(r["rejected"] or "[]")
    if r["file_page"] and "/wiki/" in r["file_page"]:
        title = urllib.parse.unquote(r["file_page"].split("/wiki/", 1)[1]).replace("_", " ")
        if title not in rejected:
            rejected.append(title)
    db.execute("UPDATE badges SET review = 'retry', review_note = ?, reviewed_at = ?, rejected = ? WHERE folder = ?",
               (note, time.strftime("%Y-%m-%dT%H:%M:%S"), json.dumps(rejected), folder))
    db.commit()
    return True


def main():
    quiet = "--no-telegram" in sys.argv
    cfg = json.load(open(CFG))
    items = call(cfg, "/feedback")["items"]
    if not items:
        return
    db = sqlite3.connect(os.path.join(CAT, "images.db"))
    db.row_factory = sqlite3.Row
    by_id = {hashlib.sha1(f.encode()).hexdigest()[:12]: f for (f,) in db.execute("SELECT folder FROM badges")}
    lines, requeued = [], 0
    with open(LOG, "a") as out:
        for it in sorted(items, key=lambda x: x["key"]):
            folder = by_id.get(it["id"])
            action = "logged"
            if not folder:
                action = "unknown badge"
            elif it["kind"] in ("wrong", "unclear") and requeued < MAX_REQUEUE:
                hint = f"Visitor said: {LABEL[it['kind']]}." + (f" {it['note']}" if it.get("note") else "")
                if requeue(db, folder, hint):
                    requeued += 1
                    action = "re-finding"
                else:
                    action = "already queued"
            rec = {k: it.get(k) for k in ("at", "id", "kind", "note", "make", "model", "page")}
            out.write(json.dumps({**rec, "folder": folder, "action": action}) + "\n")
            name = f"{it.get('make', '')} {it.get('model', '')}".strip() or it["id"]
            lines.append(f"• {name}: {LABEL.get(it['kind'], it['kind'])}" + (f" ({it['note'][:120]})" if it.get("note") else "") + f" → {action}")
    call(cfg, "/ack", {"keys": [it["key"] for it in items]})
    if requeued:
        running = subprocess.run(["pgrep", "-f", "catalog_images.py --review-queue"], capture_output=True).returncode == 0
        if not running:
            log = open(os.path.join(ROOT, "logs", "catalog-images.log"), "a")
            subprocess.Popen(["/usr/bin/python3", os.path.join(ROOT, "tools", "catalog_images.py"), "--review-queue"],
                             cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from image_agent import telegram
    try:
        quiet or telegram(f"Badge library feedback ({len(items)}):\n" + "\n".join(lines[:25]))
    except Exception as e:
        print(f"telegram failed: {e}")
    print(time.strftime("%Y-%m-%d %H:%M"), f"{len(items)} feedback, {requeued} re-queued")


if __name__ == "__main__":
    main()
