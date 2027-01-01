"""Native per-process Windows entry point for one-use panel links."""
import os
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from queue import Empty, SimpleQueue
from tkinter import messagebox

import win32api
import win32con
import win32gui


def _menu(title, actions, ready):
    callback = win32con.WM_APP + 1
    taskbar = win32gui.RegisterWindowMessage("TaskbarCreated")
    icon_id = 1
    icon = win32gui.LoadIcon(0, win32con.IDI_APPLICATION)

    def add_icon(hwnd):
        win32gui.Shell_NotifyIcon(win32gui.NIM_ADD, (hwnd, icon_id, win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP,
                                                   callback, icon, title))

    def dispatch(hwnd, msg, wp, lp):
        if msg == taskbar:
            add_icon(hwnd)
        elif msg == win32con.WM_CLOSE:
            win32gui.PostQuitMessage(0)
            return 0
        elif msg == win32con.WM_COMMAND and lp == 0:
            actions.put(wp)
            return 0
        elif msg == callback and lp in (win32con.WM_RBUTTONUP, win32con.WM_LBUTTONUP):
            menu = win32gui.CreatePopupMenu()
            try:
                for identifier, name in ((1, "Открыть панель"), (3, "Завершить сеанс")):
                    win32gui.AppendMenu(menu, win32con.MF_STRING, identifier, name)
                win32gui.SetForegroundWindow(hwnd)
                x, y = win32gui.GetCursorPos()
                win32gui.TrackPopupMenu(menu, win32con.TPM_RIGHTBUTTON, x, y, 0, hwnd, None)
                win32gui.PostMessage(hwnd, win32con.WM_NULL, 0, 0)
            finally:
                win32gui.DestroyMenu(menu)
        return win32gui.DefWindowProc(hwnd, msg, wp, lp)

    instance = win32api.GetModuleHandle(None)
    cls = win32gui.WNDCLASS()
    cls.hInstance = instance
    cls.lpszClassName = "XFieldManualTray"
    cls.lpfnWndProc = dispatch
    hwnd = None
    registered = False
    added = False
    try:
        win32gui.RegisterClass(cls)
        registered = True
        hwnd = win32gui.CreateWindow(cls.lpszClassName, title, 0, 0, 0, 0, 0, 0, 0, instance, None)
        add_icon(hwnd)
        added = True
        ready.put(hwnd)
        win32gui.PumpMessages()
    finally:
        if not added:
            ready.put(None)
        if added:
            try:
                win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (hwnd, icon_id))
            except win32gui.error:
                pass
        if hwnd is not None:
            win32gui.DestroyWindow(hwnd)
        if registered:
            win32gui.UnregisterClass(cls.lpszClassName, instance)


def open_panel(panel, *, parent=None):
    url = panel.open_url()
    try:
        os.startfile(url)
    except OSError:
        panel.discard_open_url(url)
    else:
        return
    # Show the dialog outside the handler so a Tk error cannot chain the URL-bearing exception.
    messagebox.showerror("XField Manual", "Не удалось открыть панель в браузере. Проверьте браузер по умолчанию и повторите попытку.",
                         parent=parent)


def run_tray(panel, stop, run):
    root = tk.Tk()
    root.withdraw()
    title = f"XField Manual · {panel.session}"
    ready, actions = SimpleQueue(), SimpleQueue()

    # Tk's Tcl message pump cannot dispatch a pywin32 Python WNDPROC safely.
    with ThreadPoolExecutor(1, thread_name_prefix="xfield-tray") as worker:
        menu = worker.submit(_menu, title, actions, ready)
        hwnd = ready.get(timeout=5)
        try:
            if hwnd is None:
                menu.result()
                return

            if run is None:
                open_panel(panel, parent=root)

            def check():
                if (run is not None and run.done()) or stop.is_set() or menu.done():
                    root.destroy()
                    return
                root.after(100, check)
                while True:
                    try:
                        choice = actions.get_nowait()
                    except Empty:
                        return
                    if choice == 1:
                        open_panel(panel, parent=root)
                    elif choice == 3:
                        stop.set()
                        return

            root.after(50, check)
            root.mainloop()
        finally:
            if hwnd and win32gui.IsWindow(hwnd):
                win32gui.PostMessage(hwnd, win32con.WM_CANCELMODE, 0, 0)
                win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
            try:
                root.destroy()
            except tk.TclError:
                pass
        menu.result()
