"""Visible feedback for the interactive Windows shortcut."""
import ctypes
from ctypes import wintypes
from queue import Empty, SimpleQueue
import sys
from threading import Thread
from time import monotonic


TITLE = 'Alpha Quant 工作台'
PAGE_TITLES = ('Alpha Execution · 本机工作台', 'Alpha Execution · 本机实盘工作台',
               'Alpha Execution · 本机模拟工作台', 'Alpha Execution · 量化工作台')


def page_in_foreground():
    # Used only to dismiss the opening notice. Workspace identity and owner access are
    # checked by the protected launcher before the browser ever receives the local URL.
    user = ctypes.windll.user32
    user.GetForegroundWindow.restype = wintypes.HWND
    hwnd = user.GetForegroundWindow()
    if not hwnd:
        return False
    title = ctypes.create_unicode_buffer(512)
    user.GetWindowTextW(wintypes.HWND(hwnd),title,len(title))
    return any(title.value == name or title.value.startswith(tuple(name+sep for sep in (' - ',' — ',' – ')))
               for name in PAGE_TITLES)


def _attempt(open_workbench):
    try:
        open_workbench()
    except Exception as error:
        # An OS error can carry the authenticated URL as its filename.
        detail = str(error) if isinstance(error,(ValueError,PermissionError)) else ''
        if detail and '#access=' not in detail:
            return detail[:260]
        return '未能打开工作台。请检查默认浏览器后重试。'
    return None


def _without_window(open_workbench):
    error = _attempt(open_workbench)
    if error:
        ctypes.windll.user32.MessageBoxW(None,error,TITLE,0x10)
    return int(error is not None)


def open_with_feedback(open_workbench, *, foreground=page_in_foreground, progress=None):
    try:
        import tkinter as tk
        from tkinter import ttk
    except ImportError:
        return _without_window(open_workbench)

    try:
        root = tk.Tk()
    except tk.TclError:
        return _without_window(open_workbench)
    root.title(TITLE)
    root.resizable(False,False)
    panel = ttk.Frame(root,padding=(24,18))
    panel.pack(fill='both',expand=True)
    message = ttk.Label(panel,text='正在打开工作台…',wraplength=330)
    message.pack(anchor='w')
    bar = ttk.Progressbar(panel,mode='indeterminate',length=290)
    bar.pack(fill='x',pady=(12,0))
    retry = ttk.Button(panel,text='重新打开')
    replies = SimpleQueue()
    handed_off = None
    result = 1

    def open_checked():
        replies.put(_attempt(open_workbench))

    def start():
        nonlocal handed_off
        handed_off = None
        retry.pack_forget()
        message.configure(text='正在核对本机工作台，完成后会打开浏览器…')
        bar.pack(fill='x',pady=(12,0))
        bar.configure(value=0)
        Thread(target=open_checked,name='workspace-open',daemon=True).start()

    def offer_retry(note):
        bar.pack_forget()
        message.configure(text=note)
        retry.pack(anchor='e',pady=(12,0))

    def update():
        nonlocal handed_off,result,update_timer
        update_timer = root.after(125,update)
        if bar.winfo_manager():
            bar.step(7)
        if progress is not None:
            try:
                message.configure(text=progress.get_nowait())
            except Empty:
                pass
            else:
                return
        try:
            error = replies.get_nowait()
        except Empty:
            pass
        else:
            if error is not None:
                offer_retry(error)
            else:
                handed_off = monotonic()
                message.configure(text='正在打开浏览器中的工作台…')
        if handed_off is not None:
            if foreground():
                result = 0
                root.destroy()
                return
            if monotonic()-handed_off >= 5 and not retry.winfo_manager():
                offer_retry('工作台已就绪。如果浏览器没有出现在前台，可以重新打开。')

    def cancel_timers(event):
        if event.widget is root:
            root.after_cancel(start_timer)
            root.after_cancel(update_timer)

    retry.configure(command=start)
    root.tk.call('tk::PlaceWindow',str(root),'pointer')
    root.deiconify()
    root.lift()
    start_timer = root.after(30,start)
    update_timer = root.after(125,update)
    root.bind('<Destroy>',cancel_timers,add='+')
    root.mainloop()
    return result


def main():
    if len(sys.argv) != 4:
        ctypes.windll.user32.MessageBoxW(None,'请从开始菜单打开已登记的工作台。',TITLE,0x10)
        return 1
    manifest,workspace,port = sys.argv[1:]
    progress = SimpleQueue()

    def open_registered():
        from .windows_manual import open_dashboard
        return open_dashboard(manifest,workspace=workspace,port=port,on_status=progress.put)

    return open_with_feedback(open_registered,progress=progress)


if __name__ == '__main__':
    raise SystemExit(main())
