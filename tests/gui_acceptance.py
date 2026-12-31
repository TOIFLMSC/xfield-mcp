"""Reproduce Windows/Tk screenshots and owner actions on disposable synthetic state."""
import argparse
import ctypes
import json
import subprocess
import sys
import tempfile
import time
import tkinter as tk
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import win32con
import win32gui
import win32ui
from PIL import Image, ImageDraw

from xfield_mcp import simulation
from xfield_mcp.gui import OwnerWindow, Review


def capture(widget, path):
    widget.update()
    hwnd = win32gui.GetAncestor(widget.winfo_id(), win32con.GA_ROOT)
    x, y, right, bottom = win32gui.GetWindowRect(hwnd)
    width, height = right - x, bottom - y
    desktop = win32gui.GetWindowDC(hwnd)
    source = win32ui.CreateDCFromHandle(desktop)
    target = source.CreateCompatibleDC()
    bitmap = win32ui.CreateBitmap()
    bitmap.CreateCompatibleBitmap(source, width, height)
    old = target.SelectObject(bitmap)
    try:
        if not ctypes.windll.user32.PrintWindow(ctypes.c_void_p(hwnd), ctypes.c_void_p(target.GetSafeHdc()), 2):
            raise RuntimeError("PrintWindow failed")
        frame = Image.frombuffer("RGB", (width, height), bitmap.GetBitmapBits(True), "raw", "BGRX", 0, 1)
        if max(high - low for low, high in frame.getextrema()) < 32:
            raise RuntimeError("PrintWindow returned a blank window")
        frame.save(path)
    finally:
        target.SelectObject(old)
        win32gui.DeleteObject(bitmap.GetHandle())
        target.DeleteDC()
        win32gui.ReleaseDC(hwnd, desktop)


