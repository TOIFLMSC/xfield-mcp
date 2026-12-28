"""Reproduce Windows/Tk screenshots and owner actions on disposable synthetic state."""
import argparse
import ctypes
import json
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
from xfield_mcp.gui import OwnerWindow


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
        dialog.refuse.invoke()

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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--screens", type=Path)
    parser.add_argument("--scale", type=float)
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
            verify(root, window, app, transport, args.screens, clock, args.scale)
        finally:
            window.pool.shutdown(cancel_futures=True)
            app.close()
            root.destroy()


if __name__ == "__main__":
    main()
