"""watcher.py - read-only catch-up watcher for google/adk-python."""
import json, os, sqlite3, sys, urllib.request, urllib.error, urllib.parse
from datetime import datetime, timedelta, timezone

REPO = "google/adk-python"
ME = "RickyBevan"
DB = "watcher.db"
API = "https://api.github.com"
FIRST_RUN_DAYS = 7
MAX_PAGES = 10


def load_env(path=".env"):
    if os.path.exists(path):
        for line in open(path):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def request(url):
    headers = {"Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28",
               "User-Agent": "adk-oncall-watcher"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r), dict(r.headers)
    except urllib.error.HTTPError as e:
        sys.exit(f"GitHub error {e.code} for {url}: {e.read().decode()[:200]}")


def next_link(headers):
    link = headers.get("Link") or headers.get("link") or ""
    for part in link.split(","):
        if 'rel="next"' in part:
            return part[part.find("<") + 1:part.find(">")]
    return None


def paged(url, list_key=None):
    pages = 0
    while url and pages < MAX_PAGES:
        data, headers = request(url)
        items = data[list_key] if list_key else data
        for item in items:
            yield item
        url = next_link(headers)
        pages += 1


def init_db():
    db = sqlite3.connect(DB)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS items (
        kind TEXT, number INTEGER, title TEXT, author TEXT, state TEXT,
        labels TEXT, comments INTEGER, url TEXT, created_at TEXT,
        updated_at TEXT, extra TEXT, PRIMARY KEY (kind, number));
    CREATE TABLE IF NOT EXISTS ci_runs (
        id INTEGER PRIMARY KEY, name TEXT, branch TEXT, conclusion TEXT,
        url TEXT, created_at TEXT);
    """)
    return db


def get_state(db, key):
    row = db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def set_state(db, key, value):
    db.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (key, value))


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def upsert(db, kind, it, extra=None):
    old = db.execute("SELECT updated_at, comments, state FROM items WHERE kind=? AND number=?",
                     (kind, it["number"])).fetchone()
    labels = ",".join(l["name"] for l in it.get("labels", []))
    state = "merged" if it.get("merged_at") else it["state"]
    db.execute("INSERT OR REPLACE INTO items VALUES (?,?,?,?,?,?,?,?,?,?,?)",
               (kind, it["number"], it["title"], it["user"]["login"], state, labels,
                it.get("comments", 0), it["html_url"], it["created_at"],
                it["updated_at"], json.dumps(extra or {})))
    if old is None:
        return "new", None
    changes = []
    if old[2] != state:
        changes.append(f"state {old[2]} -> {state}")
    if (it.get("comments", 0) or 0) > (old[1] or 0):
        changes.append(f"{it['comments'] - old[1]} new comment(s)")
    return "updated", ", ".join(changes) or "edited"


def main():
    load_env()
    db = init_db()
    now = datetime.now(timezone.utc)
    since = get_state(db, "last_checked") or iso(now - timedelta(days=FIRST_RUN_DAYS))
    print(f"Checking {REPO} for activity since {since}\n")

    new_issues, upd_issues, prs, mine = [], [], [], []

    url = f"{API}/repos/{REPO}/issues?state=all&sort=updated&direction=desc&per_page=50&since={since}"
    for it in paged(url):
        if "pull_request" in it:
            continue
        status, note = upsert(db, "issue", it)
        (new_issues if status == "new" else upd_issues).append((it, note))

    url = f"{API}/repos/{REPO}/pulls?state=all&sort=updated&direction=desc&per_page=50"
    for pr in paged(url):
        if pr["updated_at"] < since:
            break
        detail, _ = request(pr["url"])
        status, note = upsert(db, "pr", detail, {"head": pr["head"]["ref"], "draft": pr.get("draft")})
        prs.append((detail, status, note))
        if pr["user"]["login"] == ME:
            mine.append((detail, status, note))

    fails = []
    url = f"{API}/repos/{REPO}/actions/runs?branch=main&status=failure&per_page=30"
    for run in paged(url, "workflow_runs"):
        if run["created_at"] < since:
            break
        seen = db.execute("SELECT 1 FROM ci_runs WHERE id=?", (run["id"],)).fetchone()
        db.execute("INSERT OR REPLACE INTO ci_runs VALUES (?,?,?,?,?,?)",
                   (run["id"], run["name"], run["head_branch"], run["conclusion"],
                    run["html_url"], run["created_at"]))
        if not seen:
            fails.append(run)

    set_state(db, "last_checked", iso(now))
    db.commit()

    print(f"== YOUR PRs ({len(mine)}) ==")
    for pr, status, note in mine:
        print(f"  #{pr['number']} [{status.upper()}] {pr['title']} ({pr['state']}"
              f"{', merged' if pr.get('merged_at') else ''}) {note or ''}")
    print(f"\n== NEW ISSUES ({len(new_issues)}) ==")
    for it, _ in new_issues:
        labels = f" [{', '.join(l['name'] for l in it['labels'])}]" if it["labels"] else ""
        print(f"  #{it['number']} {it['title']}{labels}\n      {it['html_url']}")
    print(f"\n== UPDATED ISSUES ({len(upd_issues)}) ==")
    for it, note in upd_issues:
        print(f"  #{it['number']} {it['title']} - {note}")
    print(f"\n== PULL REQUEST ACTIVITY ({len(prs)}) ==")
    for pr, status, note in prs:
        print(f"  #{pr['number']} [{status}] {pr['title']} by {pr['user']['login']} - {note or ''}")
    print(f"\n== NEW CI FAILURES ON main ({len(fails)}) ==")
    for run in fails:
        print(f"  {run['name']} ({run['created_at']}) {run['html_url']}")
    print("\nDone. Next run will start from", iso(now))


if __name__ == "__main__":
    main()