def verify(root, window, app, transport, outputs, clock, scale):
    def wait(predicate):
        deadline = time.monotonic() + 8
        while not predicate():
            root.update()
            if time.monotonic() >= deadline:
                raise AssertionError("Tk action did not finish")
            time.sleep(0.015)
        root.update()

    def shot(name, widget=root):
        if outputs:
            widget.update_idletasks()
            hwnd = win32gui.GetAncestor(widget.winfo_id(), win32con.GA_ROOT)
            win32gui.RedrawWindow(hwnd, None, None, win32con.RDW_INVALIDATE | win32con.RDW_ALLCHILDREN | win32con.RDW_UPDATENOW)
            capture(widget, outputs / f"xfield-r2-{name}.png")

    def fully_visible(widget):
        root.update()
        assert widget.winfo_viewable(), str(widget)
        bounds = (widget.winfo_rootx(), widget.winfo_rooty(),
                  widget.winfo_rootx() + widget.winfo_width(), widget.winfo_rooty() + widget.winfo_height())
        assert widget.winfo_width() >= widget.winfo_reqwidth(), (str(widget), bounds)
        assert widget.winfo_height() >= widget.winfo_reqheight(), (str(widget), bounds)
        parent = widget.master
        while parent is not None:
            x, y = parent.winfo_rootx(), parent.winfo_rooty()
            assert x <= bounds[0] and bounds[2] <= x + parent.winfo_width(), (str(widget), str(parent), bounds)
            assert y <= bounds[1] and bounds[3] <= y + parent.winfo_height(), (str(widget), str(parent), bounds)
            parent = None if isinstance(parent, tk.Toplevel) else parent.master

    def select(identifier):
        wait(lambda: window.table.exists(identifier))
        window.table.selection_set(identifier)
        window.table.focus(identifier)
        root.update()

    def call(name, **args):
        return app.call(name, args)

    def plan(prompt, *, video=False):
        return call("prepare", model_id="wan-3.0-prime-uncensored" if video else "krea2-gonzalomo-v4-snapshot",
                    operation="video.generate" if video else "image.generate", prompt=prompt,
                    references=["синий.png", "тёплый.png"] if video else [], ceiling="0.26", currency="USD",
                    parameters={"duration": 7, "audio": False} if video else {})

    wait(lambda: window.policy is not None)
    assert "Отправка выключена" in window.header.cget("text")
    shot("first-run")
    initial = plan("Первый запуск")
    select(initial["plan_id"])
    assert call("submit", plan_id=initial["plan_id"])["state"] == "CONSENT_REQUIRED"
    window.actions["review"].invoke()
    window.dialog.refuse.invoke()
    wait(lambda: initial["plan_id"] not in app.plans)
    assert transport.count("POST") == 0

    window.tabs.select(2)
    for key, value in dict(create="0,26", edit="1.00", video="0,50", daily="2.50", slots="3", currency="USD").items():
        window.entries[key].delete(0, "end")
        window.entries[key].insert(0, value)
    window.allow.set(True)
    window.save.invoke()
    wait(lambda: window.policy.enabled and "Занято 0/3" in window.header.cget("text"))
    assert app.journal.policy().daily == 250 and app.journal.policy().create == 26
    assert window.entries["daily"].get() == "2,50"
    fully_visible(window.save)
    shot("settings")
    window.entries["daily"].delete(0, "end")
    window.entries["daily"].insert(0, "2,501")
    window.save.invoke()
    assert "точностью до сотых" in window.notice.cget("text")
    fully_visible(window.notice)
    shot("settings-error")
    window.load_policy(app.journal.policy())
    window.tabs.select(0)

    refused = plan("Отказ через Escape")
    select(refused["plan_id"])
    window.actions["review"].invoke()
    dialog = window.dialog
    dialog.refuse.focus_force()
    root.update()
    dialog.refuse.event_generate("<Return>")
    root.update()
    assert not app.grants and dialog.winfo_exists()
    dialog.refuse.event_generate("<Escape>")
    wait(lambda: refused["plan_id"] not in app.plans)
    assert call("submit", plan_id=refused["plan_id"])["state"] == "UNKNOWN_PLAN"

    for name, accent, bg in (("синий.png", "#f9cc7b", "#243c72"), ("тёплый.png", "#c1f2d1", "#855669")):
        image = Image.new("RGB", (360, 216), bg)
        draw = ImageDraw.Draw(image)
        draw.ellipse((44, 14, 212, 182), fill=accent)
        draw.rectangle((214, 94, 334, 191), fill="#eceddb")
        image.save(app.root / "inputs" / name)
    text = "Синтетическая проверка: плавное движение камеры, сохранение цвета и порядка референсов. " * 5
    reviewed = plan(text, video=True)
    select(reviewed["plan_id"])
    window.actions["review"].invoke()
    dialog = window.dialog
    assert dialog.valid and len(dialog.images) == 2 and text in dialog.view.get("1.0", "end")
    shot("confirmation", dialog)
    dialog.view.see("end")
    shot("references", dialog)
    dialog.approve.invoke()
    wait(lambda: "Запрос ещё не отправлен" in window.notice.cget("text"))
    fully_visible(window.notice)
    assert reviewed["plan_id"] in app.grants
    shot("consent-granted")
    assert transport.count("POST") == 0
    job = call("submit", plan_id=reviewed["plan_id"])
    assert job["state"] == "ACCEPTED" and transport.count("POST") == 1
    jid = job["job_id"]
    select(jid)
    for target in ("IN_QUEUE", "IN_PROGRESS", "COMPLETED"):
        clock[0] += 2
        window.actions["status"].invoke()
        wait(lambda: not window.busy and window.rows[jid]["state"] == target)
        assert window.table.selection() == (jid,)
        if target == "IN_PROGRESS":
            fully_visible(window.actions["cancel"])
            shot("dispatcher")
    window.actions["fetch"].invoke()
    wait(lambda: not window.busy and window.rows[jid]["result"] is not None)
    result = json.loads(window.rows[jid]["result"])
    with patch("xfield_mcp.gui.os.startfile") as open_file:
        window.actions["open"].invoke()
        wait(lambda: not window.busy)
        open_file.assert_called_once_with(app.root / "outputs" / result["name"])
    window.filter.set("Результаты")
    window.render_jobs()
    shot("result")
    root.geometry("760x525")
    for action in ("fetch", "open", "folder", "charge"):
        fully_visible(window.actions[action])
    fully_visible(window.notice)
    x, _, width, _ = window.table.bbox(jid, "amount")
    assert x + width <= window.table.winfo_width(), "Calculation column is clipped at minimum size"
    assert window.details.dlineinfo("1.0"), "Inspector has no visible text at minimum size"
    window.details.see("end-1c")
    root.update()
    assert window.details.dlineinfo("end-1c"), "Inspector cannot scroll to the end"
    window.details.yview_moveto(0)
    shot("result-minimum")
    root.geometry("920x600")
    window.tabs.select(1)
    wait(lambda: "0,26" in window.spend_labels["estimate"].cget("text"))
    shot("spending")

    window.filter.set("Все")
    window.tabs.select(0)
    other, _, consent = simulation.open_session(app.root, now=lambda: clock[0])
    try:
        changed = plan("Правка политики в другом экземпляре")
        select(changed["plan_id"])
        window.actions["review"].invoke()
        dialog = window.dialog
        other.journal.save_policy(replace(other.journal.policy(), daily=52))
        wait(lambda: dialog.approve.instate(["disabled"]))
        assert "Настройки изменились" in dialog.blocker.cget("text")
        assert "0,26 USD" in dialog.remainder.cget("text")
        shot("confirmation-policy-changed", dialog)
        assert dialog.refuse.instate(["disabled"])
        dialog.close.invoke()

        blocked = plan("Проверка исчерпания бюджета", video=True)
        concurrent = other.call("prepare", dict(operation="image.generate", model_id="krea2-gonzalomo-v4-snapshot",
                                prompt="Другой экземпляр занимает остаток", parameters={}, references=[],
                                ceiling="0.26", currency="USD"))
        select(blocked["plan_id"])
        window.actions["review"].invoke()
        dialog = window.dialog
        wait(lambda: "0,26 USD" in dialog.remainder.cget("text"))
        assert dialog.approve.instate(["!disabled"])
        consent.review(concurrent["plan_id"], lambda _: True)
        assert other.call("submit", {"plan_id": concurrent["plan_id"]})["state"] == "ACCEPTED"
        wait(lambda: dialog.approve.instate(["disabled"]))
        assert "остатка недостаточно" in dialog.blocker.cget("text")
        assert "0,16 USD" in dialog.remainder.cget("text")
        shot("confirmation-budget-limit", dialog)
        assert dialog.refuse.instate(["!disabled"])
        dialog.refuse.invoke()

        other.journal.save_policy(replace(other.journal.policy(), slots=1, daily=100))
        second_root = tk.Toplevel(root)
        second = OwnerWindow(second_root, other)
        try:
            wait(lambda: "Занято 1/1" in window.header.cget("text") and second.policy is not None)
            queued = plan("Согласие ждёт явной отправки")
            pid = queued["plan_id"]
            select(pid)
            window.actions["review"].invoke()
            window.dialog.approve.invoke()
            wait(lambda: window.table.item(pid, "values")[0] == "Подтверждён")
            assert "План ждёт проверки" not in window.details.get("1.0", "end")
            fully_visible(window.actions["revoke"])
            shot("confirmed")

            assert call("submit", plan_id=pid)["state"] == "NO_SLOT"
            wait(lambda: all(item.table.exists(pid) and item.table.item(pid, "values")[0] == "Ждёт слот"
                             for item in (window, second)))
            second.table.selection_set(pid)
            wait(lambda: "нет свободного слота" in second.details.get("1.0", "end"))
            fully_visible(second.actions["revoke"])
            shot("waiting-slot", second_root)
            with patch("xfield_mcp.gui.messagebox.askyesno", return_value=True):
                second.actions["revoke"].invoke()
            wait(lambda: "Согласие отозвано" in second.notice.cget("text")
                 and not any(item.table.exists(pid) for item in (window, second)))
            assert call("submit", plan_id=pid)["state"] == "CONSENT_REVOKED"
        finally:
            second.pool.shutdown(cancel_futures=True)
            second_root.destroy()
    finally:
        other.close()
    window.pause.invoke()
    wait(lambda: "Пауза" in window.header.cget("text"))
    assert app.journal.policy().paused
    assert transport.count("POST") == 2
    print(f"Tk {root.tk.call('info', 'patchlevel')}, scale={float(root.tk.call('tk', 'scaling')):.2f}: "
          "settings, refusal, explicit submit, status, fetch, two windows with shared wait and revoke, policy and budget changes, pause; POST=2")


