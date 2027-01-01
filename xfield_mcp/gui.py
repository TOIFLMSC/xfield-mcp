"""Owner controls. All network and SQLite work runs off Tk's event loop."""
import base64
import json
import os
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from io import BytesIO
from pathlib import Path
from tkinter import filedialog, font, messagebox, simpledialog, ttk

from PIL import Image, ImageTk

from .common import Fault
from .files import checked_result, pinned, pinned_directory, relative_parts
from .journal import TERMINAL
from .policy import money_units

STATES = {"SUBMITTING": "Начинается отправка", "ACCEPTED": "Принято", "IN_QUEUE": "В очереди",
          "CONFIRMED": "Подтверждён", "WAITING_SLOT": "Ждёт слот", "WAITING_BUDGET": "Ждёт бюджет",
          "IN_PROGRESS": "В работе", "COMPLETED": "Завершено", "CANCELLED": "Отменено", "FAILED": "Ошибка",
          "UNKNOWN_SUBMISSION": "Неизвестен исход", "PLAN_EXPIRED": "Истёк план", "POLICY_CHANGED": "Изменились настройки",
          "NOT_SENT": "Не отправлено", "CHECK_ACCESS": "Нет доступа", "CHECK_BALANCE": "Нет средств", "CHECK_INPUT": "Отклонено"}
SETTINGS = (("create", "Создание изображения"), ("edit", "Правка изображения"), ("video", "Генерация видео"),
            ("daily", "Бюджет на сутки"), ("currency", "Валюта (ISO)"), ("slots", "Задания одновременно (1–4)"),
            ("wait", "Ожидание статуса и выдачи, с"))
SPEND = (("daily", "Дневной бюджет"), ("available", "Доступно локально"), ("fact", "Подтверждено по квитанциям"),
         ("estimate", "Оценка без квитанций"), ("reserved", "Зарезервировано"), ("uncertain", "Исход отправки неизвестен"))


def money(units):
    whole, fraction = divmod(abs(units), 100)
    return f"{'−' if units < 0 else ''}{whole},{fraction:02}"


def local_time(stamp):
    return datetime.fromtimestamp(stamp).strftime("%d.%m.%Y %H:%M:%S")


