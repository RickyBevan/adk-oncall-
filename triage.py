"""triage.py - read-only issue triage for google/adk-python using Gemini.

Usage:
    python triage.py            # triage up to 15 untriaged open issues
    python triage.py --limit 5  # smaller batch
    python triage.py --show     # just show the saved ranking
    python triage.py --recheck  # refresh PR status of triaged issues (no Gemini)
"""
import argparse, json, os, re, sqlite3, sys, time, urllib.parse
from datetime import datetime, timezone

from watcher import API, DB, ME, REPO, init_db, load_env, request

MODEL = "gemini-4-hydrogen"
PAUSE_SECONDS = 7
BODY_LIMIT = 4000

PROMPT = """You help a first-time open-source contributor pick GitHub issues for the
Python repo google/adk-python (Agent Development Kit). Judge the issue below.

Return ONLY JSON with these keys:
  clarity: integer 1-5 (5 = precise description, repro steps or clear expected behavior)
  difficulty: integer 1-5 (1 = tiny, localized fix; 5 = large design change)
  needs_maintainer_decision: boolean (true if it is a feature/design question to settle first)
  area: short string, e.g. "tools", "eval", "skills", "artifacts"
  summary: one plain sentence describing the problem
  first_step: one sentence on what to look at first in the code
  score: integer 1-10 for how good this is as a contribution target (clear + small + safe = high)

Issue #{number}: {title}
Labels: {labels}

{body}
"""


def init_triage(db):
    db.execute("""CREATE TABLE IF NOT EXISTS triage (
        number INTEGER PRIMARY KEY, score INTEGER, clarity INTEGER, difficulty INTEGER,
        needs_decision INTEGER, area TEXT, summary TEXT, first_step TEXT,
        has_pr INTEGER, pr_refs TEXT, triaged_at TEXT)""")


def find_prs(number):
    """Return PRs that reference this issue: list of (pr_number, 'open'|'merged'|'closed')."""
    found = {}
    pat = re.compile(rf"(?<![\w/]){'#'}{number}\b|issues/{number}\b")
    q = urllib.parse.quote(f"repo:{REPO} is:pr {number}")
    data, _ = request(f"{API}/search/issues?q={q}&per_page=30")
    for pr in data.get("items", []):
        text = f"{pr.get('title','')}\n{pr.get('body') or ''}"
        if pat.search(text):
            if pr["state"] == "open":
                st = "open"
            else:
                st = "merged" if (pr.get("pull_request") or {}).get("merged_at") else "closed"
            found[pr["number"]] = st
    tl, _ = request(f"{API}/repos/{REPO}/issues/{number}/timeline?per_page=100")
    for ev in tl:
        if ev.get("event") == "cross-referenced":
            src = (ev.get("source") or {}).get("issue") or {}
            if "pull_request" in src and src["number"] not in found:
                st = "open" if src.get("state") == "open" else (
                    "merged" if (src.get("pull_request") or {}).get("merged_at") else "closed")
                found[src["number"]] = st
    return sorted(found.items())


def pr_text(refs):
    return ", ".join(f"#{n} {st}" for n, st in refs)


def ask_gemini(client, issue, body):
    from google.genai import types
    prompt = PROMPT.format(number=issue["number"], title=issue["title"],
                           labels=issue["labels"] or "none", body=body[:BODY_LIMIT] or "(no description)")
    resp = client.models.generate_content(
        model=MODEL, contents=prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.2))
    data = json.loads(resp.text)
    if isinstance(data, list):
        data = data[0]
    return data