def verify_old_charge(root, window, app, transport, outputs, clock):
    app.journal.save_policy(replace(app.journal.policy(), enabled=True, daily=300, create=10, currency="USD", slots=1))
    job_ids = []
    for index in range(21):
        plan = app.call("prepare", dict(model_id="krea2-gonzalomo-v4-snapshot", operation="image.generate",
                        prompt=f"Синтетическая сверка {index + 1}", parameters={}, references=[], ceiling="0.10", currency="USD"))
        app.owner_decision(plan["plan_id"], plan["fingerprint"], True)
        jid = app.call("submit", {"plan_id": plan["plan_id"]})["job_id"]
        for state in ("IN_QUEUE", "IN_PROGRESS", "COMPLETED"):
            clock[0] += 2
            assert app.call("status", {"job_id": jid})["state"] == state
        job_ids.append(jid)

    def wait(predicate):
        deadline = time.monotonic() + 8
        while not predicate():
            root.update()
            assert time.monotonic() < deadline, "Tk spending view did not finish"
            time.sleep(0.015)
        root.update()

    first = job_ids[0]
    wait(lambda: window.spend_labels["estimate"].cget("text") == "2,10 USD")
    assert not window.table.exists(first)
    window.tabs.select(1)

    def reconcile(amount):
        with patch("xfield_mcp.gui.simpledialog.askstring", side_effect=[first, amount]) as ask:
            window.charge_by_id_button.invoke()
            wait(lambda: ask.call_count == 2)
            assert app.journal.get(first)["request_id"] in ask.call_args.args[1]
            wait(lambda: not window.tasks)

    reconcile("0,07")
    wait(lambda: window.spend_labels["fact"].cget("text") == "0,07 USD")
    assert window.spend_labels["estimate"].cget("text") == "2,00 USD"
    assert window.spend_labels["available"].cget("text") == "0,93 USD"
    reconcile("0,07")
    reconcile("0,08")
    assert "уже записанному факту" in window.notice.cget("text")
    restarted, _, _ = simulation.open_session(app.root, now=lambda: clock[0])
    try:
        assert restarted.journal.get(first)["charged_units"] == 7
        assert restarted.journal.budget()["available"] == 93
    finally:
        restarted.close()
    assert transport.count("POST") == 21
    if outputs:
        capture(root, outputs / "xfield-fd03-spending-by-id.png")
    print("Tk: Расходы → Сверить по ID задания…; первая из 21 вне истории, оценка 2,10 → 2,00 USD, факт 0,07 USD, остаток 0,93 USD; повтор, конфликт и повторное открытие журнала проверены.")


