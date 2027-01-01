import random
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import astuple, replace
from datetime import datetime
from sys import float_info
from uuid import uuid4

import pywintypes
import win32file

from .common import Fault, canonical
from .files import pinned, pinned_directory
from .policy import ACCOUNT_MAX, MAX_UNITS, Policy, check_ceiling, money_units

TERMINAL = ("COMPLETED", "CANCELLED", "FAILED", "CHECK_INPUT", "CHECK_ACCESS", "CHECK_BALANCE", "PLAN_EXPIRED",
            "POLICY_CHANGED", "NOT_SENT")
TERMINAL_SQL = ",".join(map(repr, TERMINAL))
MAX_POLL_RETRIES = 5
WAITING_STATES = {"EXPLICIT_SUBMIT": "CONFIRMED", "NO_SLOT": "WAITING_SLOT", "BUDGET_LIMIT": "WAITING_BUDGET"}
SCHEMA_VERSION = 5
SCHEMA = f"""
PRAGMA user_version = {SCHEMA_VERSION};
CREATE TABLE meta (context TEXT NOT NULL, volume INTEGER NOT NULL, file_hi INTEGER NOT NULL, file_lo INTEGER NOT NULL,
                   witness_volume INTEGER NOT NULL, witness_hi INTEGER NOT NULL, witness_lo INTEGER NOT NULL,
                   epoch INTEGER NOT NULL);
CREATE TABLE generations (op_key TEXT PRIMARY KEY, generation INTEGER NOT NULL);
CREATE TABLE settings (revision INTEGER NOT NULL, enabled INTEGER NOT NULL, paused INTEGER NOT NULL,
                       daily INTEGER NOT NULL, create_cap INTEGER NOT NULL, edit_cap INTEGER NOT NULL,
                       video_cap INTEGER NOT NULL, currency TEXT NOT NULL, slots INTEGER NOT NULL, wait INTEGER NOT NULL);
CREATE TABLE waiting (
    plan_id TEXT PRIMARY KEY, owner TEXT NOT NULL, model TEXT NOT NULL, amount TEXT NOT NULL, currency TEXT NOT NULL,
    expires_at REAL NOT NULL, revision INTEGER NOT NULL, op_key TEXT NOT NULL, generation INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT 'EXPLICIT_SUBMIT'
);
CREATE TABLE jobs (
    job_id TEXT PRIMARY KEY, plan_id TEXT NOT NULL UNIQUE, fingerprint TEXT NOT NULL, body_hash TEXT NOT NULL,
    op_key TEXT NOT NULL, model TEXT NOT NULL, kind TEXT NOT NULL, revision TEXT NOT NULL,
    amount TEXT NOT NULL, units INTEGER NOT NULL, currency TEXT NOT NULL, owner TEXT NOT NULL,
    settled_utc REAL, settled_day TEXT, charged_units INTEGER,
    state TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL, request_id TEXT UNIQUE,
    read_only INTEGER NOT NULL DEFAULT 0, poll_owner TEXT,
    next_poll REAL NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0, cycle REAL,
    cancel_disposition TEXT, cancel_http INTEGER,
    fetch_owner TEXT, fetch_after REAL NOT NULL DEFAULT 0, fetch_failures INTEGER NOT NULL DEFAULT 0,
    fetch_cycle REAL, result TEXT
);
CREATE UNIQUE INDEX one_active_operation ON jobs(op_key) WHERE state NOT IN ({TERMINAL_SQL});
"""


