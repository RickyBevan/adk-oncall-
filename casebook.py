"""casebook.py - records every issue we work on: problem, root cause, files, tests, PR outcome."""
import json, sqlite3, pathlib
from datetime import datetime, timezone

STATUSES = ("investigating", "fix_drafted", "pr_open", "merged", "rejected", "closed_no_pr")

SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  repo TEXT NOT NULL DEFAULT 'google/adk-python',
  issue_number INTEGER NOT NULL,
  issue_url TEXT,
  title TEXT NOT NULL,
  problem_description TEXT,
  root_cause TEXT,
  resolution_summary TEXT,
  how_it_worked TEXT,
  pr_number INTEGER,
  pr_url TEXT,
  pr_branch TEXT,
  status TEXT NOT NULL DEFAULT 'investigating',
  reviewer_feedback TEXT,
  lessons_learned TEXT,
  runbook_used TEXT,
  ai_assisted INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(repo, issue_number)
);
CREATE TABLE IF NOT EXISTS case_files (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  case_id INTEGER NOT NULL REFERENCES cases(id),
  path TEXT NOT NULL,
  change_note TEXT
);
CREATE TABLE IF NOT EXISTS case_tests (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  case_id INTEGER NOT NULL REFERENCES cases(id),
  command TEXT NOT NULL,
  result TEXT,
  note TEXT
);
CREATE TABLE IF NOT EXISTS case_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  case_id INTEGER NOT NULL REFERENCES cases(id),
  at TEXT NOT NULL,
  event TEXT NOT NULL
);
"""

def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

class Casebook:
    def __init__(self, db_path="casebook.db", export_dir="cases"):
        self.db = sqlite3.connect(db_path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.export_dir = pathlib.Path(export_dir)

    def open_case(self, issue_number, title, repo="google/adk-python", **fields):
        now = _now()
        url = fields.pop("issue_url", f"https://github.com/{repo}/issues/{issue_number}")
        cols = ["repo", "issue_number", "issue_url", "title", "created_at", "updated_at"]
        vals = [repo, issue_number, url, title, now, now]
        for k, v in fields.items():
            cols.append(k); vals.append(v)
        q = f"INSERT INTO cases ({','.join(cols)}) VALUES ({','.join('?'*len(cols))})"
        cur = self.db.execute(q, vals)
        self._log(cur.lastrowid, "case opened")
        self.db.commit()
        return cur.lastrowid

    def update(self, case_id, **fields):
        if "status" in fields and fields["status"] not in STATUSES:
            raise ValueError(f"status must be one of {STATUSES}")
        fields["updated_at"] = _now()
        sets = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE cases SET {sets} WHERE id=?", [*fields.values(), case_id])
        if "status" in fields:
            self._log(case_id, f"status -> {fields['status']}")
        self.db.commit()

    def add_file(self, case_id, path, change_note=""):
        self.db.execute("INSERT INTO case_files (case_id, path, change_note) VALUES (?,?,?)", (case_id, path, change_note))
        self.db.commit()

    def add_test(self, case_id, command, result="", note=""):
        self.db.execute("INSERT INTO case_tests (case_id, command, result, note) VALUES (?,?,?,?)", (case_id, command, result, note))
        self.db.commit()

    def _log(self, case_id, event):
        self.db.execute("INSERT INTO case_events (case_id, at, event) VALUES (?,?,?)", (case_id, _now(), event))

    def get(self, case_id):
        c = dict(self.db.execute("SELECT * FROM cases WHERE id=?", (case_id,)).fetchone())
        c["files"] = [dict(r) for r in self.db.execute("SELECT path, change_note FROM case_files WHERE case_id=?", (case_id,))]
        c["tests"] = [dict(r) for r in self.db.execute("SELECT command, result, note FROM case_tests WHERE case_id=?", (case_id,))]
        c["events"] = [dict(r) for r in self.db.execute("SELECT at, event FROM case_events WHERE case_id=? ORDER BY id", (case_id,))]
        return c

    def search(self, text):
        like = f"%{text}%"
        rows = self.db.execute(
            "SELECT id, issue_number, title, status FROM cases WHERE title LIKE ? OR problem_description LIKE ? OR root_cause LIKE ? OR lessons_learned LIKE ?",
            (like, like, like, like))
        return [dict(r) for r in rows]

    def export_markdown(self, case_id):
        c = self.get(case_id)
        self.export_dir.mkdir(parents=True, exist_ok=True)
        def sec(t, body): return f"## {t}\n\n{body or '_not recorded yet_'}\n\n"
        pr = f"[#{c['pr_number']}]({c['pr_url']})" if c["pr_number"] else "none yet"
        md = f"# Issue #{c['issue_number']}: {c['title']}\n\n"
        md += f"- Repo: {c['repo']}\n- Issue: {c['issue_url']}\n- PR: {pr}\n- Branch: {c['pr_branch'] or 'n/a'}\n"
        md += f"- Status: **{c['status']}**\n- AI assisted: {'yes' if c['ai_assisted'] else 'no'}\n- Runbook used: {c['runbook_used'] or 'n/a'}\n\n"
        md += sec("Problem description", c["problem_description"])
        md += sec("Root cause", c["root_cause"])
        md += sec("Resolution", c["resolution_summary"])
        md += sec("Files changed", "\n".join(f"- `{f['path']}`: {f['change_note']}" for f in c["files"]))
        md += sec("How we tested", "\n".join(f"- `{t['command']}` -> {t['result']} {t['note']}" for t in c["tests"]))
        md += sec("How it worked", c["how_it_worked"])
        md += sec("Reviewer feedback and outcome", c["reviewer_feedback"])
        md += sec("Lessons learned", c["lessons_learned"])
        md += sec("Timeline", "\n".join(f"- {e['at']}: {e['event']}" for e in c["events"]))
        p = self.export_dir / f"issue-{c['issue_number']}.md"
        p.write_text(md)
        return p