def verify_review_validity(root, app, transport, clock):
    policy = app.journal.save_policy(replace(app.journal.policy(), enabled=True, daily=10, create=10, currency="USD", slots=1))
    other, _, _ = simulation.open_session(app.root, now=lambda: clock[0])
    try:
        def open_review(prompt):
            reply = app.call("prepare", dict(model_id="krea2-gonzalomo-v4-snapshot", operation="image.generate",
                             prompt=prompt, parameters={}, references=[], ceiling="0.10", currency="USD"))
            plan = app.plans[reply["plan_id"]]
            current, budget = app.journal.policy_and_budget()
            decisions = []
            dialog = Review(root, plan, current, budget, lambda: clock[0], decisions.append, True)
            root.update()
            return dialog, decisions

        stale, decisions = open_review("Настройки меняются в другом окне")
        other.journal.save_policy(replace(policy, daily=20))
        stale.update_limits(*app.journal.policy_and_budget())
        assert stale.approve.instate(["disabled"]) and stale.refuse.instate(["disabled"])
        stale.refuse.invoke()
        assert stale.winfo_exists() and decisions == []
        stale.close.invoke()
        assert not stale.winfo_exists() and decisions == []

        current, decisions = open_review("Доступен отказ при нуле")
        revised, budget = app.journal.policy_and_budget()
        current.update_limits(revised, budget | {"available": 0})
        assert current.approve.instate(["disabled"]) and current.refuse.instate(["!disabled"])
        current.refuse.invoke()
        assert not current.winfo_exists() and decisions == [False]
        assert transport.count("POST") == 0
    finally:
        other.close()
    print("Tk: устаревший план закрывается без решения; действующий отказ при нуле доступен; POST=0")