def show(db, top=15):
    base = """SELECT t.number, t.score, t.clarity, t.difficulty, t.area, t.summary,
        t.first_step, t.pr_refs, i.url, i.title
        FROM triage t JOIN items i ON i.kind='issue' AND i.number=t.number
        WHERE i.state='open' AND t.has_pr={} ORDER BY t.score DESC, t.difficulty ASC LIMIT ?"""
    free = db.execute(base.format(0), (top,)).fetchall()
    print("\n== NO OPEN PR - AVAILABLE ==")
    for n, score, cl, df, area, summ, step, refs, url, title in free:
        note = f"  (earlier PR: {refs})" if refs else ""
        print(f"\n#{n} [NO OPEN PR] score {score}/10 | clarity {cl}/5 | difficulty {df}/5 | {area}{note}")
        print(f"  {title}\n  {summ}\n  Start: {step}\n  {url}")
    taken = db.execute(base.format(1), (50,)).fetchall()
    print(f"\n== ALREADY HAS AN OPEN PR ({len(taken)}) ==")
    for n, score, cl, df, area, summ, step, refs, url, title in taken:
        sc = f"score {score}/10" if score else "not scored (skipped, PR already open)"
        print(f"  #{n} [PR OPEN: {refs}] {sc} | difficulty {df}/5\n      {title}\n      {url}")


def recheck(db):
    rows = db.execute("""SELECT t.number FROM triage t JOIN items i
        ON i.kind='issue' AND i.number=t.number WHERE i.state='open'""").fetchall()
    print(f"Rechecking PR status for {len(rows)} issue(s)...")
    for (n,) in rows:
        try:
            refs = find_prs(n)
        except SystemExit as e:
            print(f"  #{n} failed: {e}")
            continue
        has_open = int(any(st == "open" for _, st in refs))
        db.execute("UPDATE triage SET has_pr=?, pr_refs=? WHERE number=?", (has_open, pr_text(refs), n))
        db.commit()
        print(f"  #{n}: {pr_text(refs) or 'no PR found'}")
        time.sleep(2.5)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=15)
    ap.add_argument("--show", action="store_true")
    ap.add_argument("--recheck", action="store_true", help="refresh PR status, no Gemini")
    args = ap.parse_args()

    load_env()
    db = init_db()
    init_triage(db)
    if args.recheck:
        recheck(db)
        show(db)
        return
    if args.show:
        show(db)
        return

    if not (os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY")):
        sys.exit("No GOOGLE_API_KEY found. Add GOOGLE_API_KEY=... to your .env file.")
    from google import genai
    client = genai.Client(api_key=os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY"))

    cur = db.execute("""SELECT number, title, labels FROM items
        WHERE kind='issue' AND state='open' AND author != ?
        AND number NOT IN (SELECT number FROM triage)
        ORDER BY updated_at DESC LIMIT ?""", (ME, args.limit))
    todo = [dict(number=r[0], title=r[1], labels=r[2]) for r in cur.fetchall()]
    print(f"Triaging {len(todo)} issue(s) with {MODEL}...")

    for i, issue in enumerate(todo, 1):
        n = issue["number"]
        try:
            detail, _ = request(f"{API}/repos/{REPO}/issues/{n}")
            refs = find_prs(n)
            if any(st == 'open' for _, st in refs):
                db.execute("INSERT OR REPLACE INTO triage VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                           (n, 0, 0, 0, 0, "", "has open PR", "", 1, pr_text(refs),
                            datetime.now(timezone.utc).isoformat()))
                db.commit()
                print(f"  [{i}/{len(todo)}] #{n} skipped - PR {pr_text(refs)}")
                continue
            r = ask_gemini(client, issue, detail.get("body") or "")
            db.execute("INSERT OR REPLACE INTO triage VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       (n, int(r["score"]), int(r["clarity"]), int(r["difficulty"]),
                        int(bool(r["needs_maintainer_decision"])), str(r["area"]),
                        str(r["summary"]), str(r["first_step"]), 0, pr_text(refs),
                        datetime.now(timezone.utc).isoformat()))
            db.commit()
            print(f"  [{i}/{len(todo)}] #{n} score {r['score']}/10")
        except Exception as e:
            print(f"  [{i}/{len(todo)}] #{n} failed: {str(e)[:150]}")
        time.sleep(PAUSE_SECONDS)

    show(db)


if __name__ == "__main__":
    main()
