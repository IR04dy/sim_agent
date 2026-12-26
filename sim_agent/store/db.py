"""The engine's own store: one SQLite file. Nothing here is Marsad's.

Scenarios, windows, verdicts, stimulus records and audit entries are written once and never changed:
the database itself refuses an UPDATE or DELETE on them. A run row moves through its states.

The audit table is a chain. Each entry carries the hash of the one before, so a removed or edited
entry breaks every hash after it. verify_audit() walks the chain.
"""

import hashlib
import json
import os
import sqlite3
import threading
import time
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS scenarios (
    digest TEXT PRIMARY KEY, canonical TEXT NOT NULL, author_kind TEXT NOT NULL, request_text TEXT, created_at REAL NOT NULL, parent TEXT);
CREATE TABLE IF NOT EXISTS drafts (
    id TEXT PRIMARY KEY, actor TEXT NOT NULL, at REAL NOT NULL, target_id TEXT NOT NULL, target_revision INTEGER NOT NULL, request_text TEXT,
    request_digest TEXT NOT NULL, outcome TEXT NOT NULL, scenario_digest TEXT REFERENCES scenarios(digest), model TEXT, instruction TEXT, attempts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS observations (run_id TEXT NOT NULL REFERENCES runs(id), at INTEGER NOT NULL, service TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS steps (run_id TEXT NOT NULL REFERENCES runs(id), step INTEGER NOT NULL, data TEXT NOT NULL, PRIMARY KEY (run_id, step));
CREATE TABLE IF NOT EXISTS baselines (
    id INTEGER PRIMARY KEY AUTOINCREMENT, scenario_digest TEXT NOT NULL, target_id TEXT NOT NULL, run_id TEXT REFERENCES runs(id), time_percent REAL, rate_points REAL, actor TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS schedules (
    id TEXT PRIMARY KEY, scenario_digest TEXT NOT NULL REFERENCES scenarios(digest), every TEXT NOT NULL, at_time TEXT NOT NULL, weekday INTEGER, window_minutes INTEGER NOT NULL,
    active INTEGER NOT NULL, next_due REAL NOT NULL, actor TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS pending (
    id TEXT PRIMARY KEY, schedule_id TEXT NOT NULL REFERENCES schedules(id), due_at REAL NOT NULL, expires_at REAL NOT NULL, state TEXT NOT NULL, run_id TEXT, UNIQUE (schedule_id, due_at));
CREATE INDEX IF NOT EXISTS observations_run ON observations (run_id);
CREATE TABLE IF NOT EXISTS switches (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, value INTEGER NOT NULL, actor TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS facts (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, data TEXT NOT NULL, actor TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, scenario_digest TEXT NOT NULL REFERENCES scenarios(digest), target_id TEXT NOT NULL, target_url TEXT NOT NULL,
    state TEXT NOT NULL, outcome TEXT, reason TEXT, seed INTEGER NOT NULL, limits TEXT NOT NULL, compiled_digest TEXT,
    executor TEXT, approver TEXT NOT NULL, created_at REAL NOT NULL, started_at REAL, ended_at REAL, approval_id TEXT, target_revision INTEGER);
CREATE TABLE IF NOT EXISTS windows (
    run_id TEXT NOT NULL REFERENCES runs(id), source TEXT NOT NULL, start_ms INTEGER NOT NULL, data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS windows_run ON windows (run_id);
CREATE TABLE IF NOT EXISTS verdicts (
    run_id TEXT NOT NULL REFERENCES runs(id), kind TEXT NOT NULL, idx INTEGER NOT NULL, assertion TEXT NOT NULL,
    outcome TEXT NOT NULL, reason TEXT, evidence TEXT, PRIMARY KEY (run_id, kind, idx));
CREATE TABLE IF NOT EXISTS stimulus (run_id TEXT PRIMARY KEY REFERENCES runs(id), data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS targets (
    id TEXT NOT NULL, revision INTEGER NOT NULL, data TEXT, actor TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY (id, revision));
CREATE TABLE IF NOT EXISTS plans (
    id TEXT PRIMARY KEY, scenario_digest TEXT NOT NULL REFERENCES scenarios(digest), target_id TEXT NOT NULL, target_revision INTEGER NOT NULL,
    binding TEXT NOT NULL, requested_by TEXT NOT NULL, data TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY, plan_id TEXT NOT NULL REFERENCES plans(id), binding TEXT NOT NULL, actor TEXT NOT NULL, at REAL NOT NULL,
    expires_at REAL NOT NULL, used_by TEXT);
CREATE TRIGGER IF NOT EXISTS approvals_no_delete BEFORE DELETE ON approvals BEGIN SELECT RAISE(ABORT, 'approvals is write-once'); END;
CREATE TRIGGER IF NOT EXISTS approvals_used_once BEFORE UPDATE ON approvals
    WHEN OLD.used_by IS NOT NULL OR NEW.used_by IS NULL OR NEW.id <> OLD.id OR NEW.plan_id <> OLD.plan_id OR NEW.binding <> OLD.binding
      OR NEW.actor <> OLD.actor OR NEW.at <> OLD.at OR NEW.expires_at <> OLD.expires_at
    BEGIN SELECT RAISE(ABORT, 'an approval can only be used, once'); END;
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, subject TEXT NOT NULL,
    detail TEXT NOT NULL, previous TEXT NOT NULL, hash TEXT NOT NULL);
"""
_WRITE_ONCE = ("facts", "observations", "steps", "baselines", "drafts", "switches", "targets", "plans", "scenarios", "windows", "verdicts", "stimulus", "audit")
ACTIVE = ("starting", "running", "finishing")
GENESIS = "0" * 64


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _run(row) -> dict:
    r = dict(row)
    return {**r, "limits": json.loads(r["limits"]), **{k: json.loads(r[k]) if r.get(k) else None for k in ("parity", "report", "why")}}


class _RunLock:
    """Held for as long as a run is active. The operating system frees it when the process ends, however it ends,
    so a run whose lock is free is dead and a run whose lock is held is alive, in this process or another."""

    def __init__(self, path: str):
        self._path, self._file = path, None

    def take(self) -> bool:
        if self._file is not None:
            return False
        file = open(self._path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            file.close()
            return False
        self._file = file
        return True

    def free(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=30)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._run_lock = _RunLock(self.path + ".run-lock")
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.executescript(_SCHEMA)
            have = {r["name"] for r in self._db.execute("PRAGMA table_info(runs)")}
            for column in ("approval_id TEXT", "target_revision INTEGER", "parity TEXT", "report TEXT", "why TEXT"):      # a store made by release S2
                if column.split()[0] not in have:
                    self._db.execute(f"ALTER TABLE runs ADD COLUMN {column}")
            if "why" not in {r["name"] for r in self._db.execute("PRAGMA table_info(verdicts)")}:
                self._db.execute("ALTER TABLE verdicts ADD COLUMN why TEXT")
            if "parent" not in {r["name"] for r in self._db.execute("PRAGMA table_info(scenarios)")}:      # made before release S4
                self._db.execute("ALTER TABLE scenarios ADD COLUMN parent TEXT")
            for table in _WRITE_ONCE:
                for verb in ("UPDATE", "DELETE"):
                    self._db.execute(
                        f"CREATE TRIGGER IF NOT EXISTS {table}_no_{verb.lower()} BEFORE {verb} ON {table} "
                        f"BEGIN SELECT RAISE(ABORT, '{table} is write-once'); END")

    def close(self) -> None:
        self._run_lock.free()
        with self._lock:
            self._db.close()

    # ── Audit ────────────────────────────────────────────────────────
    def audit(self, actor: str, action: str, subject: str, detail: dict | None = None) -> str:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")     # read the last hash and add to it as one step, whoever else is writing
            try:
                row = self._db.execute("SELECT hash FROM audit ORDER BY id DESC LIMIT 1").fetchone()
                previous = row["hash"] if row else GENESIS
                at, text = time.time(), _json(detail or {})
                digest = hashlib.sha256(_json([previous, at, actor, action, subject, text]).encode("utf-8")).hexdigest()
                self._db.execute("INSERT INTO audit (at, actor, action, subject, detail, previous, hash) VALUES (?,?,?,?,?,?,?)",
                                 (at, actor, action, subject, text, previous, digest))
                self._db.execute("COMMIT")
                return digest
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def audit_entries(self, subject: str | None = None) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM audit" + (" WHERE subject = ?" if subject else "") + " ORDER BY id", (subject,) if subject else ()).fetchall()
        return [{**dict(r), "detail": json.loads(r["detail"])} for r in rows]

    def verify_audit(self) -> tuple[bool, int]:
        """(True, entries) when every entry follows from the one before; (False, the id of the first that does not)."""
        previous = GENESIS
        with self._lock:
            rows = self._db.execute("SELECT * FROM audit ORDER BY id").fetchall()
        for r in rows:
            expected = hashlib.sha256(_json([previous, r["at"], r["actor"], r["action"], r["subject"], r["detail"]]).encode("utf-8")).hexdigest()
            if r["previous"] != previous or r["hash"] != expected:
                return False, r["id"]
            previous = r["hash"]
        return True, len(rows)

    # ── Targets, plans, approvals ────────────────────────────────────
    def target(self, target_id: str) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM targets WHERE id = ? ORDER BY revision DESC LIMIT 1", (target_id,)).fetchone()
        return {"revision": row["revision"], "data": json.loads(row["data"])} if row and row["data"] else None

    def targets(self) -> list[dict]:
        with self._lock:
            ids = [r["id"] for r in self._db.execute("SELECT DISTINCT id FROM targets ORDER BY id")]
        return [t for t in (self.target(i) for i in ids) if t]

    def save_target(self, target_id: str, data: dict | None, actor: str, expected: int | None) -> int | None:
        """Adds a revision. expected is the revision the change was made from, None for a new target. data None removes it.
        Returns the new revision, or None when the target is not at that revision."""
        with self._lock:
            row = self._db.execute("SELECT revision, data FROM targets WHERE id = ? ORDER BY revision DESC LIMIT 1", (target_id,)).fetchone()
            live = row["revision"] if row and row["data"] else None
            if live != expected or (data is None and live is None):
                return None
            revision = (row["revision"] if row else 0) + 1
            try:
                self._db.execute("INSERT INTO targets VALUES (?,?,?,?,?)", (target_id, revision, _json(data) if data is not None else None, actor, time.time()))
            except sqlite3.IntegrityError:      # another process got there first
                return None
        old = json.loads(row["data"]) if row and row["data"] else None
        self.audit(actor, "target.removed" if data is None else "target.changed" if old else "target.registered", target_id, {"revision": revision, "old": old, "new": data})
        return revision

    def save_plan(self, p: dict) -> None:
        with self._lock:
            self._db.execute("INSERT INTO plans VALUES (?,?,?,?,?,?,?,?)", (p["id"], p["scenario_digest"], p["target_id"], p["target_revision"], p["binding"], p["requested_by"], _json(p), time.time()))

    def plan(self, plan_id: str) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT data FROM plans WHERE id = ?", (plan_id,)).fetchone()
        return json.loads(row["data"]) if row else None

    def save_approval(self, approval_id: str, plan_id: str, binding: str, actor: str, expires_at: float) -> None:
        with self._lock:
            self._db.execute("INSERT INTO approvals VALUES (?,?,?,?,?,?,NULL)", (approval_id, plan_id, binding, actor, time.time(), expires_at))

    def approval(self, approval_id: str) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
        return dict(row) if row else None

    # ── Scenarios ────────────────────────────────────────────────────
    def save_scenario(self, digest: str, canonical: str, author_kind: str, request_text: str | None = None, parent: str | None = None) -> None:
        """author_kind is person, library (a form of the test library), model, or model_edited with parent, the draft it was made from. The first record of a digest stays."""
        with self._lock:
            self._db.execute("INSERT OR IGNORE INTO scenarios (digest, canonical, author_kind, request_text, created_at, parent) VALUES (?,?,?,?,?,?)",
                             (digest, canonical, author_kind, request_text, time.time(), parent))

    def scenario(self, digest: str) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM scenarios WHERE digest = ?", (digest,)).fetchone()
        return dict(row) if row else None

    # ── Drafts and the pause ─────────────────────────────────────────
    def save_draft(self, d: dict) -> None:
        """The person's words are kept only with a scenario that came of them. Otherwise only their digest is."""
        with self._lock:
            self._db.execute("INSERT INTO drafts VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
                d["id"], d["actor"], time.time(), d["target_id"], d["target_revision"], d["request_text"] if d["scenario_digest"] else None,
                hashlib.sha256(d["request_text"].encode("utf-8")).hexdigest(), d["outcome"], d["scenario_digest"], d["model"], d["instruction"], _json(d["attempts"])))

    def drafts(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM drafts ORDER BY at").fetchall()
        return [{**dict(r), "attempts": json.loads(r["attempts"])} for r in rows]

    def switch(self, name: str) -> bool:
        with self._lock:
            row = self._db.execute("SELECT value FROM switches WHERE name = ? ORDER BY id DESC LIMIT 1", (name,)).fetchone()
        return bool(row and row["value"])

    def set_switch(self, name: str, value: bool, actor: str) -> None:
        with self._lock:
            self._db.execute("INSERT INTO switches (name, value, actor, at) VALUES (?,?,?,?)", (name, int(value), actor, time.time()))

    def fact(self, name: str) -> dict | None:
        """The newest entry under this name: {data, actor, at}. Earlier ones stay."""
        with self._lock:
            row = self._db.execute("SELECT data, actor, at FROM facts WHERE name = ? ORDER BY id DESC LIMIT 1", (name,)).fetchone()
        return {**dict(row), "data": json.loads(row["data"])} if row else None

    def save_fact(self, name: str, data: dict, actor: str) -> None:
        with self._lock:
            self._db.execute("INSERT INTO facts (name, data, actor, at) VALUES (?,?,?,?)", (name, _json(data), actor, time.time()))

    # ── Runs ─────────────────────────────────────────────────────────
    def create_run(self, run_id: str, scenario_digest: str, target_id: str, target_url: str, seed: int, limits: dict, approval_id: str,
                   executor: str, target_revision: int) -> tuple[str, str] | None:
        """Creates the run and uses up its approval in one transaction, or says why not.
        One run at a time, one run for each approval, and no run without one."""
        with self._lock:
            if not self._run_lock.take():
                return ("busy", "Another run is active. One run at a time.")
            problem = None
            self._db.execute("BEGIN IMMEDIATE")
            try:
                approval = self._db.execute("SELECT a.*, p.scenario_digest, p.target_id, p.target_revision FROM approvals a JOIN plans p ON p.id = a.plan_id WHERE a.id = ?", (approval_id,)).fetchone()
                current = self._db.execute("SELECT revision, data FROM targets WHERE id = ? ORDER BY revision DESC LIMIT 1", (target_id,)).fetchone()
                if self._db.execute(f"SELECT 1 FROM runs WHERE state IN ({','.join('?' * len(ACTIVE))})", ACTIVE).fetchone():
                    problem = ("busy", "Another run is active. One run at a time.")
                elif approval is None:
                    problem = ("approval.missing", "There is no such approval.")
                elif approval["used_by"] is not None:
                    problem = ("approval.used", "This approval was already used. One approval permits one run.")
                elif approval["expires_at"] <= time.time():
                    problem = ("approval.expired", "The approval has expired. A new one is needed.")
                elif (approval["scenario_digest"], approval["target_id"], approval["target_revision"]) != (scenario_digest, target_id, target_revision):
                    problem = ("approval.changed", "The approval is for another scenario or target.")
                elif current is None or current["data"] is None or current["revision"] != target_revision:
                    problem = ("approval.changed", "The target was changed or removed since the approval.")
                else:
                    self._db.execute("INSERT INTO runs (id, scenario_digest, target_id, target_url, state, seed, limits, approver, executor, created_at, approval_id, target_revision) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                                     (run_id, scenario_digest, target_id, target_url, "starting", seed, _json(limits), approval["actor"], executor, time.time(), approval_id, target_revision))
                    self._db.execute("UPDATE approvals SET used_by = ? WHERE id = ?", (run_id, approval_id))
                self._db.execute("ROLLBACK" if problem else "COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                self._run_lock.free()
                raise
            if problem:
                self._run_lock.free()
            return problem

    def update_run(self, run_id: str, **fields) -> None:
        allowed = {"state", "outcome", "reason", "compiled_digest", "started_at", "ended_at", "parity", "report", "why"}
        assert set(fields) <= allowed, set(fields) - allowed
        fields = {k: _json(v) if isinstance(v, dict) else v for k, v in fields.items()}
        with self._lock:
            self._db.execute(f"UPDATE runs SET {', '.join(k + ' = ?' for k in fields)} WHERE id = ?", (*fields.values(), run_id))
        if fields.get("state") == "ended":
            self._run_lock.free()

    def run(self, run_id: str) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return _run(row) if row else None

    def runs(self, limit: int = 200) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT r.*, s.canonical FROM runs r JOIN scenarios s ON s.digest = r.scenario_digest ORDER BY r.created_at DESC LIMIT ?", (limit,)).fetchall()
        return [{**_run({k: r[k] for k in r.keys() if k != "canonical"}), "scenario": json.loads(r["canonical"])["scenario"]} for r in rows]

    def scenarios(self, limit: int = 200) -> list[dict]:
        """The library: every scenario a person or the model wrote, newest first. The steps of a search are left out."""
        with self._lock:
            rows = self._db.execute("""SELECT s.*, (SELECT COUNT(*) FROM runs r WHERE r.scenario_digest = s.digest) AS runs,
                (SELECT outcome FROM runs r WHERE r.scenario_digest = s.digest ORDER BY created_at DESC LIMIT 1) AS last_outcome
                FROM scenarios s WHERE author_kind <> 'search' ORDER BY created_at DESC LIMIT ?""", (limit,)).fetchall()
        out = []
        for r in rows:
            d = json.loads(r["canonical"])
            out.append({"digest": r["digest"], "scenario": d["scenario"], "description": d["description"], "target": d["target"], "author_kind": r["author_kind"],
                        "created_at": r["created_at"], "runs": r["runs"], "last_outcome": r["last_outcome"]})
        return out

    def recover(self) -> list[str]:
        """A run still marked active when the engine starts did not end properly. It is recorded as aborted, never resumed.
        A run that is alive in another process is left alone."""
        if not self._run_lock.take():
            return []
        self._run_lock.free()
        with self._lock:
            rows = self._db.execute(f"SELECT id FROM runs WHERE state IN ({','.join('?' * len(ACTIVE))})", ACTIVE).fetchall()
        for r in rows:
            self.update_run(r["id"], state="ended", outcome="aborted", reason="The engine stopped while this run was active.", why={"code": "engine_gone", "values": []}, ended_at=time.time())
            self.audit("engine", "run.recovered", r["id"], {"outcome": "aborted"})
        return [r["id"] for r in rows]

    # ── Results ──────────────────────────────────────────────────────
    def save_windows(self, run_id: str, source: str, windows: list[dict]) -> None:
        with self._lock:
            self._db.executemany("INSERT INTO windows VALUES (?,?,?,?)", [(run_id, source, w["start_ms"], _json(w)) for w in windows])

    def windows(self, run_id: str) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT source, data FROM windows WHERE run_id = ? ORDER BY start_ms", (run_id,)).fetchall()
        return [{**json.loads(r["data"]), "source": r["source"]} for r in rows]

    def save_observation(self, run_id: str, o: dict) -> None:
        with self._lock:
            self._db.execute("INSERT INTO observations VALUES (?,?,?,?)", (run_id, o["at"], o["service"], _json(o)))

    def observations(self, run_id: str) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT data FROM observations WHERE run_id = ? ORDER BY at", (run_id,)).fetchall()
        return [json.loads(r["data"]) for r in rows]

    def save_step(self, run_id: str, step: dict) -> None:
        with self._lock:
            self._db.execute("INSERT INTO steps VALUES (?,?,?)", (run_id, step["step"], _json(step)))

    def steps(self, run_id: str) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT data FROM steps WHERE run_id = ? ORDER BY step", (run_id,)).fetchall()
        return [json.loads(r["data"]) for r in rows]

    # ── Baselines ────────────────────────────────────────────────────
    def pin(self, scenario_digest: str, target_id: str, run_id: str | None, time_percent: float | None, rate_points: float | None, actor: str) -> None:
        """run_id None takes the baseline away. The newest row counts."""
        with self._lock:
            self._db.execute("INSERT INTO baselines (scenario_digest, target_id, run_id, time_percent, rate_points, actor, at) VALUES (?,?,?,?,?,?,?)", (scenario_digest, target_id, run_id, time_percent, rate_points, actor, time.time()))

    def baseline(self, scenario_digest: str, target_id: str) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM baselines WHERE scenario_digest = ? AND target_id = ? ORDER BY id DESC LIMIT 1", (scenario_digest, target_id)).fetchone()
        return dict(row) if row and row["run_id"] else None

    # ── Schedules ────────────────────────────────────────────────────
    def save_schedule(self, r: dict) -> None:
        with self._lock:
            self._db.execute("INSERT INTO schedules VALUES (:id, :scenario_digest, :every, :at_time, :weekday, :window_minutes, 1, :next_due, :actor, :at)", r)

    def schedules(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT c.*, s.canonical FROM schedules c JOIN scenarios s ON s.digest = c.scenario_digest WHERE c.active = 1 ORDER BY c.next_due").fetchall()
        return [{**{k: r[k] for k in r.keys() if k != "canonical"}, "scenario": json.loads(r["canonical"])["scenario"], "target": json.loads(r["canonical"])["target"]} for r in rows]

    def end_schedule(self, schedule_id: str) -> bool:
        with self._lock:
            done = self._db.execute("UPDATE schedules SET active = 0 WHERE id = ? AND active = 1", (schedule_id,)).rowcount > 0
            self._db.execute("UPDATE pending SET state = 'cancelled' WHERE schedule_id = ? AND state = 'waiting'", (schedule_id,))
        return done

    def due(self, schedule_id: str, current: float, pending_id: str, due_at: float, expires_at: float, state: str, next_due: float) -> bool:
        """Adds the pending run of one due time and moves the schedule on, once, however often it is called."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                moved = self._db.execute("UPDATE schedules SET next_due = ? WHERE id = ? AND active = 1 AND next_due = ?", (next_due, schedule_id, current)).rowcount > 0
                if moved:
                    self._db.execute("INSERT OR IGNORE INTO pending VALUES (?,?,?,?,?,NULL)", (pending_id, schedule_id, due_at, expires_at, state))
                self._db.execute("COMMIT")
                return moved
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def expire(self, now: float) -> list[str]:
        with self._lock:
            ids = [r["id"] for r in self._db.execute("SELECT id FROM pending WHERE state = 'waiting' AND expires_at <= ?", (now,))]
            self._db.executemany("UPDATE pending SET state = 'missed' WHERE id = ? AND state = 'waiting'", [(i,) for i in ids])
        return ids

    def answer_pending(self, pending_id: str, run_id: str) -> bool:
        with self._lock:
            return self._db.execute("UPDATE pending SET state = 'ran', run_id = ? WHERE id = ? AND state = 'waiting' AND expires_at > ?", (run_id, pending_id, time.time())).rowcount > 0

    def pending(self, limit: int = 60) -> list[dict]:
        with self._lock:
            rows = self._db.execute("""SELECT p.*, c.scenario_digest, s.canonical FROM pending p JOIN schedules c ON c.id = p.schedule_id JOIN scenarios s ON s.digest = c.scenario_digest
                ORDER BY p.due_at DESC LIMIT ?""", (limit,)).fetchall()
        return [{**{k: r[k] for k in r.keys() if k != "canonical"}, "scenario": json.loads(r["canonical"])["scenario"]} for r in rows]

    # ── Retention (SIM-FR45) ─────────────────────────────────────────
    def prune(self, before: float) -> dict:
        """Removes the ten-second windows and the readings of Marsad of old runs. A pinned run keeps them. Runs, verdicts, stimulus records,
        scenarios, approvals and the audit are never removed."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                old = [r["id"] for r in self._db.execute("""SELECT id FROM runs WHERE state = 'ended' AND ended_at < ? AND id NOT IN (
                    SELECT b.run_id FROM baselines b WHERE b.run_id IS NOT NULL AND b.id = (SELECT MAX(x.id) FROM baselines x WHERE x.scenario_digest = b.scenario_digest AND x.target_id = b.target_id))""", (before,))]
                gone = {}
                for table in ("windows", "observations"):
                    self._db.execute(f"DROP TRIGGER {table}_no_delete")
                    gone[table] = sum(self._db.execute(f"DELETE FROM {table} WHERE run_id = ?", (run,)).rowcount for run in old)
                    self._db.execute(f"CREATE TRIGGER {table}_no_delete BEFORE DELETE ON {table} BEGIN SELECT RAISE(ABORT, '{table} is write-once'); END")
                self._db.execute("COMMIT")
                return gone
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def save_verdicts(self, run_id: str, kind: str, results: list[dict]) -> None:
        with self._lock:
            self._db.executemany("INSERT INTO verdicts (run_id, kind, idx, assertion, outcome, reason, evidence, why) VALUES (?,?,?,?,?,?,?,?)", [
                (run_id, kind, i, _json(r["assertion"]), r["outcome"], r.get("reason"), _json(r.get("evidence") or {}), _json(r["why"]) if r.get("why") else None) for i, r in enumerate(results)])

    def verdicts(self, run_id: str) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM verdicts WHERE run_id = ? ORDER BY kind DESC, idx", (run_id,)).fetchall()
        return [{"kind": r["kind"], "assertion": json.loads(r["assertion"]), "outcome": r["outcome"], "reason": r["reason"], "why": json.loads(r["why"]) if r["why"] else None, "evidence": json.loads(r["evidence"])} for r in rows]

    def save_stimulus(self, run_id: str, record: dict) -> None:
        with self._lock:
            self._db.execute("INSERT INTO stimulus VALUES (?,?)", (run_id, _json(record)))

    def stimulus(self, run_id: str) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT data FROM stimulus WHERE run_id = ?", (run_id,)).fetchone()
        return json.loads(row["data"]) if row else None
