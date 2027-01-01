import json
import re
import sqlite3
import time
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import dataclass, replace
from threading import Condition, RLock
from unicodedata import category
from uuid import uuid4

from jsonschema import Draft202012Validator

from .adapter import API_REVISION, CHARACTER_SWAP, CatalogQuoteChanged, Request, video_input_disabled
from .common import Fault, bounded_json, canonical, digest, ok, segment
from .files import checked_result, publish_result, read_reference
from .journal import TERMINAL, WAITING_STATES
from .policy import DEFAULT_CURRENCY, money_units

PLAN_TTL = 300
PLAN_BYTES = 256 * 1024**2


def _arguments(*, optional=(), **properties):
    return dict(type="object", properties=properties, required=[key for key in properties if key not in optional], additionalProperties=False)


ID = dict(type="string", pattern=r"^[a-f0-9]{32}$", minLength=32, maxLength=32)
MODEL = dict(type="string", pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$", maxLength=100)
MAX_REVIEW_WAIT_MS = 15_000
TOOLS = {
    "list_models": ("Просмотреть локальный снимок каталога XField.", _arguments(kind=dict(enum=["image", "video"]))),
    "describe_model": ("Показать проверенную схему и сведения о тарифе.", _arguments(model_id=MODEL)),
    "prepare": ("Подготовить одноразовый план без передачи референсов; валюта по умолчанию USD, потолок необязателен.",
        _arguments(optional=("source_thread", "ceiling", "currency"),
        operation=dict(enum=["image.generate", "image.edit", "video.generate"]), model_id=MODEL,
        prompt=dict(type="string", minLength=1, maxLength=4000), parameters=dict(type="object", maxProperties=32),
        references=dict(type="array", maxItems=9, items=dict(type="string", minLength=1, maxLength=512)),
        ceiling=dict(type="string", maxLength=21), currency=dict(type="string", pattern=r"^[A-Z]{3}$", maxLength=3),
        source_thread=_arguments(id=dict(type="string", minLength=38, maxLength=38,
                                         pattern=r"^T-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$"),
                                 title=dict(type="string", minLength=1, maxLength=160)))),
    "submit": ("Отправить подтверждённый план. После PRICE_CHANGED нужно новое ручное согласие и актуальный fingerprint из list_jobs.",
               _arguments(optional=("fingerprint",), plan_id=ID,
                          fingerprint=dict(type="string", pattern=r"^[a-f0-9]{64}$", minLength=64, maxLength=64))),
    "status": ("Проверить состояние известного задания.", _arguments(job_id=ID)),
    "list_jobs": ("Локальная очередь. Для плана исходной сессии можно один раз ограниченно ждать ручного решения (wait_ms до 15000). CONFIRMED разрешает явный submit; тайм-аут не разрешает отправку.",
                  dict(type="object", additionalProperties=False, properties={"plan_id": ID, "wait_ms": {
                      "type": "integer", "minimum": 0, "maximum": MAX_REVIEW_WAIT_MS}}, dependentRequired={"wait_ms": ["plan_id"]})),
    "fetch": ("Получить и проверить один результат завершённого задания.", _arguments(job_id=ID)),
    "cancel": ("Запросить отмену известного задания и затем сверить статус.", _arguments(job_id=ID)),
}
VALIDATORS = {name: Draft202012Validator(schema) for name, (_, schema) in TOOLS.items()}
REJECTED = {400: "CHECK_INPUT", 415: "CHECK_INPUT", 422: "CHECK_INPUT", 401: "CHECK_ACCESS", 403: "CHECK_ACCESS", 402: "CHECK_BALANCE"}
GUIDANCE = {
    "UNKNOWN_SUBMISSION": ("XField мог принять запрос; ID не подтверждён.", "Сверьте историю XField вне MCP, не отправляйте снова."),
    "PLAN_EXPIRED": ("Срок плана истёк; запрос не отправлен.", "Подготовьте и подтвердите новый план."),
    "POLICY_CHANGED": ("Настройки изменились; запрос не отправлен.", "Подготовьте и подтвердите новый план."),
    "NOT_SENT": ("Запрос не передан.", "Проверьте подключение и текущие настройки."),
    "CHECK_INPUT": ("XField отклонил параметры.", "Проверьте схему и подготовьте новый план."),
    "STATUS_INPUT_REJECTED": ("Отклонён запрос чтения статуса существующего задания.",
                              "Сверьте request_id и повторите status по тому же job_id после проверки."),
    "CHECK_ACCESS": ("XField отклонил доступ.", "Проверьте права и доступ к модели."),
    "CHECK_BALANCE": ("XField отклонил запрос по лимиту средств.", "Проверьте баланс и резервы вне MCP."),
    "WAIT_TIMEOUT": ("Бюджет текущего цикла опроса исчерпан.", "Продолжите позже по тому же job_id."),
    "RETRY_LATER": ("Временный сбой чтения.", "Повторите чтение после указанной задержки."),
    "POLL_TOO_SOON": ("Между запросами статуса нужно не менее двух секунд.", "Повторите статус после указанной задержки."),
    "POLL_IN_PROGRESS": ("Запрос статуса уже выполняется.", "Повторите status позже по тому же job_id."),
    "REQUEST_NOT_FOUND": ("Ответ 404 не подтверждает отмену.", "Сверьте существование задания по сохранённому ID."),
    "CANCEL_DENIED": ("XField отклонил запрос отмены.", "Проверьте причину и сверяйте исход через status, не повторяйте PUT."),
    "UNEXPECTED_STATUS": ("Ответ XField не подтверждает новый статус.", "Сохраните ID и повторите проверку состояния."),
    "FAILED": ("XField сообщил об ошибке выполнения.", "Проверьте параметры перед подготовкой нового плана."),
}


@dataclass(frozen=True)
class Plan:
    plan_id: str
    model_id: str
    operation: str
    prompt: str
    parameters: dict
    references: tuple
    ceiling: str | None
    currency: str
    expires_at: float
    snapshot: Request
    settings: dict
    amount: str
    map_hash: str
    schema_hash: str
    kind: str
    op_key: str
    generation: int
    policy_revision: int
    account_slots: int
    model_slots: int
    connection_revision: str
    mapping_hash: str
    price: dict
    request_sha256: str
    fingerprint: str = ""
    source_thread: dict | None = None
    previous_amount: str | None = None

    def stamp(self, context, body_hash=None):
        return digest(canonical([self.plan_id, context, self.model_id, self.operation, self.kind,
                                 self.snapshot.method, self.snapshot.origin, self.snapshot.path, body_hash or digest(self.snapshot.body),
                                 self.references, self.parameters, self.settings, self.ceiling, self.currency,
                                 self.amount, self.expires_at, API_REVISION, self.map_hash, self.schema_hash,
                                 self.op_key, self.generation, self.policy_revision, self.account_slots, self.model_slots,
                                 self.connection_revision, self.mapping_hash, self.price, self.previous_amount]))


class Service:
    def __init__(self, adapter, journal, root, now, profile):
        self.adapter, self.journal, self.root, self.now = adapter, journal, root, now
        self.profile = profile
        self.plans, self.grants = {}, {}
        self.dispatching = {}  # Reserve buffer room for a plan that may return to review before any write.
        self.retired = {}  # Bounded local diagnostics, never a snapshot or a grant.
        self.lock = RLock()
        # Only catalog/adapter mutations take this lock. Never wait for it with self.lock held.
        self.catalog_lock = RLock()
        self.review_changed = Condition(self.lock)
        self.review_waiter = False
        self.closed = False
        self.session = ExitStack()
        self.waiting_owner = None

    def stop_review_wait(self):
        with self.review_changed:
            self.closed = True
            self.review_changed.notify_all()

    def close(self):
        with self.lock:
            self.stop_review_wait()
            self.plans.clear()
            self.grants.clear()
            self.dispatching.clear()
            self.retired.clear()
            self.session.close()
            self.journal.close()

    def review_plans(self):
        with self.lock:
            candidates = {pid: plan for pid, plan in self.plans.items() if pid not in self.grants}
            if not candidates:
                return ()
            _, states = self.journal.plan_states(candidates, self.grants)
            return tuple(plan for pid, plan in candidates.items() if states[pid] == "CONSENT_REQUIRED")

    def owner_decision(self, plan_id, fingerprint, approved):
        with self.lock:
            plan = self.plans.get(plan_id)
            if plan is None and (reason := self._retired_state(plan_id)):
                raise Fault(reason)
        if not plan or not (fingerprint == plan.fingerprint == plan.stamp(self.journal.context)):
            raise Fault("PLAN_CHANGED", "Снимок изменился. Подготовьте новый план.")
        if approved and self.adapter.connection and self.adapter.connection.check_ready(paid=True)[1] != plan.connection_revision:
            raise Fault("POLICY_CHANGED", "Подключение изменилось. Подготовьте новый план.")
        with self.review_changed:
            if self.closed:
                raise Fault("SESSION_ENDED")
            if self.plans.get(plan_id) is not plan:
                raise Fault(self._retired_state(plan_id) or "ALREADY_DECIDED", "План уже обработан. Проверьте очередь.")
            if plan_id in self.grants:
                raise Fault("ALREADY_DECIDED", "Решение уже принято. Для отзыва есть отдельное действие.")
            if not approved:
                self.journal.check_refusal(plan)
                self.plans.pop(plan_id)
                self.review_changed.notify_all()
                return
            if not self._remember_consent(plan):
                raise Fault("CONSENT_REVOKED", "Согласие недействительно. Подготовьте новый план.")

    def _remember_consent(self, plan):
        if self.waiting_owner is None:
            self.waiting_owner = self.session.enter_context(self.journal.attempt_lease())
        if not self.journal.confirm_waiting(plan, self.waiting_owner):
            return False
        self.grants[plan.plan_id] = plan.fingerprint
        with self.review_changed:
            self.review_changed.notify_all()
        return True

    def revoke_waiting(self, plan_id):
        revoked = self.journal.revoke_waiting(plan_id)
        with self.review_changed:
            self.review_changed.notify_all()
        return revoked

    def queue_snapshot(self):
        jobs, waiting = self.journal.queue()
        return jobs, self._waiting(waiting)

    def _waiting(self, rows):
        return [ok(WAITING_STATES[row["reason"]], mode=self.mode, plan_id=row["plan_id"], model_id=row["model"],
                   amount=row["amount"], currency=row["currency"], expires_at=row["expires_at"], reason=row["reason"],
                   next_action="Только явный submit в исходной сессии; согласие можно отозвать в окне владельца.")
                for row in rows]

    @property
    def mode(self):
        return "live" if self.adapter.connection else "simulate"

    def call(self, name, args):
        return {**self._call(name, args), "mode": self.mode}

    def _call(self, name, args):
        try:
            bounded_json(args, chars=20_000)
            if name not in VALIDATORS or not VALIDATORS[name].is_valid(args):
                raise Fault("INVALID_INPUT", "Аргументы не соответствуют закрытой схеме инструмента.")
            if name == "prepare" and not segment(args["model_id"]):
                raise Fault("INVALID_INPUT")
            return getattr(self, name)(**args)
        except Fault as exc:
            return exc.result(**{key: args[key] for key in ("job_id", "plan_id") if isinstance(args, dict)
                                and isinstance(args.get(key), str) and re.fullmatch(r"[0-9a-f]{32}", args[key])})
        except (ValueError, TypeError, UnicodeError, RecursionError):
            return Fault("INVALID_INPUT", "Аргументы не прошли проверку.").result()
        except OSError:
            return Fault("LOCAL_IO", "Локальная операция не завершилась.").result()

    def list_models(self, kind):
        with self.catalog_lock:
            self.adapter.refresh_connection()
            return ok("CATALOG", **self.adapter.list_models(kind))

    def describe_model(self, model_id):
        with self.catalog_lock:
            self.adapter.refresh_connection()
            return ok("MODEL", **self.adapter.describe(model_id))

    def _compile(self, model_id, operation, prompt, parameters, references, ceiling, currency):
        inputs = self.root / "inputs"
        return self.adapter.prepare(model_id, operation, prompt, parameters, references,
                                    lambda name: read_reference(inputs, name), ceiling, currency,
                                    read_video_reference=lambda name: read_reference(inputs, name, video=True), quote_details=True)

    def _retired_state(self, plan_id):
        record = self.retired.get(plan_id)
        return record[0] if record and self.now() < record[1] else None

    def _prune_plans(self):
        policy, states = self.journal.plan_states(self.plans, self.grants)
        now = self.now()
        self.retired = {pid: record for pid, record in self.retired.items() if now < record[1]}
        for pid, state in states.items():
            if state != "CONSENT_REQUIRED" and state not in WAITING_STATES.values():
                self.plans.pop(pid)
                self.grants.pop(pid, None)
                self.retired[pid] = state, now + PLAN_TTL
        while len(self.retired) > 64:
            self.retired.pop(next(iter(self.retired)))
        return policy

    def prepare(self, model_id, operation, prompt, parameters, references, ceiling=None, currency=DEFAULT_CURRENCY, source_thread=None):
        if model_id == CHARACTER_SWAP and self.adapter.connection:
            raise video_input_disabled()
        if source_thread is not None:
            label = source_thread["title"].strip()
            if not label or any(category(char)[0] == "C" or category(char) in {"Zl", "Zp"} for char in source_thread["title"]):
                raise Fault("INVALID_INPUT", "Название треда должно быть одной строкой без управляющих символов.")
            source_thread = {"id": source_thread["id"], "title": label}
        with self.catalog_lock:
            with self.lock:
                if self.closed:
                    raise Fault("SESSION_ENDED")
                policy = self._prune_plans()
                if len(self.plans) + len(self.dispatching) >= 16:
                    raise Fault("TOO_MANY_PLANS", "Слишком много неподтверждённых планов.", "Дождитесь истечения срока части планов.")
            connection_rev = self.adapter.refresh_connection(paid=True)
            snap, settings, hashes, amount, map_hash, schema_hash, kind, quote = self._compile(
                model_id, operation, prompt, parameters, references, ceiling, currency)
            mapping = self.adapter.maps[model_id]
            slots = self.adapter.account_slots
            if self.adapter.connection:
                policy.check(operation, money_units(amount), currency)
            normalized = {**settings, "seed": settings.get("seed", "auto")}
            op_key = digest(canonical([self.profile, model_id, operation, prompt, normalized, hashes]))
            body_hash = digest(snap.body)
            with self.lock:
                if self.closed:
                    raise Fault("SESSION_ENDED")
                if self._prune_plans().revision != policy.revision:
                    raise Fault("POLICY_CHANGED", "Настройки изменились. Подготовьте новый план.")
                retained = sum(len(item.snapshot.body) for item in self.plans.values()) + sum(self.dispatching.values())
                if retained + len(snap.body) > PLAN_BYTES:
                    raise Fault("TOO_MANY_PLANS", "Планы занимают весь локальный буфер.")
                generation = self.journal.generation(op_key)
                now = self.now()
                tariff_expiry = quote["expires_at"]
                if now >= tariff_expiry:
                    raise Fault("PRICE_UNAVAILABLE", "Тариф истёк во время подготовки.")
                plan = Plan(uuid4().hex, model_id, operation, prompt, deepcopy(parameters), tuple(references), ceiling,
                            currency, min(now + PLAN_TTL, tariff_expiry), snap, settings, amount, map_hash, schema_hash,
                            kind, op_key, generation, policy.revision, slots, mapping.slots, connection_rev,
                            mapping.request_hash(), quote, body_hash, source_thread=source_thread)
                plan = replace(plan, fingerprint=plan.stamp(self.journal.context, body_hash))
                self.plans[plan.plan_id] = plan
            return ok("PREPARED", plan_id=plan.plan_id, fingerprint=plan.fingerprint, request_sha256=body_hash,
                      operation_key=op_key, schema_sha256=schema_hash, expires_at=plan.expires_at, amount=amount,
                      wait_seconds=policy.wait,
                      currency=currency, ceiling=ceiling, settings={**deepcopy(settings), "seed": normalized["seed"]},
                      price=deepcopy(plan.price), model_id=model_id, operation=operation, reference_count=len(references))

    @staticmethod
    def _price_update(plan):
        return dict(fingerprint=plan.fingerprint, previous_amount=plan.previous_amount, amount=plan.amount,
                    currency=plan.currency, price=deepcopy(plan.price), expires_at=plan.expires_at, ceiling=plan.ceiling)

    def _repriced_result(self, plan):
        return Fault("PRICE_CHANGED", "Тариф изменился, запрос не отправлен.",
                     "Подтвердите новую сумму в Manual, затем явно вызовите submit с новым fingerprint.").result(
                         plan_id=plan.plan_id, **self._price_update(plan))

    def submit(self, plan_id, fingerprint=None):
        with ExitStack() as dispatch:
            with self.catalog_lock:
                job, plan = self._reserve(plan_id, fingerprint, dispatch)
            if job is None:
                return self._repriced_result(plan)
            if plan is None:
                return self._job(job)
            state, request_id, delay = "UNKNOWN_SUBMISSION", None, 0
            sent_possible = quote_changed = False

            @contextmanager
            def post_guard():
                nonlocal sent_possible, quote_changed
                if self.adapter.connection and self.adapter.connection.check_ready(paid=True)[1] != plan.connection_revision:
                    raise Fault("POLICY_CHANGED")
                self.journal.before_post(plan, job["job_id"])
                # Serialize the last quote check and the first write with catalog observations.
                with self.adapter.offers.lock:
                    mapping = self.adapter.maps.get(plan.model_id)
                    if not mapping or mapping.request_hash() != plan.mapping_hash:
                        raise Fault("NOT_SENT")
                    try:
                        quote_changed = self.adapter.offers.fingerprint(plan.model_id, mapping) != plan.map_hash
                    except Fault:
                        quote_changed = True
                    if quote_changed:
                        raise Fault("NOT_SENT")
                    if self.now() >= plan.expires_at:
                        raise Fault("PLAN_EXPIRED")
                    sent_possible = True
                    yield

            try:
                reply = self.adapter.submit(plan.snapshot, job["job_id"], post_guard)
                if reply is None:
                    state = "NOT_SENT"
                elif reply.status in REJECTED:
                    state = REJECTED[reply.status]
                elif reply.status in (200, 202) and isinstance(reply.data, dict) and segment(reply.data.get("request_id")):
                    if self._matches_model(plan.model_id, reply.data):
                        state, request_id, delay = "ACCEPTED", reply.data["request_id"], reply.retry_after
            except (Fault, OSError, ValueError, sqlite3.Error) as exc:
                if not sent_possible:
                    state = exc.code if isinstance(exc, Fault) and exc.code in ("PLAN_EXPIRED", "POLICY_CHANGED") else "NOT_SENT"
                    if quote_changed and (replacement := self._reprice_unsent(plan, job["job_id"])) is not None:
                        return self._repriced_result(replacement)
            try:
                return self._job(self.journal.submitted(job["job_id"], state, request_id, delay))
            except (Fault, sqlite3.Error, OSError):
                return self._job(job, "UNKNOWN_SUBMISSION")

    def _recheck_plan(self, plan):
        """Fresh catalog and exact input recheck. Only price changes can preserve a plan."""
        args = (plan.model_id, plan.operation, plan.prompt, plan.parameters, plan.references, None, plan.currency)
        quote_raced = False
        try:
            revision = self.adapter.refresh_connection(paid=True)
            try:
                compiled = self._compile(*args)
            except CatalogQuoteChanged:
                # Manual saw another offer during compilation. Recheck once from
                # the fresh catalog and original inputs, never from Offers alone.
                quote_raced = True
                revision = self.adapter.refresh_connection(paid=True)
                compiled = self._compile(*args)
            snap, settings, _, amount, quote_hash, schema_hash, kind, quote = compiled
            mapping = self.adapter.maps[plan.model_id]
        except (Fault, OSError, ValueError):
            return False, None
        if (snap != plan.snapshot or digest(snap.body) != plan.request_sha256 or settings != plan.settings
                or schema_hash != plan.schema_hash or kind != plan.kind or mapping.request_hash() != plan.mapping_hash
                or self.adapter.account_slots != plan.account_slots or revision != plan.connection_revision):
            return False, None
        if quote_hash == plan.map_hash:
            # Spelling changes such as 0.100 -> 0.10 don't change a quote, and a
            # fresh GET never extends the original approval's lifetime.
            return not quote_raced and amount == plan.amount and quote["expires_at"] >= plan.price["expires_at"], None
        expiry = min(plan.expires_at, quote["expires_at"])
        return False, replace(plan, amount=amount, map_hash=quote_hash, price=quote, expires_at=expiry,
                              previous_amount=plan.amount)

    def _publish_reprice(self, replacement):
        replacement = replace(replacement, fingerprint=replacement.stamp(self.journal.context))
        self.grants.pop(replacement.plan_id, None)
        self.plans[replacement.plan_id] = replacement
        self.review_changed.notify_all()
        return replacement

    def _finish_dispatch(self, attempt):
        with self.lock:
            self.dispatching.pop(attempt, None)

    def _reprice_unsent(self, plan, job_id):
        # Called only on a quote veto before the first write; never undo an uncertain POST.
        with self.catalog_lock:
            _, replacement = self._recheck_plan(plan)
            if replacement is None:
                return None
            with self.review_changed:
                if self.closed:
                    return None
                try:
                    replacement = replace(replacement, generation=plan.generation + 1)
                    self.journal.release_unsent_for_reprice(plan, replacement, job_id)
                except Fault:
                    return None
                self.dispatching.pop(job_id, None)
                return self._publish_reprice(replacement)

    def _reserve(self, plan_id, fingerprint, dispatch):
        with self.lock:
            if self.closed:
                raise Fault("SESSION_ENDED")
            plan = self.plans.get(plan_id)
            grant = self.grants.get(plan_id)
            state, prior = self.journal.review_state(plan_id, plan, bool(grant))
            if prior is not None:
                return prior, None
            if plan is not None and (fingerprint is not None or plan.previous_amount is not None) and fingerprint != plan.fingerprint:
                if state == "CONSENT_REQUIRED" and fingerprint is None:
                    raise Fault(state)
                raise Fault("PLAN_CHANGED", "Используйте актуальный fingerprint из list_jobs.")
            if state not in WAITING_STATES.values():
                if state == "NOT_PENDING":
                    state = self._retired_state(plan_id) or "UNKNOWN_PLAN"
                raise Fault(state)
        unchanged, replacement = self._recheck_plan(plan)
        intact = grant == plan.stamp(self.journal.context) == plan.fingerprint
        with self.review_changed:
            if self.closed:
                raise Fault("SESSION_ENDED")
            if self.plans.get(plan_id) is not plan or self.grants.get(plan_id) != grant:
                raise Fault("PLAN_CHANGED", "Снимок или согласие изменились. Подготовьте новый план.")
            if not (unchanged and intact):
                state, prior = self.journal.review_state(plan_id, plan, True)
                if prior is not None:
                    return prior, None
                if state not in WAITING_STATES.values():
                    raise Fault(state)
                if replacement is not None and intact:
                    self.journal.clear_consent_for_reprice(plan, replacement, self.waiting_owner)
                    return None, self._publish_reprice(replacement)
                self.journal.revoke_waiting(plan_id)
                self.grants.pop(plan_id, None)
                self.plans.pop(plan_id, None)
                raise Fault("PLAN_CHANGED", "Подтверждение не соответствует текущему снимку.", "Подготовьте и подтвердите новый план.")
            attempt = dispatch.enter_context(self.journal.attempt_lease())
            job, proceed = self.journal.reserve(plan, attempt)
            if isinstance(job, Fault):
                raise job  # The shared waiting reason has already committed.
            self.grants.pop(plan_id, None)
            self.plans.pop(plan_id, None)
            if proceed:
                self.dispatching[attempt] = len(plan.snapshot.body)
                dispatch.callback(self._finish_dispatch, attempt)
            return job, plan if proceed else None

    def _job(self, job, error=None, *, fetching=False, cancelling=False):
        fields = {k: job[k] for k in ("job_id", "plan_id", "request_id") if job[k] is not None}
        fields.update(model_id=job["model"], amount=job["amount"], currency=job["currency"], updated_at=job["updated"], mode=self.mode)
        if job["cancel_disposition"] is not None:
            fields["cancel_disposition"] = job["cancel_disposition"]
            if job["cancel_http"] is not None:
                fields["cancel_http_status"] = job["cancel_http"]
            if cancelling and job["state"] not in TERMINAL:
                if job["cancel_disposition"] == "denied":
                    error = "CANCEL_DENIED"
                else:
                    return ok("CANCEL_REQUESTED", next_action="Сверьте исход через status.", **fields)
        error = error or job["state"]
        if error in GUIDANCE:
            if fetching and error in ("CHECK_INPUT", "REQUEST_NOT_FOUND"):
                message = ("XField не нашёл результат по сохранённому ID." if error == "REQUEST_NOT_FOUND"
                           else "XField отклонил запрос чтения результата.")
                return Fault(error, message, "Сверьте задание через status по тому же job_id.").result(**fields)
            if error in ("POLL_TOO_SOON", "RETRY_LATER", "WAIT_TIMEOUT"):
                fields["retry_at"] = job["fetch_after" if fetching else "next_poll"]
                if fetching:
                    return Fault(error, "Чтение результата временно недоступно.",
                                 "После указанного времени повторите fetch по тому же job_id.").result(**fields)
            return Fault(error, *GUIDANCE[error]).result(**fields)
        return ok(job["state"], **fields)

    def status(self, job_id):
        with self.journal.attempt_lease() as attempt:
            job, code, new_cycle = self.journal.reserve_poll(job_id, attempt)
            if job["poll_owner"] != attempt:
                return self._job(job, code)
            started = None
            blocked = "WAIT_TIMEOUT"

            def before_send():
                nonlocal started, blocked
                wait = self.journal.policy().wait
                current = self.journal.get(job_id)
                stamp = self.now()  # Sample after releasing SQLite, immediately before transport dispatch.
                if (current["poll_owner"] != attempt or current["cycle"] != job["cycle"]
                        or stamp - job["cycle"] >= wait):
                    return False
                if stamp < current["next_poll"]:
                    blocked = "POLL_TOO_SOON"
                    return False
                started = stamp
                return True

            remote = None
            delays = [0]
            try:
                reply = self.adapter.job(job["model"], job["request_id"], "status", before_send=before_send,
                                         on_retry_after=delays.append)
                if reply is None:
                    code = blocked
                elif reply.status in REJECTED:
                    code = REJECTED[reply.status]
                    if code == "CHECK_INPUT":
                        code = "STATUS_INPUT_REJECTED"
                elif reply.status == 404:
                    code = "REQUEST_NOT_FOUND"
                elif reply.status == 429 or 500 <= reply.status <= 599:
                    code = "RETRY_LATER"
                elif isinstance(reply.data, dict) and self._matches(job, reply.data):
                    candidate = reply.data.get("status")
                    if ((reply.status == 202 and candidate in ("IN_QUEUE", "IN_PROGRESS"))
                            or (reply.status == 200 and candidate in ("COMPLETED", "CANCELLED", "FAILED"))):
                        remote = candidate
                    else:
                        code = "UNEXPECTED_STATUS"
                else:
                    code = "UNEXPECTED_STATUS"
            except (OSError, sqlite3.Error):
                code = "RETRY_LATER"
            except Fault as exc:
                self.journal.polled(job, started, retry_after=delays[-1])
                return exc.result(job_id=job_id, request_id=job["request_id"])
            except ValueError:
                code = "UNEXPECTED_STATUS"
            job, code = self.journal.polled(job, started, remote=remote, code=code,
                                           retry_after=delays[-1], new_cycle=new_cycle)
        return self._job(job, code)

    @staticmethod
    def _matches_model(model, response):
        return all(response.get(key, model) == model for key in ("model", "model_id"))

    def _matches(self, job, response):
        return response.get("request_id", job["request_id"]) == job["request_id"] and self._matches_model(job["model"], response)

    def list_jobs(self, plan_id=None, wait_ms=0):
        deadline = time.monotonic() + wait_ms / 1000
        with self.review_changed:
            if plan_id is not None and wait_ms and not self.review_waiter:
                self.review_waiter = True
                try:
                    while not self.closed:
                        plan = self.plans.get(plan_id)
                        state, _ = self.journal.review_state(plan_id, plan, plan_id in self.grants)
                        if state != "CONSENT_REQUIRED" or (remaining := deadline - time.monotonic()) <= 0:
                            break
                        self.review_changed.wait(min(remaining, plan.expires_at - self.now(), 0.5))
                finally:
                    self.review_waiter = False
            if self.closed:
                raise Fault("SESSION_ENDED")
            jobs, waiting, budget, review = self.journal.jobs_snapshot(
                plan_id, self.plans.get(plan_id), plan_id in self.grants)
            local_plan = self.plans.get(plan_id)
            retired = self._retired_state(plan_id)
        account_slots, profile_error = self.adapter.account_slots, None
        if self.adapter.connection:
            try:
                account_slots = self.adapter.connection.contract().slots
            except Fault as exc:
                if exc.code != "UNVERIFIED_PROFILE":
                    raise
                # The journal is still usable for local recovery; cached slots cannot authorize anything.
                account_slots, profile_error = 0, exc.code
        result = ok("JOBS", jobs=[self._job(job) for job in jobs], waiting=self._waiting(waiting), budget=budget,
                    effective_slots=min(budget["slots"], account_slots))
        if profile_error is not None:
            result["profile_error"] = profile_error
        if review is not None:
            state, job = review
            if state == "NOT_PENDING" and retired:
                state = retired
            result["review"] = self._job(job) if job is not None else dict(plan_id=plan_id, state=state)
            if job is None and local_plan is not None and local_plan.previous_amount is not None:
                result["review"].update(self._price_update(local_plan))
        return result

    def recover_observation(self, job_id, request_id):
        # The local owner must establish the link out of band. A status alone does not prove
        # that this was the lost attempt; check the submitted model and ID when returned.
        if not self.adapter.connection or not segment(request_id):
            raise Fault("RECOVERY_UNVERIFIED", "Нет подтверждённой связи ID с этой попыткой.")

        def verify(job, rid, before_send):
            delays = [0]
            try:
                response = self.adapter.job(job["model"], rid, "status", before_send=before_send,
                                            on_retry_after=delays.append)
            except (OSError, ValueError):
                return None, delays[-1]
            if (isinstance(response.data, dict) and self._matches_model(job["model"], response.data)
                    and response.data.get("request_id", rid) == rid):
                candidate = response.data.get("status")
                if ((response.status == 202 and candidate in ("IN_QUEUE", "IN_PROGRESS"))
                        or (response.status == 200 and candidate in ("COMPLETED", "CANCELLED", "FAILED"))):
                    return candidate, delays[-1]
            return None, delays[-1]

        if not self.journal.recover(job_id, request_id, verify):
            raise Fault("RECOVERY_UNVERIFIED", "Сверка не подтвердила ID. Бронь сохранена.")

    def cancel(self, job_id):
        job, proceed = self.journal.request_cancel(job_id, claim=False)
        if proceed:
            disposition, status, delay = "unknown", None, 0
            claimed = False

            def before_send():
                nonlocal claimed
                # No durable attempt until credentials and transport preflight have passed.
                _, claimed = self.journal.request_cancel(job_id, claim=True)
                return claimed

            def on_retry_after(value):
                nonlocal delay
                delay = value
                self.journal.defer_poll(job_id, value)

            try:
                reply = self.adapter.job(job["model"], job["request_id"], "cancel",
                                         before_send=before_send, on_retry_after=on_retry_after)
                if reply is not None:
                    status = reply.status
                    if status in (200, 202, 204) and (reply.data is None or isinstance(reply.data, dict) and self._matches(job, reply.data)):
                        disposition = "accepted"
                    elif 400 <= status <= 499 and status not in (408, 429):
                        disposition = "denied"
            except (OSError, sqlite3.Error, Fault, ValueError) as exc:
                if not claimed:
                    fault = exc if isinstance(exc, Fault) else Fault("NOT_SENT", *GUIDANCE["NOT_SENT"])
                    return fault.result(job_id=job_id, request_id=job["request_id"])
                # After the claim only status establishes whether the job was cancelled.
            job = (self.journal.record_cancel(job_id, disposition, status, delay)
                   if claimed else self.journal.get(job_id))
        return self._job(job, cancelling=True)

    def fetch(self, job_id):
        job = self.journal.get(job_id)
        if job["state"] != "COMPLETED":
            if job["state"] in GUIDANCE:
                return self._job(job)
            raise Fault("NOT_COMPLETED", "Результат ещё не подтверждён.", "Вызовите status для проверки состояния.")
        with self.journal.attempt_lease() as attempt:
            job, code = self.journal.reserve_fetch(job_id, attempt)
            if code:
                if code == "RETRY_LATER" and (prior := self._cached_result(job)) is not None:
                    return ok("FETCHED", job_id=job_id, request_id=job["request_id"], result=prior)
                return self._job(job, code, fetching=True)
            result = None
            retry_after = None
            fault = None
            try:
                result, retry_after = self._fetch_result(
                    job, lambda value: self.journal.defer_fetch(job_id, attempt, value))
            except (OSError, sqlite3.Error):
                retry_after = 0
            except Fault as exc:
                fault = exc
            finally:
                job, code = self.journal.finish_fetch(job_id, attempt, result, retry_after)
        if fault:
            if fault.code in GUIDANCE:
                response = self._job(job, fault.code, fetching=True)
            else:
                response = fault.result(job_id=job_id, request_id=job["request_id"])
            if job["fetch_after"] > self.now():
                response["retry_at"] = job["fetch_after"]
            return response
        if code:
            return self._job(job, code, fetching=True)
        return ok("FETCHED", job_id=job_id, request_id=job["request_id"], result=result)

    def _cached_result(self, job):
        prior = json.loads(job["result"]) if job["result"] else None
        return prior if checked_result(self.root / "outputs", prior) else None

    def _fetch_result(self, job, on_retry_after):
        if (prior := self._cached_result(job)) is not None:
            return prior, None

        def within_cycle():
            wait = self.journal.policy().wait
            return self.now() - job["fetch_cycle"] < wait

        # The same delivery policy applies to the first result and any signed-URL refresh.
        connection = self.adapter.connection
        delivery_profile = connection.contract() if connection else None
        for attempt in range(2):
            try:
                reply = self.adapter.job(job["model"], job["request_id"], "fetch", before_send=within_cycle,
                                         on_retry_after=on_retry_after)
            except ValueError:
                raise Fault("INVALID_RESULT", "XField вернул некорректный JSON результата.",
                            "Сверьте сохранённые ID и повторите fetch по тому же job_id.") from None
            if reply is None:
                raise Fault("WAIT_TIMEOUT")
            data = reply.data
            if reply.status == 429 or 500 <= reply.status <= 599:
                return None, reply.retry_after or 0
            if reply.status != 200:
                raise Fault(REJECTED.get(reply.status, "REQUEST_NOT_FOUND" if reply.status == 404 else "RESULT_UNAVAILABLE"))
            if (not isinstance(data, dict) or not self._matches(job, data)
                    or data.get("request_id") != job["request_id"] or data.get("model") != job["model"]
                    or data.get("status", "COMPLETED") != "COMPLETED"):
                raise Fault("INVALID_RESULT", "Результат не связан с текущим заданием.")
            if job["kind"] == "image":
                items = data.get("images")
                item = items[0] if isinstance(items, list) and len(items) == 1 and "video" not in data else None
            else:
                item = data.get("video") if "images" not in data else None
            if not isinstance(item, dict):
                raise Fault("INVALID_RESULT", "Ответ должен содержать ровно один результат нужного вида.")
            if not within_cycle():
                raise Fault("WAIT_TIMEOUT")
            deadline = time.monotonic() + 120
            download = self.adapter.download(item.get("url"), timeout=120, before_send=within_cycle,
                                             on_retry_after=on_retry_after, delivery_profile=delivery_profile)
            if download is None:
                raise Fault("WAIT_TIMEOUT")
            try:
                if download.status in (401, 403, 410) and attempt == 0:
                    if download.retry_after:
                        return None, download.retry_after
                    # An expired signed URL permits a refresh, not an override of the API cooldown.
                    if self.now() < self.journal.get(job["job_id"])["fetch_after"]:
                        return None, 0
                    continue
                if download.status == 429 or 500 <= download.status <= 599:
                    return None, download.retry_after or 0
                if download.status != 200:
                    raise Fault("RESULT_UNAVAILABLE", "Не удалось получить файл без перенаправления.")
                result = publish_result(self.root / "outputs", download, job["kind"], job["job_id"], deadline)
            finally:
                download.close()
            seed = data.get("seed")
            if type(seed) is int and 0 <= seed < 2**64:
                result["seed"] = seed
            return result, None