def verify_review_race(root, window, app, transport, clock, scenario):
    app.journal.save_policy(replace(app.journal.policy(), enabled=True, daily=10, create=10, currency="USD", slots=1))
    args = dict(model_id="krea2-gonzalomo-v4-snapshot", operation="image.generate", prompt="Tk review race",
                parameters={}, references=[], ceiling="0.10", currency="USD")
    plan = app.call("prepare", args)
    pid = plan["plan_id"]

    def refresh():
        window.queue_revision += 1  # A pending periodic snapshot must not replace this newer read.
        window.show_snapshot(window.snapshot())
        root.update()

    def open_review():
        refresh()
        window.table.selection_set(pid)
        window.review()
        dialog = window.dialog
        assert dialog.winfo_exists() and dialog.approve.instate(["!disabled"])
        return dialog

    dialog = open_review()
    if scenario == "stale":
        child = """
from tests import offline_acceptance
import json, sys
from pathlib import Path
from xfield_mcp import simulation
app, _, consent = simulation.open_session(Path(sys.argv[1]), now=lambda: float(sys.argv[2]))
try:
    plan = app.call('prepare', json.loads(sys.argv[3]))
    assert consent.review(plan['plan_id'], lambda _: True)
    assert app.call('submit', {'plan_id': plan['plan_id']})['state'] == 'ACCEPTED'
finally:
    app.close()
"""
        result = subprocess.run([sys.executable, "-B", "-S", "-X", "utf8", "-c", child,
                                 str(app.root), str(clock[0]), json.dumps(args)], capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stderr
        assert app.call("list_jobs", {"plan_id": pid})["review"]["state"] == "STALE_PLAN"
        refresh()
        assert dialog.approve.instate(["disabled"]) and dialog.refuse.instate(["disabled"])
        assert dialog.close.winfo_manager() and not dialog.refuse.winfo_manager()
        dialog.close.invoke()
        assert not dialog.winfo_exists() and transport.count("POST") == 1
    else:
        other, _, consent = simulation.open_session(app.root, now=lambda: clock[0])
        try:
            reserve = other.call("prepare", args | {"prompt": "Another operation spends the budget"})
            assert consent.review(reserve["plan_id"], lambda _: True)
            job = other.call("submit", {"plan_id": reserve["plan_id"]})
            assert job["state"] == "ACCEPTED"
            refresh()
            assert window.budget["available"] == 0
            assert dialog.approve.instate(["disabled"]) and dialog.refuse.instate(["!disabled"])
            assert other.call("cancel", {"job_id": job["job_id"]})["state"] == "CANCEL_REQUESTED"
            assert other.call("status", {"job_id": job["job_id"]})["state"] == "CANCELLED"
            refresh()
            assert window.budget["available"] == 10
            assert dialog.approve.instate(["disabled"]) and dialog.refuse.instate(["!disabled"])
            dialog.close.invoke()
            assert pid in app.plans
            opened = open_review()
            opened.refuse.invoke()
            deadline = time.monotonic() + 8
            while pid in app.plans and time.monotonic() < deadline:
                root.update()
                time.sleep(0.015)
            assert pid not in app.plans and transport.count("POST") == 1
        finally:
            other.close()
    print(f"Tk review: {scenario} OK, POST=1 (только конкурирующее задание)")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--screens", type=Path)
    parser.add_argument("--scale", type=float)
    parser.add_argument("--old-charge", action="store_true")
    parser.add_argument("--review-validity", action="store_true")
    parser.add_argument("--review-race", choices=("stale", "budget"))
    args = parser.parse_args()
    if args.screens:
        args.screens.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="xfield-gui-test-") as folder:
        path = Path(folder)
        simulation.initialize(path)
        clock = [time.time()]
        app, transport, _ = simulation.open_session(path, now=lambda: clock[0])
        root = tk.Tk()
        if args.scale:
            root.tk.call("tk", "scaling", args.scale)
        window = OwnerWindow(root, app)
        try:
            if args.old_charge:
                verify_old_charge(root, window, app, transport, args.screens, clock)
            elif args.review_validity:
                verify_review_validity(root, app, transport, clock)
            elif args.review_race:
                verify_review_race(root, window, app, transport, clock, args.review_race)
            else:
                verify(root, window, app, transport, args.screens, clock, args.scale)
        finally:
            window.pool.shutdown(cancel_futures=True)
            app.close()
            root.destroy()


if __name__ == "__main__":
    main()