class Review(tk.Toplevel):
    def __init__(self, parent, plan, policy, budget, now, decide, simulation):
        super().__init__(parent)
        self.title("XField Media · Проверка запроса")
        self.geometry("620x540")
        self.minsize(550, 480)
        self.transient(parent)
        self.plan, self.now, self.decide = plan, now, decide
        self.images = []
        panel = ttk.Frame(self, padding=16)
        panel.pack(expand=True, fill="both")
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(6, weight=1)
        ttk.Label(panel, text="Подтверждение одного запроса", style="Title.TLabel").grid(sticky="w")
        ttk.Label(panel, text=f"{'ИМИТАЦИЯ' if simulation else 'РАБОЧИЙ РЕЖИМ'}  ·  {plan.model_id}",
                  wraplength=510).grid(sticky="w", pady=(4, 8))
        ttk.Label(panel, text=f"Расчёт: {plan.amount} {plan.currency}  ·  Предел: {plan.ceiling} {plan.currency}  ·  1 результат",
                  style="Strong.TLabel", justify="left", wraplength=510).grid(sticky="w")
        self.remainder = ttk.Label(panel, style="Strong.TLabel")
        self.remainder.grid(sticky="w")
        self.blocker = ttk.Label(panel, wraplength=510, style="Strong.TLabel")
        self.blocker.grid(sticky="w", pady=(2, 0))
        ttk.Label(panel, text="Расчётная цена. Списание может отличаться." if not simulation else
                  "Синтетический расчёт. Реального списания нет.", wraplength=510).grid(sticky="w", pady=(4, 8))
        body = ttk.Frame(panel)
        body.grid(sticky="nsew")
        view = tk.Text(body, wrap="word", padx=8, pady=8, borderwidth=1, relief="solid", height=5, takefocus=True)
        scroll = ttk.Scrollbar(body, command=view.yview)
        view.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        view.pack(side="left", expand=True, fill="both")
        self.view = view
        valid = False
        try:
            self._render(view, plan)
            valid = True
        except Exception:
            view.delete("1.0", "end")
            view.insert("end", "Не удалось прочитать точный снимок. Согласие заблокировано.")
        view.configure(state="disabled")
        self.countdown = ttk.Label(panel)
        self.countdown.grid(sticky="w", pady=(8, 4))
        controls = ttk.Frame(panel)
        controls.grid(sticky="ew")
        self.refuse = ttk.Button(controls, text="Отказать", default="active", command=lambda: self.finish(False))
        self.approve = ttk.Button(controls, text="Подтвердить один раз", command=lambda: self.finish(True))
        self.close = ttk.Button(controls, text="Закрыть", command=self.destroy)
        self.valid = valid
        self.budget_recheck = False
        self.protocol("WM_DELETE_WINDOW", lambda: self.finish(False))
        self.bind("<Escape>", lambda _e: self.finish(False))
        self.bind("<Return>", lambda _e: "break")
        self.bind("<KP_Enter>", lambda _e: "break")
        self.grab_set()
        self.update_limits(policy, budget)
        (self.refuse if self.refuse.winfo_manager() else self.close).focus_set()
        self.tick()

    def update_limits(self, policy, budget, *, pending=True):
        message = ""
        self.remainder.configure(text="Локальный остаток: " +
                                 (f"{money(budget['available'])} {budget['currency']}" if budget else "недоступен"))
        if not policy or not budget:
            message = "Не удалось сверить текущие ограничения."
        elif policy.revision != self.plan.policy_revision:
            message = "Настройки изменились. Подготовьте новый план."
        elif not pending:
            message = "План больше не ожидает решения. Проверьте очередь."
        else:
            try:
                amount = money_units(self.plan.amount)
                policy.check(self.plan.operation, amount, self.plan.currency)
                if budget["available"] < amount:
                    self.budget_recheck = True
                    message = "Дневного остатка недостаточно для этого плана."
                elif self.budget_recheck:
                    message = "Остаток восстановился. Откройте план заново для подтверждения."
            except Fault as exc:
                message = exc.message
        self.blocker.configure(text="Согласие недоступно: " + message if message else " ")
        self.blocked = bool(message)
        self.decision_current = pending and policy is not None and policy.revision == self.plan.policy_revision
        self._update_actions()

    def _update_actions(self):
        current = self.decision_current and self.now() < self.plan.expires_at
        self.refuse.state(["!disabled" if current else "disabled"])
        self.approve.state(["!disabled" if current and not self.blocked and self.valid else "disabled"])
        had_decisions = self.refuse.winfo_manager()
        if current and not had_decisions:
            self.refuse.pack(side="right")
            self.approve.pack(side="right", padx=(0, 8))
        elif not current and had_decisions:
            self.refuse.pack_forget()
            self.approve.pack_forget()
        if (not current or self.budget_recheck) and not self.close.winfo_manager():
            self.close.pack(side="right")
        elif current and not self.budget_recheck:
            self.close.pack_forget()
        if not current and had_decisions:
            self.close.focus_set()

    def _render(self, view, plan):
        body = json.loads(plan.snapshot.body)
        if "video_url" in body:
            # The legacy reviewer cannot verify a video reference; do not render or approve it.
            raise ValueError
        refs = body.pop("image_urls", body.pop("image_url", []))
        refs = [refs] if isinstance(refs, str) else refs
        if len(refs) != len(plan.references):
            raise ValueError
        price = plan.price
        unit = "с" if price["unit"] == "second" else "запрос"
        view.insert("end", f"{price['rate']} {plan.currency}/{unit} × {price['quantity']}; округление вверх до сотых.\n"
                           f"Источник: {price['source']}\nСтавка до: {local_time(price['expires_at'])}\n\n"
                           f"{plan.snapshot.method} {plan.snapshot.origin}{plan.snapshot.path}\n"
                           f"Операция: {plan.operation}. Seed: {body.get('seed', 'автоматически')}\n"
                           f"Тело запроса (референсы показаны ниже):\n{json.dumps(body, ensure_ascii=False, indent=2)}\n\n")
        for index, (name, uri) in enumerate(zip(plan.references, refs), 1):
            header, encoded = uri.split(",", 1)
            if header not in ("data:image/png;base64", "data:image/jpeg;base64", "data:image/webp;base64"):
                raise ValueError
            raw = base64.b64decode(encoded, validate=True)
            with Image.open(BytesIO(raw)) as image:
                w, h = image.size
                image.thumbnail((180, 108))
                thumbnail = ImageTk.PhotoImage(image, master=self)
            self.images.append(thumbnail)
            view.insert("end", f"{index}. {name}  ·  {w} × {h}  ·  {len(raw):,} байт\n")
            view.image_create("end", image=thumbnail)
            view.insert("end", "\n\n")

    def tick(self):
        seconds = max(0, int(self.plan.expires_at - self.now()))
        self.countdown.configure(text=f"До {local_time(self.plan.expires_at)}  ·  осталось {seconds} с"
                                      if seconds else "Срок снимка истёк")
        self._update_actions()
        self.after(500, self.tick)

    def finish(self, approved):
        current = self.decision_current and self.now() < self.plan.expires_at
        if approved and (not current or not self.valid or self.blocked):
            return "break"
        self.destroy()
        if current:
            self.decide(approved)
        return "break"


