import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
  agent TEXT NOT NULL, session_id TEXT NOT NULL,
  project TEXT, cwd TEXT, source TEXT,
  status TEXT NOT NULL DEFAULT 'pending',      -- pending | captured | skipped | error | legacy
  captured_until INTEGER NOT NULL DEFAULT 0,   -- transcript cursor already turned into notes
  parts INTEGER NOT NULL DEFAULT 0,
  end_seen INTEGER NOT NULL DEFAULT 0,
  last_activity REAL, attempts INTEGER NOT NULL DEFAULT 0, next_try REAL DEFAULT 0, last_error TEXT,
  skip_reason TEXT, created REAL, updated REAL,
  PRIMARY KEY (agent, session_id)
);
CREATE TABLE IF NOT EXISTS captures (
  agent TEXT NOT NULL, session_id TEXT NOT NULL, part INTEGER NOT NULL,
  note_path TEXT NOT NULL, project TEXT, title TEXT, date TEXT,
  start_offset INTEGER, end_offset INTEGER, summarizer TEXT,
  consolidated INTEGER NOT NULL DEFAULT 0, cost_usd REAL DEFAULT 0, digest_sha TEXT, captured_at REAL,
  summary_json TEXT, retry_hold TEXT, retry_attempts INTEGER NOT NULL DEFAULT 0,
  retry_next REAL DEFAULT 0, closed_reason TEXT,
  PRIMARY KEY (agent, session_id, part)
);
CREATE INDEX IF NOT EXISTS captures_project ON captures(project, date);
CREATE INDEX IF NOT EXISTS sessions_status ON sessions(status, last_activity);
CREATE TABLE IF NOT EXISTS hook_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  agent TEXT NOT NULL, session_id TEXT NOT NULL, event TEXT NOT NULL, ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS hook_events_session ON hook_events(agent, session_id, id);
CREATE TABLE IF NOT EXISTS metadata (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""


# transcript-missing is ambiguous: late and deleted transcripts raise the same error.
ERROR_CLASSES = (
    ("no transcript", "transcript-missing"),
    ("no such file", "transcript-missing"),
    ("filenotfounderror", "transcript-missing"),
    ("calledprocesserror", "transcript-missing"),
    ("source_change", "source-mutated"),
    ("source truncated", "transcript-compacted"),
    ("unreadable", "transcript-unreadable"),
)
DEFAULT_MAX_ATTEMPTS = 12
REVIEW_HOLD = "needs review"
DEFAULT_MAX_AGE_S = 7 * 86400
DEFAULT_GRACE_S = 48 * 3600


def error_cause(error: str) -> str:
    low = (error or "").lower()
    for needle, cause in ERROR_CLASSES:
        if needle in low:
            return cause
    return "transient"


def _permanent(cause: str, located: "bool | None", age_s: float, grace_s: float) -> bool:
    if cause == "transient":
        return False
    if cause == "transcript-missing":
        return located is False and age_s >= grace_s
    return True



class RetryPolicy(NamedTuple):
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    max_age_s: float = DEFAULT_MAX_AGE_S
    grace_s: float = DEFAULT_GRACE_S
    locate: object = None


class Manifest:
    def __init__(self, path: Path, *, migrate: "RetryPolicy | None" = None):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=30000")
        self.db.executescript(SCHEMA)
        capture_columns = {row["name"] for row in self.db.execute("PRAGMA table_info(captures)")}
        for column, declaration in (("retry_hold", "TEXT"), ("retry_attempts", "INTEGER NOT NULL DEFAULT 0"),
                                    ("retry_next", "REAL DEFAULT 0"), ("closed_reason", "TEXT")):
            if column not in capture_columns:
                self.db.execute(f"ALTER TABLE captures ADD COLUMN {column} {declaration}")
        if "deferred_start" not in {row["name"] for row in self.db.execute("PRAGMA table_info(sessions)")}:
            self.db.execute("ALTER TABLE sessions ADD COLUMN deferred_start INTEGER")
        if migrate is not None and self.db.execute(
                "SELECT value FROM metadata WHERE key='error_bounds_migrated'").fetchone() is None:
            self.reclassify_errors(max_attempts=migrate.max_attempts, max_age_s=migrate.max_age_s,
                                   grace_s=migrate.grace_s, locate=migrate.locate)
            self.db.execute("INSERT INTO metadata(key, value) VALUES('error_bounds_migrated', '1')")

    def close(self):
        self.db.close()

    def discovery_since(self, now=None):
        now = time.time() if now is None else float(now)
        with self.tx() as db:
            db.execute("INSERT OR IGNORE INTO metadata(key, value) VALUES ('discovery_since', ?)", (str(now),))
            row = db.execute("SELECT value FROM metadata WHERE key='discovery_since'").fetchone()
        return float(row["value"])

    @contextmanager
    def tx(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def touch(self, agent, session_id, *, cwd=None, source=None, end=False, now=None):
        now = now or time.time()
        with self.tx() as db:
            row = db.execute("SELECT status FROM sessions WHERE agent=? AND session_id=?", (agent, session_id)).fetchone()
            if row is None:
                db.execute("INSERT INTO sessions(agent, session_id, cwd, source, end_seen, last_activity, created, updated)"
                           " VALUES (?,?,?,?,?,?,?,?)", (agent, session_id, cwd, source, int(end), now, now, now))
                return
            status = "pending" if row["status"] in ("captured", "skipped") else row["status"]
            db.execute("UPDATE sessions SET cwd=COALESCE(?, cwd), source=COALESCE(?, source), last_activity=?,"
                       " end_seen=CASE WHEN ? THEN 1 ELSE end_seen END, status=?, updated=? WHERE agent=? AND session_id=?",
                       (cwd, source, now, int(end), status, now, agent, session_id))

    def record_event(self, agent, session_id, event, ts=None):
        with self.tx() as db:
            db.execute("INSERT INTO hook_events(agent, session_id, event, ts) VALUES (?,?,?,?)",
                       (agent, session_id, event, ts or time.time()))

    def events(self, agent, session_id):
        return self.db.execute("SELECT agent, session_id, event, ts FROM hook_events WHERE agent=? AND session_id=?"
                               " ORDER BY id", (agent, session_id)).fetchall()

    def last_event_ts(self, agent, session_id, event):
        row = self.db.execute("SELECT max(ts) FROM hook_events WHERE agent=? AND session_id=? AND event=?",
                              (agent, session_id, event)).fetchone()
        return row[0] or 0

    def unended(self):
        return self.db.execute(
            "SELECT e.agent, e.session_id, e.event AS last_event, e.ts AS last_ts FROM hook_events e"
            " JOIN (SELECT agent, session_id, max(id) AS last_id FROM hook_events GROUP BY agent, session_id) m"
            " ON e.id = m.last_id WHERE e.event != 'end' ORDER BY e.ts").fetchall()

    def get(self, agent, session_id):
        return self.db.execute("SELECT * FROM sessions WHERE agent=? AND session_id=?", (agent, session_id)).fetchone()

    def ready(self, settle_s: float, _max_attempts=None, now=None):
        now = now or time.time()
        return self.db.execute(
            "SELECT * FROM sessions WHERE status IN ('pending','error') AND COALESCE(next_try,0) <= ?"
            " AND (end_seen = 1 OR last_activity <= ?) ORDER BY last_activity", (now, now - settle_s)).fetchall()

    def failed(self, max_attempts: int):
        return self.db.execute(
            "SELECT agent, session_id, attempts, last_error, next_try, updated FROM sessions"
            " WHERE status='error' AND attempts >= ? ORDER BY updated DESC", (max_attempts,)).fetchall()

    def mark(self, agent, session_id, **fields):
        fields["updated"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.tx() as db:
            db.execute(f"UPDATE sessions SET {cols} WHERE agent=? AND session_id=?", (*fields.values(), agent, session_id))

    def reopen_for_growth(self, agent, session_id, *, end, source, cwd, modified):
        with self.tx() as db:
            changed = db.execute(
                "UPDATE sessions SET status='pending', source=COALESCE(?, source), cwd=COALESCE(?, cwd), "
                "last_activity=?, end_seen=0, updated=? WHERE agent=? AND session_id=? "
                "AND status IN ('captured','skipped') AND captured_until < ?",
                (source, cwd, modified, time.time(), agent, session_id, end)).rowcount
            return changed == 1

    def fail(self, agent, session_id, error: str, now=None, *,
             max_attempts: int = DEFAULT_MAX_ATTEMPTS, max_age_s: float = DEFAULT_MAX_AGE_S,
             grace_s: float = DEFAULT_GRACE_S, exists=None):
        now = now or time.time()
        with self.tx() as db:
            row = db.execute("SELECT * FROM sessions WHERE agent=? AND session_id=?",
                             (agent, session_id)).fetchone()
            attempts = (row["attempts"] if row else 0) + 1
            created = row["created"] if row and row["created"] else now
            last_activity = row["last_activity"] if row and row["last_activity"] else created
            located = None
            if exists is not None and row is not None:
                try:
                    located = exists(row)
                except Exception:
                    located = None
            permanent = _permanent(error_cause(error), located, now - last_activity, grace_s)
            terminal = ((permanent and attempts >= 2)
                        or attempts >= max_attempts
                        or now - created >= max_age_s)
            if terminal:
                db.execute("UPDATE sessions SET status='lost', attempts=?, next_try=0, last_error=?, updated=?"
                           " WHERE agent=? AND session_id=?",
                           (attempts, error[:500], now, agent, session_id))
            else:
                backoff = min(3600, 60 * 2 ** (attempts - 1))
                db.execute("UPDATE sessions SET status='error', attempts=?, next_try=?, last_error=?, updated=?"
                           " WHERE agent=? AND session_id=?",
                           (attempts, now + backoff, error[:500], now, agent, session_id))

    def reclassify_errors(self, *, max_attempts: int = DEFAULT_MAX_ATTEMPTS,
                          max_age_s: float = DEFAULT_MAX_AGE_S, grace_s: float = DEFAULT_GRACE_S,
                          locate=None, now=None) -> int:
        now = now or time.time()
        rows = self.db.execute(
            "SELECT agent, session_id, attempts, created, last_activity, last_error, source"
            " FROM sessions WHERE status='error'").fetchall()
        n = 0
        with self.tx() as db:
            for r in rows:
                created = r["created"] or now
                last_activity = r["last_activity"] or created
                located = None
                if locate is not None:
                    try:
                        located = locate(r)
                    except Exception:
                        located = None
                permanent = _permanent(error_cause(r["last_error"] or ""), located,
                                       now - last_activity, grace_s)
                if ((permanent and r["attempts"] >= 2)
                        or r["attempts"] >= max_attempts
                        or now - created >= max_age_s):
                    db.execute("UPDATE sessions SET status='lost', next_try=0, updated=?"
                               " WHERE agent=? AND session_id=?", (now, r["agent"], r["session_id"]))
                    n += 1
        return n

    def revive(self, session_id=None, include_lost=False) -> int:
        statuses = "('error','lost')" if (session_id or include_lost) else "('error')"
        with self.tx() as db:
            sql = ("UPDATE sessions SET status='pending', attempts=0, next_try=0, end_seen=1,"
                   " captured_until=0, deferred_start=NULL WHERE status IN " + statuses)
            params = ()
            if session_id:
                sql += " AND session_id=?"
                params = (session_id,)
            return db.execute(sql, params).rowcount

    def health(self, max_attempts: int):
        rows = self.db.execute(
            "SELECT"
            " sum(status='pending') AS pending,"
            " sum(status='error' AND attempts < ?) AS retrying,"
            " sum(status='error' AND attempts >= ?) AS failed,"
            " sum(status='lost') AS terminal"
            " FROM sessions", (max_attempts, max_attempts)).fetchone()
        return {"pending": rows["pending"] or 0, "retrying": rows["retrying"] or 0, "failed": rows["failed"] or 0,
                "terminal": rows["terminal"] or 0, "unended": len(self.unended())}

    def capture(self, agent, session_id, part):
        return self.db.execute("SELECT * FROM captures WHERE agent=? AND session_id=? AND part=?",
                               (agent, session_id, part)).fetchone()

    def record_capture(self, *, agent, session_id, part, note_path, project, title, date, start, end, summarizer,
                       cost, sha, consolidated, summary_json, error=None):
        now = time.time()
        with self.tx() as db:
            existing = db.execute("SELECT * FROM captures WHERE agent=? AND session_id=? AND part=?",
                                  (agent, session_id, part)).fetchone()
            if existing:
                evidence = ("note_path", "project", "title", "date", "start_offset", "end_offset", "summarizer", "digest_sha", "summary_json")
                expected = (note_path, project, title, date, start, end, summarizer, sha, summary_json)
                if tuple(existing[k] for k in evidence) != expected:
                    raise ValueError("capture_identity_conflict: manifest evidence differs")
                return
            db.execute("INSERT INTO captures(agent, session_id, part, note_path, project, title, date, start_offset,"
                       " end_offset, summarizer, consolidated, cost_usd, digest_sha, captured_at, summary_json)"
                       " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (agent, session_id, part, note_path, project, title, date, start, end, summarizer,
                        int(consolidated), cost, sha, now, summary_json))
            db.execute("UPDATE sessions SET status='captured', captured_until=?, parts=?, project=?, attempts=0, skip_reason=NULL,"
                       " deferred_start=NULL,"
                       " next_try=0, last_error=?, end_seen=0, updated=? WHERE agent=? AND session_id=?",
                       (end, part, project, error, now, agent, session_id))

    def set_consolidated(self, agent, session_id, part, value=1, cost=0.0):
        with self.tx() as db:
            db.execute("UPDATE captures SET consolidated=?, cost_usd=cost_usd+? WHERE agent=? AND session_id=? AND part=?",
                       (value, cost, agent, session_id, part))

    def unconsolidated(self):
        return self.db.execute("SELECT * FROM captures WHERE consolidated=0 AND project IS NOT NULL"
                               " AND project != '' ORDER BY captured_at").fetchall()

    def retryable(self):
        return self.db.execute("SELECT * FROM captures WHERE consolidated=0 AND retry_hold IS NULL"
                               " AND closed_reason IS NULL AND project IS NOT NULL AND project != ''"
                               " ORDER BY captured_at").fetchall()

    def held(self, now=None):
        now = time.time() if now is None else float(now)
        return self.db.execute("SELECT * FROM captures WHERE consolidated=0 AND retry_hold IS NOT NULL"
                               " AND retry_hold != ? AND COALESCE(retry_next,0) <= ?"
                               " AND project IS NOT NULL AND project != '' ORDER BY captured_at",
                               (REVIEW_HOLD, now)).fetchall()

    def hold_for_review(self, agent, session_id, part, reason=REVIEW_HOLD, attempts=None):
        with self.tx() as db:
            db.execute("UPDATE captures SET retry_hold=?, retry_attempts=COALESCE(?, retry_attempts),"
                       " retry_next=0, closed_reason=NULL WHERE agent=? AND session_id=? AND part=?",
                       ((reason or REVIEW_HOLD)[:200], attempts, agent, session_id, part))

    def hold_retry(self, agent, session_id, part, reason, *, attempts=None, next_try=None):
        with self.tx() as db:
            db.execute("UPDATE captures SET retry_hold=?, retry_attempts=COALESCE(?, retry_attempts),"
                       " retry_next=COALESCE(?, retry_next) WHERE agent=? AND session_id=? AND part=?",
                       (reason[:200], attempts, next_try, agent, session_id, part))

    def close_capture(self, agent, session_id, part, reason):
        with self.tx() as db:
            db.execute("UPDATE captures SET consolidated=1, retry_hold=NULL, closed_reason=?,"
                       " retry_attempts=0, retry_next=0 WHERE agent=? AND session_id=? AND part=?",
                       (reason[:200], agent, session_id, part))

    def promote_capture(self, agent, session_id, part, cost=0.0):
        with self.tx() as db:
            db.execute("UPDATE captures SET consolidated=1, retry_hold=NULL, closed_reason=NULL,"
                       " retry_attempts=0, retry_next=0, cost_usd=COALESCE(cost_usd,0)+?"
                       " WHERE agent=? AND session_id=? AND part=?",
                       (cost or 0.0, agent, session_id, part))

    def query_captures(self, project=None, agent=None, since=None, until=None, limit=50):
        sql, args = "SELECT * FROM captures WHERE 1=1", []
        for col, op, val in (("project", "=", project), ("agent", "=", agent), ("date", ">=", since), ("date", "<=", until)):
            if val:
                sql += f" AND {col} {op} ?" if col != "project" else " AND lower(project) = lower(?)"
                args.append(val)
        sql += " ORDER BY date DESC, captured_at DESC LIMIT ?"
        args.append(limit)
        return self.db.execute(sql, args).fetchall()

    def stats(self):
        s = {r[0]: r[1] for r in self.db.execute("SELECT status, count(*) FROM sessions GROUP BY status")}
        c = self.db.execute("SELECT count(*), coalesce(sum(cost_usd),0), max(captured_at), sum(consolidated=0) FROM captures").fetchone()
        errors = self.db.execute("SELECT agent, session_id, attempts, last_error FROM sessions WHERE status='error'"
                                 " ORDER BY updated DESC LIMIT 5").fetchall()
        by_cause = {}
        for r in self.db.execute("SELECT last_error, count(*) AS c FROM sessions WHERE status='lost' GROUP BY last_error"):
            cause = error_cause(r["last_error"])
            by_cause[cause] = by_cause.get(cause, 0) + r["c"]
        held = {r[0]: r[1] for r in self.db.execute(
            "SELECT retry_hold, count(*) FROM captures WHERE consolidated=0 AND retry_hold IS NOT NULL"
            " GROUP BY retry_hold")}
        closed = {r[0]: r[1] for r in self.db.execute(
            "SELECT closed_reason, count(*) FROM captures WHERE consolidated=1 AND closed_reason IS NOT NULL"
            " GROUP BY closed_reason")}
        return {"sessions": s, "notes": c[0], "cost_usd": round(c[1], 4), "last_capture": c[2],
                "unconsolidated": c[3] or 0, "errors": [dict(e) for e in errors],
                "held": held, "closed": closed,
                "terminal": {"total": sum(by_cause.values()), "by_cause": by_cause}}