class Journal:
    @staticmethod
    def initialize(path, context, policy=Policy()):
        # Only simulation initialization and explicit owner provisioning may create databases.
        witness = path.with_name("journal-witness.sqlite3")
        with pinned_directory(path.parent):
            with path.open("xb"):
                pass
            with witness.open("xb"):
                pass
            with Journal._pair(path, witness) as (db, identity, witness_identity):
                db.executescript("BEGIN IMMEDIATE;" + SCHEMA)
                db.execute("CREATE TABLE guard.witness (context TEXT NOT NULL, epoch INTEGER NOT NULL)")
                db.execute("INSERT INTO meta VALUES (?,?,?,?,?,?,?,0)", (context, *identity, *witness_identity))
                db.execute("INSERT INTO guard.witness VALUES (?,0)", (context,))
                policy.validate()
                Journal._insert_policy(db, policy)

    def __init__(self, path, context, now):
        self.path, self.context, self.now = path, context, now
        self.witness = path.with_name("journal-witness.sqlite3")
        self.identity = None
        self.closed = False
        try:
            with pinned_directory(path.parent):
                with pinned(path, shared_write=True) as (_, info):
                    self.identity = info[4], info[8], info[9]
            with self.transaction():
                pass
        except (OSError, pywintypes.error, Fault):
            self.close()
            raise self.unavailable() from None

    def close(self):
        self.closed = True

    @staticmethod
    def unavailable():
        return Fault("JOURNAL_UNAVAILABLE", "Журнал недоступен или изменён.", "Восстановите исходный журнал без повторной отправки.")

    def _lease_path(self, owner):
        return self.path.parent / f"lease-{owner}"

    @contextmanager
    def attempt_lease(self):
        attempt = uuid4().hex
        try:
            with pinned_directory(self.path.parent):
                lease = win32file.CreateFile(str(self._lease_path(attempt)), 0xC0000000, 0, None, 1,
                                             0x04200000, None)  # OPEN_REPARSE_POINT | DELETE_ON_CLOSE
        except (OSError, pywintypes.error):
            raise self.unavailable() from None
        try:
            yield attempt
        finally:
            lease.Close()

    def _active(self, owner):
        if not isinstance(owner, str) or len(owner) != 32 or any(c not in "0123456789abcdef" for c in owner):
            raise self.unavailable()
        # The exclusive handle forbids a second open while the attempt is active.
        try:
            win32file.CreateFile(str(self._lease_path(owner)), 0x80000000, 1, None, 3, 0x00200000, None).Close()
            return False
        except pywintypes.error as exc:
            if exc.winerror == 32:
                return True
            if exc.winerror == 2:
                return False
            raise self.unavailable() from None

    @staticmethod
    @contextmanager
    def _pair(path, witness, expected_identity=None):
        with (pinned_directory(path.parent), pinned(path, shared_write=True) as (_, main_info),
              pinned(witness, shared_write=True) as (_, guard_info)):
            identity = main_info[4], main_info[8], main_info[9]
            witness_identity = guard_info[4], guard_info[8], guard_info[9]
            if (expected_identity is not None and identity != expected_identity) or identity[0] != witness_identity[0]:
                raise Journal.unavailable()
            with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=4)) as db, db:
                db.execute("PRAGMA trusted_schema = OFF")
                db.execute("ATTACH DATABASE ? AS guard", (witness.as_uri() + "?mode=rw",))
                # SQLite uses a super-journal for an atomic commit across both disk-backed databases.
                for schema in ("main", "guard"):
                    if db.execute(f"PRAGMA {schema}.journal_mode").fetchone()[0] != "delete":
                        raise Journal.unavailable()
                    db.execute(f"PRAGMA {schema}.synchronous = FULL")
                    if db.execute(f"PRAGMA {schema}.synchronous").fetchone()[0] != 2:
                        raise Journal.unavailable()
                yield db, identity, witness_identity

    @contextmanager
    def transaction(self):
        try:
            if self.closed:
                raise self.unavailable()
            with self._pair(self.path, self.witness, self.identity) as (db, identity, witness_identity):
                db.execute("BEGIN IMMEDIATE")
                if db.execute("PRAGMA main.user_version").fetchone()[0] != SCHEMA_VERSION:
                    raise self.unavailable()
                meta = db.execute("SELECT * FROM main.meta").fetchall()
                if len(meta) != 1 or meta[0][:-1] != (self.context, *identity, *witness_identity):
                    raise self.unavailable()
                epoch = meta[0][-1]
                if db.execute("SELECT context,epoch FROM guard.witness").fetchall() != [(self.context, epoch)]:
                    raise self.unavailable()
                db.row_factory = sqlite3.Row
                for row in db.execute("SELECT DISTINCT owner FROM jobs WHERE state='SUBMITTING'").fetchall():
                    if not self._active(row[0]):
                        db.execute("UPDATE jobs SET state='UNKNOWN_SUBMISSION', updated=? WHERE owner=? AND state='SUBMITTING'",
                                   (self.now(), row[0]))
                yield db
                if db.total_changes:
                    db.execute("UPDATE main.meta SET epoch=?", (epoch + 1,))
                    db.execute("UPDATE guard.witness SET epoch=?", (epoch + 1,))
        except (sqlite3.Error, OSError):
            raise self.unavailable() from None

    @staticmethod
    def _get(db, job_id):
        row = db.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            raise Fault("UNKNOWN_JOB", "Задание отсутствует в этом журнале.")
        return row

    def get(self, job_id):
        with self.transaction() as db:
            return self._get(db, job_id)

    def confirm_waiting(self, plan, owner):
        with self.transaction() as db:
            policy, stamp = self._policy(db), self.now()
            self._check_plan(policy, plan, stamp)
            self._check_generation(db, plan)
            check_ceiling(plan.amount, plan.ceiling)
            units = money_units(plan.amount)
            policy.check(plan.operation, units, plan.currency)
            if self._budget(db, policy, stamp)["available"] < units:
                raise Fault("BUDGET_LIMIT", "Дневного остатка недостаточно для этого плана.")
            db.execute("""INSERT INTO waiting(plan_id,owner,model,amount,currency,expires_at,revision,op_key,generation)
                          VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(plan_id) DO NOTHING""",
                       (plan.plan_id, owner, plan.model_id, plan.amount, plan.currency, plan.expires_at,
                        plan.policy_revision, plan.op_key, plan.generation))
            row = db.execute("SELECT owner,reason,amount,expires_at FROM waiting WHERE plan_id=?", (plan.plan_id,)).fetchone()
            return (row["owner"] == owner and row["reason"] in WAITING_STATES
                    and (row["amount"], row["expires_at"]) == (plan.amount, plan.expires_at))

    def clear_consent_for_reprice(self, old, replacement, owner):
        with self.transaction() as db:
            self._check_plan(self._policy(db), replacement, self.now())
            self._check_generation(db, replacement)
            if not db.execute("""DELETE FROM waiting WHERE plan_id=? AND owner=? AND reason<>'REVOKED'
                                AND revision=? AND op_key=? AND generation=? AND amount=? AND expires_at=?""",
                              (old.plan_id, owner, old.policy_revision, old.op_key, old.generation,
                               old.amount, old.expires_at)).rowcount:
                raise Fault("CONSENT_REVOKED")

    def check_refusal(self, plan):
        with self.transaction() as db:
            self._check_plan(self._policy(db), plan, self.now())
            self._check_generation(db, plan)

    def review_state(self, plan_id, plan, confirmed):
        with self.transaction() as db:
            return self._review_state(db, self._policy(db), self.now(), plan_id, plan, confirmed)

    def _review_state(self, db, policy, stamp, plan_id, plan, confirmed):
        job = db.execute("SELECT * FROM jobs WHERE plan_id=?", (plan_id,)).fetchone()
        if job is not None:
            return job["state"], job
        if plan is None:
            return "NOT_PENDING", None
        return self._pending_state(db, policy, stamp, plan, confirmed), None

    def _pending_state(self, db, policy, stamp, plan, confirmed):
        try:
            self._check_plan(policy, plan, stamp)
            self._check_generation(db, plan)
        except Fault as exc:
            return exc.code
        if not confirmed:
            return "CONSENT_REQUIRED"
        row = db.execute("SELECT reason FROM waiting WHERE plan_id=?", (plan.plan_id,)).fetchone()
        return WAITING_STATES.get(row[0], "CONSENT_REVOKED") if row else "CONSENT_REVOKED"

    def plan_states(self, plans, grants):
        with self.transaction() as db:
            policy, stamp = self._policy(db), self.now()
            return policy, {pid: self._pending_state(db, policy, stamp, plan, pid in grants)
                            for pid, plan in plans.items()}

    def queue(self):
        with self.transaction() as db:
            return self._queue(db, self._policy(db), self.now())

    def _queue(self, db, policy, stamp):
        db.execute("""DELETE FROM waiting WHERE expires_at<=? OR revision<>? OR generation <
                      COALESCE((SELECT generation FROM generations WHERE generations.op_key=waiting.op_key),0)""",
                   (stamp, policy.revision))
        for (owner,) in db.execute("SELECT DISTINCT owner FROM waiting").fetchall():
            if not self._active(owner):
                db.execute("DELETE FROM waiting WHERE owner=?", (owner,))
        waiting = db.execute("""SELECT plan_id,model,amount,currency,expires_at,reason FROM waiting
                                WHERE reason<>'REVOKED' ORDER BY expires_at, plan_id""").fetchall()
        jobs = db.execute(f"SELECT * FROM jobs WHERE state NOT IN ({TERMINAL_SQL}) ORDER BY created DESC, job_id").fetchall()
        jobs += db.execute(f"SELECT * FROM jobs WHERE state IN ({TERMINAL_SQL}) ORDER BY updated DESC, job_id LIMIT 20").fetchall()
        return jobs, waiting

    def jobs_snapshot(self, plan_id, plan, confirmed):
        with self.transaction() as db:
            policy, stamp = self._policy(db), self.now()
            jobs, waiting = self._queue(db, policy, stamp)
            review = self._review_state(db, policy, stamp, plan_id, plan, confirmed) if plan_id is not None else None
            return jobs, waiting, self._budget(db, policy, stamp), review

    def revoke_waiting(self, plan_id):
        with self.transaction() as db:
            return bool(db.execute("""UPDATE waiting SET reason='REVOKED' WHERE plan_id=? AND reason<>'REVOKED'
                AND expires_at>? AND revision=? AND generation=COALESCE(
                    (SELECT generation FROM generations WHERE generations.op_key=waiting.op_key),0)""",
                                   (plan_id, self.now(), self._policy(db).revision)).rowcount)

    def generation(self, op_key):
        with self.transaction() as db:
            if db.execute(f"SELECT 1 FROM jobs WHERE op_key=? AND state NOT IN ({TERMINAL_SQL})", (op_key,)).fetchone():
                raise Fault("OPERATION_BUSY", "Операция занята или исход отправки неизвестен.", "Сверьте текущее задание.")
            row = db.execute("SELECT generation FROM generations WHERE op_key=?", (op_key,)).fetchone()
            return row[0] if row else 0

    @staticmethod
    def _insert_policy(db, policy):
        # Keep the v5 row readable by older clients. An old writer advancing
        # the revision without the marker restores separate limits.
        db.execute("INSERT INTO settings VALUES (?,?,?,?,?,?,?,?,?,?)", astuple(policy)[:-1])
        if policy.shared_budget:
            db.execute("CREATE TABLE IF NOT EXISTS shared_budget (revision INTEGER NOT NULL)")
            db.execute("DELETE FROM shared_budget")
            db.execute("INSERT INTO shared_budget VALUES (?)", (policy.revision,))

    @staticmethod
    def _policy(db):
        rows = db.execute("SELECT * FROM settings").fetchall()
        if len(rows) != 1 or rows[0][1] not in (0, 1) or rows[0][2] not in (0, 1):
            raise Journal.unavailable()
        revision, enabled, paused, *fields = rows[0]
        marker = db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='shared_budget'").fetchone()
        shared = marker is not None and db.execute("SELECT 1 FROM shared_budget WHERE revision=?", (revision,)).fetchone() is not None
        policy = Policy(revision, bool(enabled), bool(paused), *fields, shared_budget=shared)
        policy.validate()
        return policy

    def policy(self):
        with self.transaction() as db:
            return self._policy(db)

    def save_policy(self, proposed):
        proposed.validate()
        with self.transaction() as db:
            current = self._policy(db)
            if current.revision != proposed.revision:
                raise Fault("POLICY_CONFLICT", "Другое окно сохранило настройки. Загрузите текущую версию.")
            if current == proposed:
                return current
            if proposed.currency != current.currency and db.execute("SELECT 1 FROM jobs LIMIT 1").fetchone():
                raise Fault("INVALID_POLICY", "Валюту действующего финансового журнала нельзя менять.")
            saved = replace(proposed, revision=current.revision + 1)
            db.execute("DELETE FROM settings")
            self._insert_policy(db, saved)
            return saved

    def update_connection(self, expected_revision, write, *, preserve_payment=False, slots_ceiling=ACCOUNT_MAX):
        # Serialize deliberate GUI changes and invalidate all open confirmations, including A→B→A.
        with self.transaction() as db:
            current = self._policy(db)
            if current.revision != expected_revision:
                raise Fault("POLICY_CONFLICT", "Другое окно сохранило настройки. Загрузите текущую версию.")
            # Commit invalidation and the migrated ceiling before the file can be replaced.
            # Interruption must not restore old grants or increase effective parallelism.
            enabled = current.enabled if preserve_payment else False
            db.execute("UPDATE settings SET revision=revision+1,enabled=?,slots=MIN(slots,?)", (enabled, slots_ceiling))
            if current.shared_budget:
                db.execute("UPDATE shared_budget SET revision=revision+1")
        with self.transaction() as db:
            policy = self._policy(db)
            if policy.revision != expected_revision + 1 or policy.enabled != enabled:
                raise Fault("POLICY_CONFLICT", "Настройки изменились; подключение не сохранено.")
            write()
            db.execute("UPDATE settings SET revision=revision+1")
            if policy.shared_budget:
                db.execute("UPDATE shared_budget SET revision=revision+1")

    @staticmethod
    def _day(stamp):
        return datetime.fromtimestamp(stamp).date().isoformat()

    def _budget(self, db, policy, stamp):
        day = self._day(stamp)
        fact = estimate = reserved = uncertain = active = 0
        for state, units, charged in db.execute(f"""SELECT state,units,charged_units FROM jobs
                WHERE state NOT IN ({TERMINAL_SQL}) OR (state='COMPLETED' AND settled_day=?)""", (day,)):
            if state == "COMPLETED":
                if charged is None:
                    estimate += units
                else:
                    fact += charged
            else:
                active += 1
                if state == "UNKNOWN_SUBMISSION":
                    uncertain += units
                else:
                    reserved += units
        return dict(day=day, currency=policy.currency, daily=policy.daily, slots=policy.slots, active=active,
                    fact=fact, estimate=estimate, reserved=reserved, uncertain=uncertain,
                    available=policy.daily - fact - estimate - reserved - uncertain)

    def budget(self):
        return self.policy_and_budget()[1]

    def policy_and_budget(self):
        with self.transaction() as db:
            policy = self._policy(db)
            return policy, self._budget(db, policy, self.now())

    def record_charge(self, job_id, units, currency):
        if type(units) is not int or not 0 <= units <= MAX_UNITS:
            raise Fault("INVALID_CHARGE", "Сумма сверки недопустима.")
        with self.transaction() as db:
            job = self._get(db, job_id)
            if job["state"] != "COMPLETED" or currency != job["currency"] or job["charged_units"] not in (None, units):
                raise Fault("INVALID_CHARGE", "Сверка не соответствует заданию или уже записанному факту.")
            if job["charged_units"] is None:
                db.execute("UPDATE jobs SET charged_units=? WHERE job_id=?", (units, job_id))

    @staticmethod
    def _check_plan(policy, plan, stamp):
        if stamp >= plan.expires_at:
            raise Fault("PLAN_EXPIRED", "План просрочен.", "Подготовьте и подтвердите новый план.")
        if policy.revision != plan.policy_revision:
            raise Fault("POLICY_CHANGED", "Настройки изменились. Подготовьте и подтвердите новый план.")

    @staticmethod
    def _check_generation(db, plan):
        current = db.execute("SELECT generation FROM generations WHERE op_key=?", (plan.op_key,)).fetchone()
        if (current[0] if current else 0) != plan.generation:
            raise Fault("STALE_PLAN", "Другая отправка уже использовала это поколение.", "При известном завершении подготовьте и подтвердите новый план.")

    def _check_dispatch(self, policy, plan):
        self._check_plan(policy, plan, self.now())
        check_ceiling(plan.amount, plan.ceiling)
        policy.check(plan.operation, money_units(plan.amount), plan.currency)

    def before_post(self, plan, job_id):
        with self.transaction() as db:
            job = self._get(db, job_id)
            policy = self._policy(db)
            self._check_dispatch(policy, plan)
            budget = self._budget(db, policy, self.now())
            if (job["state"] != "SUBMITTING" or job["fingerprint"] != plan.fingerprint
                    or budget["available"] < 0):
                raise Fault("NOT_SENT", "Условия отправки изменились. Запрос не передан.")

    def reserve(self, plan, attempt):
        with self.transaction() as db:
            prior = db.execute("SELECT * FROM jobs WHERE plan_id=?", (plan.plan_id,)).fetchone()
            if prior:
                return prior, False
            policy = self._policy(db)
            self._check_dispatch(policy, plan)
            self._check_generation(db, plan)
            pending = db.execute("SELECT reason FROM waiting WHERE plan_id=?", (plan.plan_id,)).fetchone()
            if not pending or pending["reason"] == "REVOKED":
                raise Fault("CONSENT_REVOKED", "Согласие отозвано. Подготовьте и подтвердите новый план.")
            units = money_units(plan.amount)
            budget = self._budget(db, policy, self.now())
            model_active = db.execute(f"SELECT COUNT(*) FROM jobs WHERE model=? AND state NOT IN ({TERMINAL_SQL})",
                                      (plan.model_id,)).fetchone()[0]
            if budget["active"] >= min(policy.slots, plan.account_slots, ACCOUNT_MAX) or model_active >= plan.model_slots:
                db.execute("UPDATE waiting SET reason='NO_SLOT' WHERE plan_id=?", (plan.plan_id,))
                return Fault("NO_SLOT", "Нет свободного слота аккаунта или модели.", "После освобождения слота вызовите submit явно."), False
            if units > budget["available"]:
                db.execute("UPDATE waiting SET reason='BUDGET_LIMIT' WHERE plan_id=?", (plan.plan_id,))
                return Fault("BUDGET_LIMIT", "Дневного остатка с учётом всех резервов недостаточно."), False
            db.execute("INSERT INTO generations VALUES (?, ?) ON CONFLICT(op_key) DO UPDATE SET generation=excluded.generation",
                       (plan.op_key, plan.generation + 1))
            stamp = self.now()
            if stamp >= plan.expires_at:
                raise Fault("PLAN_EXPIRED", "План просрочен.", "Подготовьте и подтвердите новый план.")
            db.execute("""INSERT INTO jobs(job_id,plan_id,fingerprint,body_hash,op_key,model,kind,revision,amount,units,currency,
                         owner,state,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'SUBMITTING',?,?)""",
                       (attempt, plan.plan_id, plan.fingerprint, plan.request_sha256, plan.op_key, plan.model_id,
                        plan.kind, plan.map_hash, plan.amount, units, plan.currency, attempt, stamp, stamp))
            db.execute("DELETE FROM waiting WHERE plan_id=?", (plan.plan_id,))
            return self._get(db, attempt), True

    def release_unsent_for_reprice(self, old, replacement, attempt):
        with self.transaction() as db:
            self._check_plan(self._policy(db), replacement, self.now())
            self._check_generation(db, replacement)
            # This reservation was fenced by the transport's first-write hook.
            # Leave the generation advanced so competing snapshots stay stale.
            if not db.execute("""DELETE FROM jobs WHERE job_id=? AND plan_id=? AND owner=? AND state='SUBMITTING'
                                AND fingerprint=? AND request_id IS NULL""",
                              (attempt, old.plan_id, attempt, old.fingerprint)).rowcount:
                raise Fault("NOT_SENT")

    def submitted(self, job_id, state, request_id, retry_after):
        received = self.now()
        with self.transaction() as db:
            if request_id and db.execute("SELECT 1 FROM jobs WHERE request_id=?", (request_id,)).fetchone():
                state, request_id = "UNKNOWN_SUBMISSION", None
            delay = self.retry_delay(retry_after) if state == "ACCEPTED" else 0
            db.execute("""UPDATE jobs SET state=?,request_id=?,updated=?,next_poll=MAX(next_poll,?)
                          WHERE job_id=? AND state='SUBMITTING' AND owner=?""",
                       (state, request_id, received, received + delay if delay else 0, job_id, job_id))
            return self._get(db, job_id)

    def recover(self, job_id, request_id, verify):
        with self.attempt_lease() as attempt:
            with self.transaction() as db:
                job = self._get(db, job_id)
                if job["state"] != "UNKNOWN_SUBMISSION" or db.execute("SELECT 1 FROM jobs WHERE request_id=?", (request_id,)).fetchone():
                    return False
                if job["poll_owner"]:
                    if self._active(job["poll_owner"]):
                        raise Fault("RECOVERY_IN_PROGRESS", "Другое окно уже проверяет этот ID задания.")
                    db.execute("UPDATE jobs SET poll_owner=NULL,next_poll=MAX(next_poll,?) WHERE job_id=?",
                               (self.now() + 2, job_id))
                    return False
                if self.now() < job["next_poll"]:
                    return False
                db.execute("UPDATE jobs SET poll_owner=? WHERE job_id=?", (attempt, job_id))

            started = None

            def before_send():
                nonlocal started
                started = self.now()
                return True

            observed, delay = None, 0
            try:
                observed, delay = verify(job, request_id, before_send)
            finally:
                received = self.now()
                next_poll = max(started + 2 if started is not None else 0,
                                received + self.retry_delay(delay) if delay else 0)
                with self.transaction() as db:
                    current = self._get(db, job_id)
                    if current["poll_owner"] != attempt or current["state"] != "UNKNOWN_SUBMISSION":
                        raise self.unavailable()
                    if not observed or db.execute("SELECT 1 FROM jobs WHERE request_id=?", (request_id,)).fetchone():
                        observed = None
                        db.execute("UPDATE jobs SET poll_owner=NULL,next_poll=MAX(next_poll,?) WHERE job_id=?",
                                   (next_poll, job_id))
                    else:
                        completed = observed == "COMPLETED"
                        db.execute("""UPDATE jobs SET state=?,request_id=?,updated=?,read_only=1,poll_owner=NULL,
                                      next_poll=MAX(next_poll,?),settled_utc=?,settled_day=? WHERE job_id=?""",
                                   (observed, request_id, received, next_poll, received if completed else None,
                                    self._day(received) if completed else None, job_id))
            return observed is not None

    def defer_poll(self, job_id, retry_after):
        delay = self.retry_delay(retry_after)
        if delay:
            deadline = self.now() + delay
            with self.transaction() as db:
                db.execute("UPDATE jobs SET next_poll=? WHERE job_id=? AND next_poll<?", (deadline, job_id, deadline))

    def reserve_poll(self, job_id, attempt):
        with self.transaction() as db:
            row = self._get(db, job_id)
            current = self.now()
            if not row["request_id"] or row["state"] in TERMINAL:
                return row, None, False
            if row["cycle"] is not None and current - row["cycle"] >= self._policy(db).wait:
                # Close the cycle without releasing a still-running GET.
                db.execute("UPDATE jobs SET cycle=NULL,failures=0 WHERE job_id=?", (job_id,))
                return row, "WAIT_TIMEOUT", False
            if row["poll_owner"]:
                if self._active(row["poll_owner"]):
                    return row, "POLL_IN_PROGRESS", False
                observed_dead_at = self.now()
                cycle, failures = row["cycle"], row["failures"]
                delay, code = 2, "POLL_TOO_SOON"
                if cycle is not None:
                    # Count a possibly dispatched GET once. Negative counts are crashes without a recorded error.
                    if failures > 0:
                        failures += 1
                        delay, code = self.backoff(failures, 0), "RETRY_LATER"
                    else:
                        failures -= 1
                    if abs(failures) > MAX_POLL_RETRIES:
                        cycle, failures, code = None, 0, "WAIT_TIMEOUT"
                db.execute("""UPDATE jobs SET poll_owner=NULL,next_poll=MAX(next_poll,?),failures=?,cycle=?
                              WHERE job_id=?""", (observed_dead_at + delay, failures, cycle, job_id))
                return self._get(db, job_id), code, False
            if current < row["next_poll"]:
                return row, "RETRY_LATER" if row["failures"] > 0 else "POLL_TOO_SOON", False
            db.execute("UPDATE jobs SET poll_owner=?,cycle=COALESCE(cycle,?) WHERE job_id=?", (attempt, current, job_id))
            return self._get(db, job_id), None, row["cycle"] is None

    @staticmethod
    def retry_delay(retry_after):
        return retry_after if type(retry_after) in (float, int) and 0 < retry_after <= float_info.max else 0

    @staticmethod
    def backoff(failures, retry_after):
        return max(Journal.retry_delay(retry_after), random.uniform(2, min(30, 2**(min(failures, 5) + 1))))

    def polled(self, reservation, started, *, remote=None, code=None, retry_after=0, new_cycle=False):
        job_id = reservation["job_id"]
        received = self.now()
        with self.transaction() as db:
            row = self._get(db, job_id)
            if row["poll_owner"] != reservation["poll_owner"] or row["state"] in TERMINAL:
                return row, None
            if code == "POLL_TOO_SOON":
                # This GET never started; discard any cycle created solely for its reservation.
                db.execute("UPDATE jobs SET poll_owner=NULL,cycle=? WHERE job_id=?",
                           (None if new_cycle else row["cycle"], job_id))
                return self._get(db, job_id), code
            state, updated, cycle = row["state"], row["updated"], row["cycle"]
            timed_out = code == "WAIT_TIMEOUT" or cycle is None or received - cycle >= self._policy(db).wait
            terminal = remote in TERMINAL
            failures, next_poll = 0, row["next_poll"]
            if started is not None:
                next_poll = max(next_poll, started + 2)
            if not terminal and (delay := self.retry_delay(retry_after)):
                next_poll = max(next_poll, received + delay)
            if remote and (terminal or not timed_out):
                if state != "IN_PROGRESS" or remote != "IN_QUEUE":
                    state = remote
                updated = received
            elif code == "RETRY_LATER":
                # Closing a cycle clears persisted failures, not the ordinal of the dispatched attempt.
                failures = abs(reservation["failures"]) + 1
                next_poll = max(next_poll, received + self.backoff(failures, 0))
                timed_out = timed_out or failures > MAX_POLL_RETRIES
            if timed_out and (code == "RETRY_LATER" or (remote and not terminal)):
                code = "WAIT_TIMEOUT"
            if terminal or timed_out:
                cycle, failures = None, 0
            db.execute("""UPDATE jobs SET poll_owner=NULL,state=?,updated=?,next_poll=?,failures=?,cycle=?
                          WHERE job_id=?""", (state, updated, next_poll, failures, cycle, job_id))
            if state == "COMPLETED":
                db.execute("UPDATE jobs SET settled_utc=?,settled_day=? WHERE job_id=?", (received, self._day(received), job_id))
            return self._get(db, job_id), code

    def request_cancel(self, job_id, *, claim):
        with self.transaction() as db:
            job = self._get(db, job_id)
            if not job["request_id"] or job["state"] in TERMINAL or job["cancel_disposition"] is not None:
                return job, False
            if job["read_only"]:
                raise Fault("RECOVERY_READ_ONLY", "Восстановленное задание доступно только для чтения.")
            if claim:
                db.execute("UPDATE jobs SET cancel_disposition='unknown',updated=? WHERE job_id=?", (self.now(), job_id))
            return job, True

    def record_cancel(self, job_id, disposition, status, retry_after):
        received = self.now()
        delay = self.retry_delay(retry_after)
        with self.transaction() as db:
            db.execute("UPDATE jobs SET cancel_disposition=?,cancel_http=?,next_poll=MAX(next_poll,?) WHERE job_id=?",
                       (disposition, status, received + delay if delay else 0, job_id))
            return self._get(db, job_id)

    def reserve_fetch(self, job_id, attempt):
        with self.transaction() as db:
            job = self._get(db, job_id)
            if job["fetch_owner"] and self._active(job["fetch_owner"]):
                raise Fault("FETCH_IN_PROGRESS", "Результат уже скачивается.")
            now = self.now()
            if job["fetch_cycle"] is not None and now - job["fetch_cycle"] >= self._policy(db).wait:
                db.execute("UPDATE jobs SET fetch_cycle=NULL,fetch_failures=0 WHERE job_id=?", (job_id,))
                return job, "WAIT_TIMEOUT"
            if now < job["fetch_after"]:
                return job, "RETRY_LATER"
            db.execute("UPDATE jobs SET fetch_owner=?,fetch_cycle=COALESCE(fetch_cycle,?) WHERE job_id=?", (attempt, now, job_id))
            return self._get(db, job_id), None

    def defer_fetch(self, job_id, attempt, retry_after):
        delay = self.retry_delay(retry_after)
        if delay:
            deadline = self.now() + delay
            with self.transaction() as db:
                db.execute("UPDATE jobs SET fetch_after=MAX(fetch_after,?) WHERE job_id=? AND fetch_owner=?",
                           (deadline, job_id, attempt))

    def finish_fetch(self, job_id, attempt, result, retry_after):
        with self.transaction() as db:
            job = self._get(db, job_id)
            if job["fetch_owner"] != attempt:
                raise self.unavailable()
            code, after, failures, cycle = None, job["fetch_after"], 0, None
            if retry_after is not None:
                now, failures = self.now(), job["fetch_failures"] + 1
                after = max(after, now + self.backoff(failures, retry_after))
                if failures > 5 or now - job["fetch_cycle"] >= self._policy(db).wait:
                    code, failures = "WAIT_TIMEOUT", 0
                else:
                    code, cycle = "RETRY_LATER", job["fetch_cycle"]
            db.execute("""UPDATE jobs SET result=COALESCE(?, result),fetch_owner=NULL,fetch_after=?,fetch_failures=?,
                          fetch_cycle=? WHERE job_id=? AND fetch_owner=?""",
                       (canonical(result).decode("ascii") if result else None, after, failures, cycle, job_id, attempt))
            return self._get(db, job_id), code
