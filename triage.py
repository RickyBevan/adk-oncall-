"""triage.py - read-only issue triage for google/adk-python using Gemini.

Usage:
    python triage.py            # triage up to 15 untriaged open issues
    python triage.py --limit 5  # smaller batch
    python triage.py --show     # just show the saved ranking
"""
import argparse, json, os, sqlite3, sys, time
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


def linked_prs(number):
    data, _ = request(f"{API}/repos/{REPO}/issues/{number}/timeline?per_page=100")
    refs = []
    for ev in data:
        if ev.get("event") == "cross-referenced":
            src = (ev.get("source") or {}).get("issue") or {}
            if "pull_request" in src and src.get("state") == "open":
                refs.append(f"#{src['number']}")
    return refs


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
    rows = db.execute("""SELECT t.number, t.score, t.clarity, t.difficulty, t.needs_decision,
        t.area, t.summary, t.first_step, t.has_pr, t.pr_refs, i.url, i.title
        FROM triage t LEFT JOIN items i ON i.kind='issue' AND i.number=t.number
        WHERE t.has_pr=0 AND i.state='open'
        ORDER BY t.score DESC, t.difficulty ASC LIMIT ?""", (top,)).fetchall()
    print(f"\n== TOP CANDIDATES (no open PR yet) ==")
    for n, score, cl, df, nd, area, summ, step, has_pr, refs, url, title in rows:
        flag = "  (needs maintainer decision)" if nd else ""
        print(f"\n#{n} score {score}/10 | clarity {cl}/5 | difficulty {df}/5 | {area}{flag}")
        print(f"  {title}\n  {summ}\n  Start: {step}\n  {url}")
    skipped = db.execute("SELECT COUNT(*) FROM triage WHERE has_pr=1").fetchone()[0]
    print(f"\n{skipped} triaged issue(s) already have an open PR and are hidden.")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=15)
    ap.add_argument("--show", action="store_true")
    args = ap.parse_args()

    load_env()
    db = init_db()
    init_triage(db)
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
            refs = linked_prs(n)
            if refs:
                db.execute("INSERT OR REPLACE INTO triage VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                           (n, 0, 0, 0, 0, "", "has open PR", "", 1, ",".join(refs),
                            datetime.now(timezone.utc).isoformat()))
                db.commit()
                print(f"  [{i}/{len(todo)}] #{n} skipped - open PR {', '.join(refs)}")
                continue
            r = ask_gemini(client, issue, detail.get("body") or "")
            db.execute("INSERT OR REPLACE INTO triage VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       (n, int(r["score"]), int(r["clarity"]), int(r["difficulty"]),
                        int(bool(r["needs_maintainer_decision"])), str(r["area"]),
                        str(r["summary"]), str(r["first_step"]), 0, "",
                        datetime.now(timezone.utc).isoformat()))
            db.commit()
            print(f"  [{i}/{len(todo)}] #{n} score {r['score']}/10")
        except Exception as e:
            print(f"  [{i}/{len(todo)}] #{n} failed: {str(e)[:150]}")
        time.sleep(PAUSE_SECONDS)

    show(db)


if __name__ == "__main__":
    main()