class OwnerWindow:
    def __init__(self, root, app):
        self.root, self.app = root, app
        self.simulation = app.adapter.connection is None
        self.pool = ThreadPoolExecutor(2, thread_name_prefix="xfield-owner")
        self.tasks = []
        self.updating = self.busy = False
        self.queue_revision = 0
        self.dialog = None
        self.entries, self.rows = {}, {}
        self.policy = None
        root.title("XField Media · Диспетчер")
        root.geometry("920x600")
        root.minsize(760, 525)
        for name in ("TkDefaultFont", "TkTextFont", "TkHeadingFont"):
            font.nametofont(name).configure(family="Segoe UI", size=10)
        style = ttk.Style(root)
        style.configure("Title.TLabel", font=("Segoe UI", 15, "bold"))
        style.configure("Strong.TLabel", font=("Segoe UI", 10, "bold"))
        style.configure("Treeview", rowheight=max(24, font.nametofont("TkDefaultFont").metrics("linespace") + 8))
        outer = ttk.Frame(root, padding=16)
        outer.pack(expand=True, fill="both")
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(2, weight=1)
        heading = ttk.Frame(outer)
        heading.grid(row=0, sticky="ew")
        ttk.Label(heading, text="XField Media", style="Title.TLabel").pack(side="left")
        self.pause = ttk.Button(heading, text="Пауза отправки", command=self.toggle_pause)
        self.pause.pack(side="right")
        self.header = ttk.Label(outer, text="Читаем локальный журнал…", wraplength=700)
        self.header.grid(row=1, sticky="ew", pady=(4, 12))
        self.tabs = ttk.Notebook(outer)
        self.tabs.grid(row=2, sticky="nsew")
        self.tabs.enable_traversal()
        queue = ttk.Frame(self.tabs, padding=12)
        self.tabs.add(queue, text="Задания", underline=0)
        self._jobs(queue)
        self.spending = ttk.Frame(self.tabs, padding=12)
        self.tabs.add(self.spending, text="Расходы", underline=0)
        self.spend_labels = {}
        for index, (key, label) in enumerate(SPEND):
            ttk.Label(self.spending, text=label).grid(row=index, column=0, sticky="w", padx=(0, 24), pady=4)
            self.spend_labels[key] = ttk.Label(self.spending, text="—", style="Strong.TLabel")
            self.spend_labels[key].grid(row=index, column=1, sticky="w")
        self.spend_day = ttk.Label(self.spending, wraplength=610)
        self.spend_day.grid(row=len(SPEND), columnspan=2, sticky="w", pady=12)
        self.charge_by_id_button = ttk.Button(self.spending, text="Сверить по ID задания…", command=self.charge_by_id)
        self.charge_by_id_button.grid(row=len(SPEND) + 1, columnspan=2, sticky="w")
        settings = ttk.Frame(self.tabs, padding=12)
        self.tabs.add(settings, text="Настройки", underline=0)
        self._settings(settings)
        self.notice = ttk.Label(outer, text="Готово", wraplength=700)
        self.notice.grid(row=3, sticky="ew", pady=(8, 0))
        root.report_callback_exception = lambda *_: self.notice.configure(text="Действие в окне не завершилось.")
        self.refresh()
        root.after(50, self.pump)

    def _jobs(self, parent):
        filters = ttk.Frame(parent)
        filters.pack(fill="x", pady=(0, 8))
        self.filter = tk.StringVar(value="Все")
        for label in ("Все", "Очередь", "История", "Результаты"):
            ttk.Radiobutton(filters, text=label, value=label, variable=self.filter, command=self.render_jobs).pack(side="left", padx=(0, 12))
        layout = ttk.Frame(parent)
        layout.pack(expand=True, fill="both")
        layout.columnconfigure((0, 1), weight=1, uniform="jobs")
        layout.rowconfigure(0, weight=1)
        listing, inspect = ttk.Frame(layout), ttk.Frame(layout, padding=(12, 0, 0, 0))
        listing.grid(row=0, column=0, sticky="nsew")
        inspect.grid(row=0, column=1, sticky="nsew")
        self.table = ttk.Treeview(listing, columns=("state", "model", "amount"), show="headings", selectmode="browse")
        for field, title, width in (("state", "Состояние", 145), ("model", "Модель", 165), ("amount", "Расчёт", 105)):
            self.table.heading(field, text=title)
            self.table.column(field, width=width, minwidth=72, stretch=False,
                              anchor="e" if field == "amount" else "w")
        scroll = ttk.Scrollbar(listing, command=self.table.yview)
        self.table.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.table.pack(side="left", expand=True, fill="both")
        self.table.bind("<<TreeviewSelect>>", lambda _e: self.inspect())
        self.table.bind("<Double-1>", lambda _e: self.review())
        self.table.bind("<Configure>", self.resize_table)
        inspect.columnconfigure(0, weight=1)
        inspect.rowconfigure(1, weight=1)
        ttk.Label(inspect, text="Подробности", style="Strong.TLabel").grid(row=0, sticky="w")
        body = ttk.Frame(inspect)
        body.grid(row=1, sticky="nsew", pady=(4, 8))
        self.details = tk.Text(body, width=1, height=1, wrap="word", padx=6, pady=6, state="disabled")
        details_scroll = ttk.Scrollbar(body, command=self.details.yview)
        self.details.configure(yscrollcommand=details_scroll.set)
        details_scroll.pack(side="right", fill="y")
        self.details.pack(expand=True, fill="both")
        actions = ttk.Frame(inspect)
        actions.grid(row=2, sticky="ew")
        actions.columnconfigure((0, 1), weight=1)
        self.actions = {}
        for name, text in (("review", "Проверить план"), ("status", "Статус"),
                           ("cancel", "Отменить…"), ("fetch", "Скачать"),
                           ("open", "Открыть файл"), ("folder", "Папка выдачи"),
                           ("charge", "Сверить сумму"), ("recover", "Привязать ID"), ("revoke", "Отозвать согласие")):
            command = {"review": self.review, "charge": self.charge, "recover": self.recover, "revoke": self.revoke}.get(name)
            self.actions[name] = ttk.Button(actions, text=text, command=command or (lambda name=name: self.job_action(name)))
        self.inspect()

    def _settings(self, parent):
        form, link = ttk.Frame(parent), ttk.LabelFrame(parent, text="Подключение", padding=12)
        form.pack(side="left", fill="both", expand=True)
        link.pack(side="right", fill="both", expand=True, padx=(16, 0))
        for index, (key, title) in enumerate(SETTINGS):
            ttk.Label(form, text=title).grid(row=index, column=0, sticky="w")
            entry = self.entries[key] = ttk.Entry(form, width=13)
            entry.grid(row=index, column=1, sticky="w", padx=(12, 0), pady=1)
        self.allow = tk.BooleanVar()
        ttk.Checkbutton(form, text="Разрешить новые отправки", variable=self.allow).grid(columnspan=2, sticky="w", pady=(4, 2))
        row = ttk.Frame(form)
        row.grid(columnspan=2, sticky="w", pady=(2, 0))
        self.save = ttk.Button(row, text="Сохранить", command=self.save_policy)
        self.save.pack(side="left", padx=(0, 8))
        ttk.Button(row, text="Загрузить текущие", command=lambda: self.defer(self.app.journal.policy, self.load_policy)).pack(side="left")
        ttk.Label(link, text=("ИМИТАЦИЯ\nСеть и ключ недоступны." if self.simulation else
                              "РАБОЧИЙ РЕЖИМ\nКлюч хранит Windows для текущего пользователя."),
                  justify="left", wraplength=260).pack(anchor="w", pady=(0, 8))
        if not self.simulation:
            ttk.Button(link, text="Сохранить новый ключ…", command=lambda: self.change_connection("key")).pack(anchor="w", pady=4)
            ttk.Button(link, text="Загрузить проверенный профиль…", command=lambda: self.change_connection("profile")).pack(anchor="w", pady=4)
        self.connection_state = ttk.Label(link, wraplength=260, justify="left")
        self.connection_state.pack(anchor="w", pady=(8, 0))
        ttk.Label(link, text="Суммы: 0,26 или 0.26. Ноль отключает операцию. Правки из другого окна требуют перезагрузки формы.",
                  wraplength=260, justify="left").pack(anchor="w", pady=(12, 0))

    def defer(self, task, done=None, *, notice=False):
        self.tasks.append((self.pool.submit(task), done, notice))

    def pump(self):
        for item in self.tasks[:]:
            future, done, notice = item
            if not future.done():
                continue
            self.tasks.remove(item)
            try:
                result = future.result()
                if done:
                    done(result)
            except (Fault, ValueError, OSError) as exc:
                if notice:
                    self.busy = False
                self.notice.configure(text=exc.message if isinstance(exc, Fault) else "Локальное действие не завершилось.")
            except Exception:
                self.busy = False
                self.notice.configure(text="Действие прервано. Сверьте состояние задания.")
        self.root.after(50, self.pump)

    def refresh(self):
        if not self.updating:
            self.updating = True
            revision = self.queue_revision

            def show(result):
                self.updating = False
                if revision == self.queue_revision:
                    self.show_snapshot(result)

            self.defer(self.snapshot, show)
        self.root.after(1000, self.refresh)

    def snapshot(self):
        try:
            policy, budget = self.app.journal.policy_and_budget()
            limit, connection_state = self.app.adapter.account_slots, "Локальная имитация"
            connection = self.app.adapter.connection
            if connection:
                limit = 0
                try:
                    limit = connection.contract().slots
                    connection.check_ready(paid=True)
                    connection_state = "Профиль и ключ готовы. Живой доступ здесь не проверяется."
                except Fault as exc:
                    connection_state = exc.message
            plans = self.app.review_plans()
            jobs, waiting = self.app.queue_snapshot()
            rows = {row["job_id"]: dict(row) for row in jobs}
            submitted = {row["plan_id"] for row in jobs}
            rows.update({plan.plan_id: plan for plan in plans if plan.plan_id not in submitted})
            rows.update({row["plan_id"]: row for row in waiting})
            return policy, budget, limit, rows, connection_state
        except Fault as exc:
            return exc

    def show_snapshot(self, result):
        if isinstance(result, Fault):
            self.header.configure(text=result.message)
            self.latest_policy = self.budget = None
            if self.dialog and self.dialog.winfo_exists():
                self.dialog.update_limits(None, None)
            return
        policy, budget, limit, rows, connection_state = result
        self.budget, self.latest_policy, self.rows = budget, policy, rows
        if self.dialog and self.dialog.winfo_exists():
            plan = self.dialog.plan
            self.dialog.update_limits(policy, budget, pending=rows.get(plan.plan_id) is plan)
        self.connection_state.configure(text=connection_state)
        if self.policy is None:
            self.load_policy(policy)
        else:
            self.save.configure(text="Сохранить" if self.policy.revision == policy.revision else "Версия изменилась: загрузите")
        status = "Пауза" if policy.paused else "Отправка разрешена" if policy.enabled else "Отправка выключена"
        self.header.configure(text=f"{'ИМИТАЦИЯ' if self.simulation else 'РАБОЧИЙ РЕЖИМ'}   ·   {status}   ·   "
                                   f"{'Дефицит' if budget['available'] < 0 else 'Остаток'} {money(budget['available'])} {budget['currency']}   ·   "
                                   f"Занято {budget['active']}/{min(limit, policy.slots)} · Предел {policy.slots}, аккаунт {limit}")
        self.pause.configure(text="Снять паузу" if policy.paused else "Пауза отправки")
        for key, widget in self.spend_labels.items():
            widget.configure(text=f"{money(budget[key])} {budget['currency']}")
        self.spend_day.configure(text=f"{budget['day']} · сутки по местному времени Windows. "
                                      "Открытые резервы переносятся. Это локальный остаток, не баланс XField.")
        self.render_jobs()

    def resize_table(self, event):
        fixed = self.table.column("state", "width") + self.table.column("amount", "width")
        self.table.column("model", width=max(72, event.width - fixed - 4))
        self.render_jobs()

    def render_jobs(self):
        selected = self.table.selection()
        wanted = []
        for identifier, row in self.rows.items():
            plan = not isinstance(row, dict)
            finished = not plan and row["state"] in TERMINAL
            category = self.filter.get()
            if ((category == "Очередь" and finished) or (category == "История" and not finished)
                    or (category == "Результаты" and (plan or row["state"] != "COMPLETED"))):
                continue
            values = (("На проверке", row.model_id, row.amount + " " + row.currency) if plan else
                      (STATES.get(row["state"], row["state"]), row.get("model", row.get("model_id")),
                       row["amount"] + " " + row["currency"]))
            label = values[1]
            measure = font.nametofont("TkDefaultFont").measure
            limit = max(32, self.table.column("model", "width") - 16)
            if measure(label) > limit:
                while label and measure(label + "…") > limit:
                    label = label[:-1]
                values = values[0], label + "…", values[2]
            wanted.append(identifier)
            if self.table.exists(identifier):
                self.table.item(identifier, values=values)
            else:
                self.table.insert("", "end", iid=identifier, values=values)
            self.table.move(identifier, "", len(wanted) - 1)
        for identifier in set(self.table.get_children()) - set(wanted):
            self.table.delete(identifier)
        if selected and selected[0] in wanted:
            self.table.selection_set(selected[0])
        self.inspect()

    def selected(self):
        selection = self.table.selection()
        return self.rows.get(selection[0]) if selection else None

    def inspect(self):
        row = self.selected()
        allowed = set()
        if row is None:
            text = "Выберите задание или план в списке." if self.table.get_children() else "В этом разделе пока ничего нет."
        elif not isinstance(row, dict):
            text = f"План ждёт проверки\n{row.model_id}\n{row.amount} {row.currency} · до {local_time(row.expires_at)}"
            allowed = {"review"}
        elif "job_id" not in row:
            reason = {"NO_SLOT": "Последний submit: нет свободного слота.",
                      "BUDGET_LIMIT": "Последний submit: недостаточно дневного остатка."}.get(row["reason"], "Согласие получено.")
            text = (f"{STATES[row['state']]}\n{row['model_id']}\nПлан: {row['plan_id']}\n"
                    f"{row['amount']} {row['currency']} · до {local_time(row['expires_at'])}\n"
                    f"{reason}\nОтправку запускает только явный submit в исходной сессии.")
            allowed = {"revoke"}
        else:
            text = (f"{STATES.get(row['state'], row['state'])}\n{row['model']}\n"
                    f"Задание: {row['job_id']}\nXField ID: {row['request_id'] or 'не подтверждён'}")
            if row["cancel_disposition"]:
                text += "\nЗапрос отмены зарегистрирован. Итог даёт статус."
            if row["state"] == "COMPLETED":
                allowed = {"fetch", "charge"}
                if row["result"]:
                    meta = json.loads(row["result"])
                    text += f"\n{meta['name']}\n{meta['size']:,} байт · {meta['mime']}"
                    allowed.update(("open", "folder"))
            elif row["request_id"] and row["state"] not in TERMINAL:
                allowed = {"status"}
                if not row["cancel_disposition"] and not row["read_only"]:
                    allowed.add("cancel")
            elif row["state"] == "UNKNOWN_SUBMISSION":
                if self.app.adapter.connection:
                    allowed = {"recover"}
                text += "\nНе отправляйте снова. Сверьте историю XField."
        if self.details.get("1.0", "end-1c") != text:
            self.details.configure(state="normal")
            self.details.delete("1.0", "end")
            self.details.insert("1.0", text)
            self.details.configure(state="disabled")
        index = 0
        for key, button in self.actions.items():
            if key in allowed:
                button.grid(row=index // 2, column=index % 2, sticky="ew", padx=(0, 4), pady=(0, 4))
                button.state(["disabled" if self.busy else "!disabled"])
                index += 1
            else:
                button.grid_remove()
                button.state(["disabled"])

    def review(self):
        plan = self.selected()
        if plan is None or isinstance(plan, dict) or self.dialog and self.dialog.winfo_exists() or self.busy:
            return

        def decide(approved):
            self.dialog = None
            def done(_):
                self.queue_revision += 1  # Ignore snapshots started before this acknowledged action.
                if approved:
                    self.rows[plan.plan_id] = dict(plan_id=plan.plan_id, model_id=plan.model_id, amount=plan.amount,
                                                   currency=plan.currency, expires_at=plan.expires_at,
                                                   state="CONFIRMED", reason="EXPLICIT_SUBMIT")
                else:
                    self.rows.pop(plan.plan_id, None)
                self.render_jobs()
                self.notice.configure(text="Разрешён один submit этого плана. Запрос ещё не отправлен."
                                           if approved else "План отклонён. Запрос не отправлен.")

            self.defer(lambda: self.app.owner_decision(plan.plan_id, plan.fingerprint, approved),
                       done)

        self.dialog = Review(self.root, plan, self.latest_policy, self.budget, self.app.now, decide, self.simulation)

    def revoke(self):
        row = self.selected()
        if not isinstance(row, dict) or "job_id" in row or self.busy:
            return
        if messagebox.askyesno("Отзыв согласия", "Отозвать согласие на этот план во всех окнах?", default="no", parent=self.root):
            def done(revoked):
                self.queue_revision += 1
                self.rows.pop(row["plan_id"], None)
                self.render_jobs()
                self.notice.configure(text="Согласие отозвано." if revoked else "План уже не ожидает отправки. Сверьте очередь.")

            self.defer(lambda: self.app.revoke_waiting(row["plan_id"]), done)

    def job_action(self, action):
        row = self.selected()
        if not isinstance(row, dict) or self.busy:
            return
        if action == "cancel" and not messagebox.askyesno("Запрос отмены", "Отправить один запрос отмены? Итог нужно сверить через статус.",
                                                          default="no", parent=self.root):
            return
        self.busy = True
        self.inspect()

        def run():
            if action in ("open", "folder"):
                root = self.app.root / "outputs"
                meta = json.loads(self.app.journal.get(row["job_id"])["result"])
                parts = relative_parts(meta["name"])
                if len(parts) != 1:
                    raise Fault("INVALID_RESULT", "Недопустимое имя результата.")
                path = root / parts[0]
                with pinned_directory(root), pinned(path):
                    if not checked_result(root, meta):
                        raise Fault("INVALID_RESULT", "Файл изменён. Сначала повторно получите результат.")
                    if action == "open":
                        os.startfile(path)
                    else:
                        os.startfile(root)
                return {"state": "Открыто"}
            return self.app.call(action, {"job_id": row["job_id"]})

        self.defer(run, self.done_action, notice=True)

    def done_action(self, result):
        self.busy = False
        self.inspect()
        self.notice.configure(text=result.get("message") or STATES.get(result["state"], result["state"]))

    def charge(self):
        row = self.selected()
        if isinstance(row, dict) and row.get("state") == "COMPLETED":
            self.enter_charge(row)

    def charge_by_id(self):
        identifier = simpledialog.askstring("Найти завершённое задание",
                                            "Введите локальный ID из поля «Задание» в подробностях или job_id из MCP.\n"
                                            "Это не XField ID. Поиск включает задания вне недавней истории.", parent=self.root)
        if identifier and identifier.strip():
            self.defer(lambda: self.app.journal.get(identifier.strip()), self.enter_charge)

    def enter_charge(self, row):
        if row["state"] != "COMPLETED":
            self.notice.configure(text="Сверка доступна только для завершённого задания.")
            return
        text = simpledialog.askstring("Сверка списания",
                                      f"Задание: {row['job_id']}\nXField ID: {row['request_id']}\n"
                                      f"Введите подтверждённую по квитанции сумму ({row['currency']}).", parent=self.root)
        if text is not None:
            self.defer(lambda: self.app.journal.record_charge(row["job_id"], money_units(text), row["currency"]),
                       lambda _: self.notice.configure(text="Подтверждённая сумма заменила оценку."))

    def recover(self):
        row = self.selected()
        if not isinstance(row, dict) or row["state"] != "UNKNOWN_SUBMISSION":
            return
        text = simpledialog.askstring("Привязка запроса", "Только после сверки точной попытки и модели в истории XField.\n"
                                     "Введите найденный ID. При сомнении оставьте бронь и закройте окно.", parent=self.root)
        if text and messagebox.askyesno("Привязка запроса", "Вы проверили соответствие сохранённой попытке этого задания?",
                                        default="no", parent=self.root):
            self.defer(lambda: self.app.recover_observation(row["job_id"], text.strip()),
                       lambda _: self.notice.configure(text="ID сохранён. Доступно только чтение."))

    def load_policy(self, policy):
        self.policy = policy
        for key, entry in self.entries.items():
            value = getattr(policy, key)
            entry.delete(0, "end")
            entry.insert(0, money(value) if key in ("create", "edit", "video", "daily") else str(value))
        self.allow.set(policy.enabled)

    def save_policy(self):
        if self.policy is None:
            return
        fields = {key: entry.get().strip() for key, entry in self.entries.items()}
        try:
            for key in ("create", "edit", "video", "daily"):
                fields[key] = money_units(fields[key])
            for key in ("slots", "wait"):
                fields[key] = int(fields[key])
            fields["currency"] = fields["currency"].upper()
            proposed = replace(self.policy, enabled=self.allow.get(), **fields)
            proposed.validate()
        except (Fault, ValueError) as exc:
            self.notice.configure(text=exc.message if isinstance(exc, Fault) else "Введите целые значения слотов и времени.")
            return
        self.defer(lambda: self.app.journal.save_policy(proposed), self.saved)

    def saved(self, policy):
        self.load_policy(policy)
        self.notice.configure(text="Настройки сохранены для всех открытых экземпляров.")

    def toggle_pause(self):
        policy = getattr(self, "latest_policy", None)
        if policy:
            proposed = replace(policy, paused=not policy.paused)
            self.defer(lambda: self.app.journal.save_policy(proposed),
                       lambda saved: self.notice.configure(text="Новые отправки на паузе." if saved.paused else "Пауза снята. Старые согласия недействительны."))

    def change_connection(self, kind):
        if self.policy is None:
            return
        connection = self.app.adapter.connection
        revision = self.policy.revision
        if kind == "key":
            value = simpledialog.askstring("Ключ XField", "Введите выделенный ключ. Отправка останется выключена.", show="•", parent=self.root)
            write = lambda: connection.save_key(value)
        else:
            value = filedialog.askopenfilename(parent=self.root, title="Проверенная карта аккаунта XField", filetypes=[("JSON", "*.json")])
            write = lambda: connection.import_contract(Path(value))
        if value:
            def apply():
                self.app.journal.update_connection(revision, write)
                return self.app.journal.policy()
            self.defer(apply, self.saved)
