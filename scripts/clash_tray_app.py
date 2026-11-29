"""F8 Windows 桌面 GUI / 托盘常驻主程序（tkinter/ttk + Win32 原生系统托盘，零新增依赖）。

启动方式：双击 clash-tray.cmd（使用 pythonw.exe 无黑框启动）。
- 关闭窗口自动最小化到系统托盘；托盘右键“退出”彻底退出。
- 后台每 60 秒仅静默刷新本机 Windows 状态；打开窗口或手动点击“刷新双端”时经 SSH 查 OpenClash。
- 写操作（部署/回滚 Windows）按需通过 UAC 提权执行，托盘主进程保持普通权限。
"""

import ctypes
import os
import queue
import sys
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, ttk

os.environ.setdefault("PYTHONUTF8", "1")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

try:
    import explain as explain_mod
    import platform_overview
    from tray_controller import POLL_INTERVAL_SECONDS, TrayController, tray_status_summary
    from win_tray import Win32TrayIcon
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import explain as explain_mod
    import platform_overview
    from tray_controller import POLL_INTERVAL_SECONDS, TrayController, tray_status_summary
    from win_tray import Win32TrayIcon


def _enable_dpi_awareness():
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


class ClashTrayApp:
    def __init__(self, controller=None):
        _enable_dpi_awareness()
        self.controller = controller or TrayController()
        self._ui_queue = queue.Queue()
        self._running = True
        self._drain_after_id = None
        self._poll_after_id = None

        self.root = tk.Tk()
        self.root.title("Clash Platform Control — 本地控制面板")
        self.root.geometry("760x540")
        self.root.minsize(680, 480)
        self.root.protocol("WM_DELETE_WINDOW", self.hide_window)

        self._build_ui()
        self._setup_tray()
        self._drain_after_id = self.root.after(100, self._drain_queue)
        self.root.after(200, self.action_refresh_all)
        self._poll_after_id = self.root.after(POLL_INTERVAL_SECONDS * 1000, self._periodic_windows_poll)

    def _build_ui(self):
        outer = ttk.Frame(self.root, padding=12)
        outer.pack(fill=tk.BOTH, expand=True)

        # 顶部栏
        header = ttk.Frame(outer)
        header.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(header, text="Clash 个人网络部署控制面板", font=("Microsoft YaHei UI", 12, "bold")).pack(side=tk.LEFT)
        self.autostart_var = tk.BooleanVar(value=self.controller.get_autostart())
        self.autostart_check = ttk.Checkbutton(
            header, text="开机自启", variable=self.autostart_var, command=self._toggle_autostart
        )
        self.autostart_check.pack(side=tk.RIGHT, padx=(8, 0))
        ttk.Button(header, text="刷新双端状态", command=self.action_refresh_all).pack(side=tk.RIGHT)

        # 双端状态卡片
        cards = ttk.Frame(outer)
        cards.pack(fill=tk.X, pady=(0, 8))
        cards.columnconfigure(0, weight=1)
        cards.columnconfigure(1, weight=1)

        win_box = ttk.LabelFrame(cards, text="Windows · Clash Verge Rev", padding=8)
        win_box.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        self.win_status_var = tk.StringVar(value="状态：正在检测...")
        self.win_detail_var = tk.StringVar(value="端口 / 节点 / 规则 / DNS 护栏")
        self.win_drift_var = tk.StringVar(value="同步状态：待检测")
        ttk.Label(win_box, textvariable=self.win_status_var, font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w")
        ttk.Label(win_box, textvariable=self.win_detail_var).pack(anchor="w", pady=(2, 0))
        ttk.Label(win_box, textvariable=self.win_drift_var).pack(anchor="w", pady=(2, 0))

        oc_box = ttk.LabelFrame(cards, text="OpenClash · iStoreOS 旁路由", padding=8)
        oc_box.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
        self.oc_status_var = tk.StringVar(value="状态：待查询")
        self.oc_detail_var = tk.StringVar(value="点击“刷新双端状态”经 SSH 查询")
        self.oc_drift_var = tk.StringVar(value="同步状态：待检测")
        ttk.Label(oc_box, textvariable=self.oc_status_var, font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w")
        ttk.Label(oc_box, textvariable=self.oc_detail_var).pack(anchor="w", pady=(2, 0))
        ttk.Label(oc_box, textvariable=self.oc_drift_var).pack(anchor="w", pady=(2, 0))

        # 操作按钮区
        actions = ttk.LabelFrame(outer, text="快捷操作（Windows 写操作按需弹出 UAC）", padding=8)
        actions.pack(fill=tk.X, pady=(0, 8))
        ttk.Button(actions, text="部署 Windows (UAC)", command=lambda: self._launch_win("deploy")).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(actions, text="部署 OpenClash", command=lambda: self._launch_oc("deploy")).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(actions, text="双端一键验收", command=self.action_verify_all).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(actions, text="回滚 Windows...", command=lambda: self._open_rollback_dialog("windows")).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(actions, text="回滚 OpenClash...", command=lambda: self._open_rollback_dialog("openclash")).pack(side=tk.LEFT)

        # F1 分流诊断区
        explain_box = ttk.LabelFrame(outer, text="分流诊断（输入域名或 IP）", padding=8)
        explain_box.pack(fill=tk.X, pady=(0, 8))
        self.explain_entry = ttk.Entry(explain_box)
        self.explain_entry.insert(0, "chatgpt.com")
        self.explain_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        self.explain_entry.bind("<Return>", lambda _e: self.action_explain())
        self.live_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(explain_box, text="实时节点 (--live)", variable=self.live_var).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(explain_box, text="诊断分流", command=self.action_explain).pack(side=tk.LEFT)

        # 日志与结果输出区
        log_frame = ttk.LabelFrame(outer, text="输出与诊断日志", padding=6)
        log_frame.pack(fill=tk.BOTH, expand=True)
        self.log_text = tk.Text(log_frame, height=11, wrap="word", font=("Consolas", 9))
        scroll = ttk.Scrollbar(log_frame, orient=tk.VERTICAL, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scroll.set)
        self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)

        # 底部状态栏
        footer = ttk.Frame(outer)
        footer.pack(fill=tk.X, pady=(6, 0))
        self.footer_var = tk.StringVar(value="托盘常驻中 · 每 60 秒静默刷新本机 Windows 状态 · 关闭窗口将最小化到托盘")
        ttk.Label(footer, textvariable=self.footer_var).pack(side=tk.LEFT)
        ttk.Button(footer, text="退出程序", command=self.quit_app).pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Button(footer, text="清空日志", command=self._clear_log).pack(side=tk.RIGHT)

    def _setup_tray(self):
        menu = [
            ("显示控制面板", lambda: self._post(self.show_window)),
            ("刷新双端状态", lambda: self._post(self.action_refresh_all)),
            ("双端一键验收", lambda: self._post(self.action_verify_all)),
            None,
            ("退出", lambda: self._post(self.quit_app)),
        ]
        self.tray = Win32TrayIcon(
            "Clash Platform Control",
            menu,
            on_double_click=lambda: self._post(self.show_window),
        )
        self.tray.start()

    def _post(self, fn):
        self._ui_queue.put(fn)

    def _drain_queue(self):
        while True:
            try:
                fn = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception as exc:
                self._append_log("界面回调异常：%s" % exc)
        if self._running:
            self._drain_after_id = self.root.after(100, self._drain_queue)

    def _append_log(self, text):
        ts = datetime.now().strftime("%H:%M:%S")
        self.log_text.insert(tk.END, "[%s] %s\n" % (ts, text))
        self.log_text.see(tk.END)

    def _clear_log(self):
        self.log_text.delete("1.0", tk.END)

    def _run_bg(self, label, work_fn, on_done):
        def worker():
            try:
                result = work_fn()
                self._post(lambda: on_done(result, None))
            except Exception as exc:
                self._post(lambda: on_done(None, exc))

        self._append_log("开始：%s..." % label)
        threading.Thread(target=worker, daemon=True).start()

    def _apply_overview(self, overview):
        platforms = overview.get("platforms") or {}
        win = platforms.get("windows") or {}
        if win.get("reachable"):
            cfg = (win.get("status") or {}).get("config") or {}
            dns_ok = (win.get("status") or {}).get("dns_guard_ok")
            drift = win.get("drift") or {}
            self.win_status_var.set("状态：%s" % ("正常" if win.get("ok") else "需关注"))
            self.win_detail_var.set(
                "端口 %s | 节点 %s | 规则 %s | DNS 护栏 %s"
                % (cfg.get("mixed_port"), cfg.get("proxies"), cfg.get("rules"), "OK" if dns_ok else "未就绪")
            )
            self.win_drift_var.set(
                "同步：%s" % ("已同步" if drift.get("in_sync") else "；".join(drift.get("reasons") or ["有漂移"]))
            )
        else:
            self.win_status_var.set("状态：读取失败")
            self.win_detail_var.set(str(win.get("error") or ""))
            self.win_drift_var.set("同步：未知")

        oc = platforms.get("openclash")
        if oc is not None:
            if oc.get("reachable"):
                st = oc.get("status") or {}
                drift = oc.get("drift") or {}
                self.oc_status_var.set("状态：%s" % ("正常" if oc.get("ok") else "异常"))
                self.oc_detail_var.set(
                    "端口监听 %s | %s" % ("是" if st.get("port_open") else "否", st.get("config_path"))
                )
                self.oc_drift_var.set(
                    "同步：%s" % ("已同步" if drift.get("in_sync") else "；".join(drift.get("reasons") or ["有漂移"]))
                )
            else:
                self.oc_status_var.set("状态：不可达（可能未在家中局域网）")
                self.oc_detail_var.set(str(oc.get("error") or "SSH 不可达")[:70])
                self.oc_drift_var.set("同步：未检测")

        state, tooltip = tray_status_summary(overview)
        self.tray.update(state=state, tooltip=tooltip)
        self.footer_var.set("上次刷新：%s · 每 60 秒静默刷新本机 Windows 状态" % datetime.now().strftime("%H:%M:%S"))

    def action_refresh_all(self):
        def done(overview, err):
            if err:
                self._append_log("刷新失败：%s" % err)
                return
            self._apply_overview(overview)
            self._append_log(platform_overview.render_overview(overview))

        self._run_bg("刷新双端状态", self.controller.refresh_all, done)

    def _periodic_windows_poll(self):
        if not self._running:
            return

        def worker():
            try:
                overview = self.controller.refresh_windows()
                self._post(lambda: self._apply_overview(overview))
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True).start()
        self._poll_after_id = self.root.after(POLL_INTERVAL_SECONDS * 1000, self._periodic_windows_poll)

    def action_verify_all(self):
        def done(result, err):
            if err:
                self._append_log("验收失败：%s" % err)
                return
            overall = "通过" if result.get("passed") else "未完全通过"
            self._append_log("双端验收结果：%s" % overall)
            for name, item in (result.get("platforms") or {}).items():
                status = "通过" if item.get("passed") else "失败（%s）" % (item.get("error") or "详见报告")
                self._append_log("  - %s：%s" % (name, status))

        self._run_bg("执行双端验收", lambda: self.controller.run_verify("all"), done)

    def action_explain(self):
        target = self.explain_entry.get().strip()
        live = bool(self.live_var.get())
        if not target:
            messagebox.showwarning("分流诊断", "请输入要诊断的域名或 IP")
            return

        def done(result, err):
            if err:
                self._append_log("诊断失败：%s" % err)
                return
            self._append_log(explain_mod.render_explain(result))

        self._run_bg("诊断 %s" % target, lambda: self.controller.run_explain(target, live=live), done)

    def _launch_win(self, action, backup_dir=None):
        try:
            self.controller.launch_elevated_windows(action, backup_dir=backup_dir)
            self._append_log("已请求 UAC 管理员窗口执行 Windows %s" % action)
        except Exception as exc:
            messagebox.showerror("提权启动失败", str(exc))

    def _launch_oc(self, action, backup_dir=None):
        try:
            self.controller.launch_openclash_terminal(action, backup_dir=backup_dir)
            self._append_log("已在独立终端启动 OpenClash %s" % action)
        except Exception as exc:
            messagebox.showerror("启动失败", str(exc))

    def _open_rollback_dialog(self, platform):
        items = self.controller.list_recent_backups(platform, limit=5)
        if not items:
            messagebox.showinfo("回滚备份", "未找到 %s 平台的可回滚备份。" % platform)
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("选择 %s 回滚备份" % platform)
        dialog.geometry("560x240")
        dialog.transient(self.root)
        dialog.grab_set()

        ttk.Label(dialog, text="选择要恢复的历史备份（默认选中最新）：", padding=8).pack(anchor="w")
        listbox = tk.Listbox(dialog, height=6, font=("Consolas", 9))
        for item in items:
            tag = " [最新]" if item.get("latest") else ""
            listbox.insert(tk.END, "%s%s | %s" % (item["created"], tag, item["summary"]))
        listbox.selection_set(0)
        listbox.pack(fill=tk.BOTH, expand=True, padx=8)

        def confirm():
            sel = listbox.curselection()
            if not sel:
                return
            chosen = items[sel[0]]["path"]
            dialog.destroy()
            if platform == "windows":
                self._launch_win("rollback", backup_dir=chosen)
            else:
                self._launch_oc("rollback", backup_dir=chosen)

        btns = ttk.Frame(dialog, padding=8)
        btns.pack(fill=tk.X)
        ttk.Button(btns, text="执行回滚", command=confirm).pack(side=tk.RIGHT)
        ttk.Button(btns, text="取消", command=dialog.destroy).pack(side=tk.RIGHT, padx=(0, 6))

    def _toggle_autostart(self):
        desired = bool(self.autostart_var.get())
        self.autostart_check.configure(state=tk.DISABLED)

        def worker():
            try:
                self.controller.set_autostart(desired)
                actual = self.controller.get_autostart()
                self._post(lambda: self._on_autostart_done(desired, actual, None))
            except Exception as exc:
                self._post(lambda err=exc: self._on_autostart_done(desired, None, err))

        threading.Thread(target=worker, daemon=True).start()

    def _on_autostart_done(self, desired, actual, err):
        self.autostart_check.configure(state=tk.NORMAL)
        if err is not None:
            self.autostart_var.set(not desired)
            messagebox.showerror("开机自启设置失败", str(err))
            return
        self.autostart_var.set(bool(actual))
        self._append_log("开机自启已%s" % ("开启" if actual else "关闭"))

    def show_window(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def hide_window(self):
        self.root.withdraw()

    def quit_app(self):
        if not self._running:
            return
        self._running = False
        for after_id in (self._drain_after_id, self._poll_after_id):
            if after_id:
                try:
                    self.root.after_cancel(after_id)
                except Exception:
                    pass
        self.tray.stop()
        try:
            self.root.quit()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass

    def run(self):
        self.root.mainloop()


def main():
    app = ClashTrayApp()
    app.run()


if __name__ == "__main__":
    main()
