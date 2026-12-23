"""Giao diện tkinter."""
import ctypes
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import __version__, browser, tools
from .common import Config, DownloadError, fmt_size, fmt_time
from .jobs import DONE, ERROR, PAUSED, RUN, WAIT, Manager

QUALITIES = [("Tốt nhất", "best"), ("4K", "2160"), ("2K", "1440"), ("1080p", "1080"), ("720p", "720"),
             ("480p", "480"), ("360p", "360"), ("Chỉ âm thanh MP3", "mp3"), ("Chỉ âm thanh M4A", "m4a")]
SITES = [("Facebook", "https://www.facebook.com/"), ("Instagram", "https://www.instagram.com/"),
         ("X (Twitter)", "https://x.com/"), ("TikTok", "https://www.tiktok.com/"),
         ("YouTube", "https://www.youtube.com/"), ("Vimeo", "https://vimeo.com/log_in")]
BG, CARD, TEXT, MUTED, ACCENT = "#f4f6f9", "#ffffff", "#1c2430", "#697586", "#2563eb"
COLORS = {RUN: ACCENT, DONE: "#15803d", ERROR: "#c2261b", PAUSED: "#a15c00", WAIT: MUTED}


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.cfg = Config()
        self.manager = Manager(self.cfg)
        self.ui, self.last_clip, self.rows = queue.Queue(), "", {}
        self.title(f"Simple Downloader {__version__}")
        self.scale = self.winfo_fpixels("1i") / 96
        self.geometry(f"{self.px(980)}x{self.px(640)}")
        self.minsize(self.px(880), self.px(520))
        self.configure(bg=BG)
        self.style()
        self.build()
        self.protocol("WM_DELETE_WINDOW", self.quit_app)
        self.bind("<FocusIn>", self.check_clipboard)
        self.after(200, self.tick)
        threading.Thread(target=self.startup, daemon=True).start()

    def px(self, n):
        return round(n * self.scale)

    def style(self):
        s = ttk.Style(self)
        s.theme_use("clam")
        f = ("Segoe UI", 10)
        s.configure(".", font=f, background=BG, foreground=TEXT, bordercolor="#d5dbe4",
                    lightcolor="#d5dbe4", darkcolor="#d5dbe4")
        s.configure("TButton", padding=(self.px(11), self.px(5)), background=CARD, relief="flat")
        s.map("TButton", background=[("disabled", BG), ("active", "#e8edf5")], foreground=[("disabled", "#a9b2bf")])
        s.configure("Go.TButton", background=ACCENT, foreground="white", font=("Segoe UI Semibold", 10))
        s.map("Go.TButton", background=[("active", "#1d4ed8")], foreground=[("active", "white")])
        s.configure("TMenubutton", padding=(self.px(11), self.px(5)), background=CARD, relief="flat")
        s.configure("Muted.TLabel", foreground=MUTED)
        s.configure("TCheckbutton", background=BG)
        s.map("TCheckbutton", background=[("active", BG)])
        for w in ("TCombobox", "TSpinbox", "TEntry"):
            s.configure(w, fieldbackground=CARD, padding=self.px(4))
        s.map("TCombobox", fieldbackground=[("readonly", CARD)], selectbackground=[("readonly", CARD)],
              selectforeground=[("readonly", TEXT)])
        s.configure("Treeview", rowheight=self.px(30), background=CARD, fieldbackground=CARD, borderwidth=0)
        s.configure("Treeview.Heading", font=("Segoe UI Semibold", 9), background="#e9edf3", relief="flat",
                    padding=self.px(5))
        s.map("Treeview", background=[("selected", "#dbe7ff")], foreground=[])

    def build(self):
        p = self.px
        root = ttk.Frame(self, padding=p(14))
        root.pack(fill="both", expand=True)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(4, weight=1)

        top = ttk.Frame(root)
        top.grid(sticky="ew")
        top.columnconfigure(0, weight=1)
        self.urls = tk.Text(top, height=3, font=("Segoe UI", 11), relief="flat", bg=CARD, fg=TEXT, undo=True,
                            highlightthickness=1, highlightbackground="#d5dbe4", highlightcolor=ACCENT,
                            padx=p(9), pady=p(7), wrap="none")
        self.urls.grid(row=0, column=0, sticky="ew")
        self.urls.bind("<Return>", self.on_enter)
        ttk.Button(top, text="Tải xuống", style="Go.TButton", command=self.add).grid(
            row=0, column=1, sticky="ns", padx=(p(10), 0))
        ttk.Label(root, style="Muted.TLabel", text="Dán một hoặc nhiều đường dẫn, mỗi dòng một link. "
                  "Enter để tải, Shift+Enter để xuống dòng.").grid(sticky="w", pady=(p(4), p(8)))

        opt = ttk.Frame(root)
        opt.grid(sticky="ew")
        opt.columnconfigure(1, weight=1)
        ttk.Label(opt, text="Lưu vào").grid(row=0, column=0, padx=(0, p(8)))
        self.folder = tk.StringVar(value=self.cfg["folder"])
        ttk.Entry(opt, textvariable=self.folder).grid(row=0, column=1, sticky="ew")
        ttk.Button(opt, text="Chọn...", command=self.choose).grid(row=0, column=2, padx=p(6))
        ttk.Button(opt, text="Mở thư mục", command=lambda: self.open(self.folder.get())).grid(row=0, column=3)

        o2 = ttk.Frame(root)
        o2.grid(sticky="ew", pady=p(10))
        ttk.Label(o2, text="Chất lượng").pack(side="left", padx=(0, p(6)))
        self.quality = ttk.Combobox(o2, values=[q[0] for q in QUALITIES], state="readonly", width=17)
        self.quality.current(next((i for i, q in enumerate(QUALITIES) if q[1] == self.cfg["quality"]), 0))
        self.quality.pack(side="left")
        ttk.Label(o2, text="Luồng/file").pack(side="left", padx=(p(14), p(6)))
        self.conns = ttk.Spinbox(o2, from_=1, to=32, width=4)
        self.conns.set(self.cfg["connections"])
        self.conns.pack(side="left")
        ttk.Label(o2, text="Tải cùng lúc").pack(side="left", padx=(p(14), p(6)))
        self.parallel = ttk.Spinbox(o2, from_=1, to=10, width=4, command=self.read_options)
        self.parallel.set(self.cfg["parallel"])
        self.parallel.pack(side="left")
        self.subs = tk.BooleanVar(value=self.cfg["subs"])
        self.embed = tk.BooleanVar(value=self.cfg["embed"])
        ttk.Checkbutton(o2, text="Phụ đề vi/en", variable=self.subs, command=self.sync).pack(
            side="left", padx=(p(16), p(6)))
        self.embed_box = ttk.Checkbutton(o2, text="Nhúng vào video", variable=self.embed)
        self.embed_box.pack(side="left")
        self.compat = tk.BooleanVar(value=self.cfg["compat"])
        ttk.Checkbutton(o2, text="Dễ xem (H.264)", variable=self.compat).pack(side="left", padx=(p(10), 0))
        self.sync()
        login = ttk.Menubutton(opt, text="Đăng nhập trang web")
        menu = tk.Menu(login, tearoff=False, font=("Segoe UI", 10))
        for name, url in SITES:
            menu.add_command(label=name, command=lambda u=url: self.login(u))
        menu.add_command(label="Trang của link đang chọn", command=self.login_selected)
        menu.add_separator()
        menu.add_command(label="Xoá đăng nhập đã lưu", command=self.forget)
        login["menu"] = menu
        login.grid(row=0, column=4, padx=(p(6), 0))

        box = ttk.Frame(root)
        box.grid(sticky="nsew")
        box.columnconfigure(0, weight=1)
        box.rowconfigure(0, weight=1)
        cols = (("name", "Tên", 330, "w"), ("size", "Dung lượng", 95, "e"), ("pct", "Tiến độ", 75, "e"),
                ("speed", "Tốc độ", 95, "e"), ("eta", "Còn lại", 75, "e"), ("status", "Trạng thái", 220, "w"))
        self.tree = ttk.Treeview(box, columns=[c[0] for c in cols], show="headings", selectmode="extended")
        for key, label, width, anchor in cols:
            self.tree.heading(key, text=label, anchor=anchor)
            self.tree.column(key, width=p(width), anchor=anchor, stretch=key in ("name", "status"))
        for st, color in COLORS.items():
            self.tree.tag_configure(st, foreground=TEXT if st in (RUN, DONE) else color)
        self.tree.grid(sticky="nsew")
        sb = ttk.Scrollbar(box, command=self.tree.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.bind("<Double-1>", lambda e: self.tree.identify_row(e.y) and self.open_file())
        self.tree.bind("<Delete>", lambda e: self.remove())
        self.tree.bind("<Control-a>", lambda e: self.tree.selection_set(self.tree.get_children()))
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.show_detail())
        self.ctx = tk.Menu(self, tearoff=False, font=("Segoe UI", 10))
        for label, cmd in (("Mở file", self.open_file), ("Mở thư mục chứa file", self.reveal),
                           ("Chép đường dẫn", self.copy_url), ("Tiếp tục / Thử lại", self.resume),
                           ("Tạm dừng", self.pause), ("Xoá khỏi danh sách", self.remove)):
            self.ctx.add_command(label=label, command=cmd)
        self.tree.bind("<Button-3>", self.popup)

        self.bar = tk.Canvas(root, height=p(20), bg="#e3e8ef", highlightthickness=0)
        self.bar.grid(sticky="ew", pady=(p(10), p(4)))
        self.detail = ttk.Label(root, style="Muted.TLabel", text="Chọn một mục để xem từng luồng tải.",
                                wraplength=p(930), justify="left")
        self.detail.grid(sticky="ew")

        bot = ttk.Frame(root)
        bot.grid(sticky="ew", pady=(p(10), 0))
        for text, cmd in (("Tiếp tục / Thử lại", self.resume), ("Tạm dừng", self.pause),
                          ("Mở file", self.open_file), ("Xoá", self.remove), ("Dọn mục đã xong", self.clear_done)):
            ttk.Button(bot, text=text, command=cmd).pack(side="left", padx=(0, p(6)))
        self.update_btn = ttk.Button(bot, text="Cập nhật bộ tải", command=self.update_engine)
        self.update_btn.pack(side="right")
        self.info = ttk.Label(bot, style="Muted.TLabel")
        self.info.pack(side="right", padx=p(10))

    # ---- tuỳ chọn ----
    def sync(self):
        self.embed_box.state(["!disabled" if self.subs.get() else "disabled"])

    def read_options(self):
        def num(w, lo, hi, old):
            try:
                v = max(lo, min(hi, int(w.get())))
            except ValueError:
                v = old
            w.set(v)
            return v
        self.cfg.update(folder=self.folder.get().strip(), quality=QUALITIES[self.quality.current()][1],
                        connections=num(self.conns, 1, 32, 8), parallel=num(self.parallel, 1, 10, 3),
                        subs=self.subs.get(), embed=self.embed.get(), compat=self.compat.get())
        self.cfg.save()

    def choose(self):
        d = filedialog.askdirectory(initialdir=self.folder.get())
        if d:
            self.folder.set(os.path.normpath(d))

    # ---- thêm link ----
    def on_enter(self, e):
        if not e.state & 1:  # Shift
            self.add()
            return "break"

    def add(self):
        # Văn bản dán vào có thể lẫn chữ, chỉ lấy các đường dẫn
        text = self.urls.get("1.0", "end")
        urls = re.findall(r"https?://[^\s<>\"]+", text) or \
            [w for w in text.split() if re.match(r"[\w-]+(\.[\w-]+)+(/|$)", w)]
        if not urls:
            messagebox.showinfo("Chưa có đường dẫn", "Hãy dán ít nhất một đường dẫn http/https.")
            return
        self.read_options()
        folder = self.cfg["folder"]
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as e:
            messagebox.showerror("Không dùng được thư mục lưu", str(e))
            return
        busy = {j.url for j in self.manager.jobs if j.status != DONE}
        for u in dict.fromkeys(urls):
            if u not in busy:
                self.manager.add(u, folder=folder, quality=self.cfg["quality"], subs=self.cfg["subs"],
                                 embed=self.cfg["embed"], compat=self.cfg["compat"],
                                 connections=self.cfg["connections"])
        self.urls.delete("1.0", "end")

    def check_clipboard(self, e):
        """Quay lại cửa sổ sau khi chép link ở trình duyệt thì link được điền sẵn."""
        if e.widget is not self or not self.cfg["clipboard"]:
            return
        try:
            clip = self.clipboard_get().strip()
        except tk.TclError:
            return
        if clip != self.last_clip:
            self.last_clip = clip
            if re.fullmatch(r"https?://\S+", clip) and not self.urls.get("1.0", "end").strip() \
                    and not any(j.url == clip for j in self.manager.jobs):
                self.urls.insert("1.0", clip)

    # ---- thao tác trên danh sách ----
    def selected(self):
        ids = set(self.tree.selection())
        return [j for j in self.manager.jobs if j.id in ids]

    def pause(self):
        for j in self.selected():
            self.manager.pause(j)

    def resume(self):
        for j in self.selected():
            self.manager.resume(j)

    def remove(self):
        jobs = self.selected()
        partial = [j for j in jobs if j.status != DONE and j.done]
        if partial and not messagebox.askyesno("Xoá mục đang tải dở?",
                                               f"{len(partial)} mục chưa tải xong. Phần đã tải sẽ bị xoá."):
            return
        for j in jobs:
            self.manager.remove(j)

    def clear_done(self):
        for j in [j for j in self.manager.jobs if j.status == DONE]:
            self.manager.remove(j)

    def popup(self, e):
        row = self.tree.identify_row(e.y)
        if row:
            if row not in self.tree.selection():
                self.tree.selection_set(row)
            self.ctx.tk_popup(e.x_root, e.y_root)

    def open(self, path):
        if os.path.exists(path):
            os.startfile(path)
        else:
            messagebox.showinfo("Không tìm thấy", f"Không còn ở vị trí cũ:\n{path}")

    # Mở thẳng những loại này là chạy chương trình vừa tải về
    RISKY = (".exe", ".msi", ".bat", ".cmd", ".ps1", ".vbs", ".js", ".scr", ".lnk", ".com", ".hta", ".jar", ".reg")

    def open_file(self):
        for j in self.selected()[:1]:
            if j.file and j.file.lower().endswith(self.RISKY):
                self.reveal()
            elif j.file:
                self.open(j.file)

    def reveal(self):
        for j in self.selected()[:1]:
            if j.file and os.path.exists(j.file):
                subprocess.Popen(f'explorer /select,"{os.path.normpath(j.file)}"')
            else:
                self.open(j.folder)

    def copy_url(self):
        self.last_clip = "\n".join(j.url for j in self.selected())
        self.clipboard_clear()
        self.clipboard_append(self.last_clip)

    # ---- việc chạy nền ----
    def background(self, work, done):
        def run():
            try:
                r, err = work(), None
            except Exception as e:
                r, err = None, str(e) if isinstance(e, DownloadError) else f"{type(e).__name__}: {e}"
            self.ui.put(lambda: done(r, err))
        threading.Thread(target=run, daemon=True).start()

    def say(self, msg):
        self.ui.put(lambda: self.info.configure(text=msg))

    def startup(self):
        """Chuẩn bị bộ tải và cập nhật mỗi ngày một lần."""
        try:
            tools.cleanup_old()
            tools.ytdlp(self.say)
            tools.js_runtime(self.say)
            tools.ffmpeg(self.say)
            if tools.due_for_update(self.cfg):
                tools.update_ytdlp(self.say)
                self.cfg["last_update"] = time.time()
            self.say(f"yt-dlp {tools.ytdlp_version()}")
        except Exception as e:
            self.say(f"Chưa chuẩn bị xong bộ tải: {e}"[:90])

    def update_engine(self):
        self.update_btn.state(["disabled"])

        def done(new, err):
            self.update_btn.state(["!disabled"])
            self.say(f"yt-dlp {tools.ytdlp_version()}")
            if err:
                messagebox.showerror("Không cập nhật được", err)
            else:
                messagebox.showinfo("Cập nhật", f"Đã cập nhật lên {new}." if new else "Đang dùng bản mới nhất.")
        self.background(lambda: tools.update_ytdlp(self.say), done)

    def login(self, url):
        if not messagebox.askokcancel(
                "Đăng nhập trang web",
                "Một cửa sổ trình duyệt riêng sẽ mở ra. Hãy đăng nhập ở đó rồi đóng cửa sổ.\n\n"
                "Phiên đăng nhập được lưu trên máy này (không mã hoá, trong thư mục AppData của bạn) và chỉ gửi "
                "cho đúng trang đó. Ứng dụng không thấy mật khẩu."):
            return
        self.say("Đang chờ bạn đăng nhập...")

        def done(n, err):
            self.say(f"yt-dlp {tools.ytdlp_version()}")
            if err:
                messagebox.showerror("Đăng nhập", err)
            else:
                messagebox.showinfo("Đăng nhập", "Đã lưu. Chọn mục bị lỗi rồi bấm Thử lại." if n
                                    else "Chưa lưu được phiên nào.")
        self.background(lambda: browser.login(url), done)

    def login_selected(self):
        jobs = self.selected()
        if jobs:
            m = re.match(r"https?://[^/]+/?", jobs[0].url)
            self.login(m[0] if m else "https://" + jobs[0].url.split("/")[0])
        else:
            messagebox.showinfo("Đăng nhập", "Hãy chọn một mục trong danh sách trước.")

    def forget(self):
        if messagebox.askyesno("Xoá đăng nhập", "Xoá mọi phiên đăng nhập ứng dụng đã lưu?"):
            self.background(browser.forget_login, lambda r, err: messagebox.showinfo(
                "Xoá đăng nhập", err or "Đã xoá."))

    # ---- cập nhật màn hình ----
    def tick(self):
        while not self.ui.empty():
            self.ui.get()()
        jobs = list(self.manager.jobs)
        ids = {j.id for j in jobs}
        for gone in [i for i in self.rows if i not in ids]:
            self.tree.delete(gone)
            del self.rows[gone]
        for j in jobs:
            running = j.status == RUN
            pct = f"{min(100, j.done * 100 / j.size):.0f}%" if j.size else ""
            eta = fmt_time((j.size - j.done) / j.speed) if running and j.size and j.speed else ""
            vals = (j.title, fmt_size(j.size or j.done), "100%" if j.status == DONE and j.file else pct,
                    fmt_size(j.speed) + "/s" if running and j.speed else "", eta,
                    f"{j.status}: {j.message}" if j.message and not running else j.message or j.status)
            row = (vals, j.status)
            if j.id not in self.rows:
                self.tree.insert("", "end", iid=j.id, values=vals, tags=(j.status,))
                self.tree.see(j.id)
            elif self.rows[j.id] != row:
                self.tree.item(j.id, values=vals, tags=(j.status,))
            self.rows[j.id] = row
        self.show_detail()
        self.after(300, self.tick)

    def show_detail(self):
        sel, c = self.selected(), self.bar
        c.delete("all")
        if not sel:
            self.detail.configure(text="Chọn một mục để xem từng luồng tải.")
            return
        j, w, h = sel[0], c.winfo_width(), c.winfo_height()
        segs = list(j.segments)
        if j.status == DONE and j.file:
            c.create_rectangle(0, 0, w, h, fill="#22a559", width=0)
        elif segs:
            total = segs[-1][2] or 1
            for a, pos, end, busy in segs:
                c.create_rectangle(a / total * w, 0, pos / total * w, h, fill=ACCENT if busy else "#7aa2f7", width=0)
                if len(segs) > 1:
                    c.create_line(a / total * w, 0, a / total * w, h, fill="white")
        elif j.size:
            c.create_rectangle(0, 0, min(1, j.done / j.size) * w, h, fill="#7aa2f7", width=0)
        n = sum(s[3] for s in segs)
        text = f"{fmt_size(j.done)} / {fmt_size(j.size)}"
        if j.status == RUN and len(segs) > 1:
            text += f"  ·  {n} luồng đang chạy"
        self.detail.configure(text=j.message if j.status == ERROR else j.file or text)

    def quit_app(self):
        self.read_options()
        self.withdraw()
        self.manager.shutdown()
        self.destroy()


def main():
    k = ctypes.windll.kernel32
    k.CreateMutexW(None, False, "SimpleDownloader-single-instance")
    if k.GetLastError() == 183:
        ctypes.windll.user32.MessageBoxW(None, "Simple Downloader đang chạy rồi.", "Simple Downloader", 0x40)
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass
    app = App()
    links = [a for a in sys.argv[1:] if a.startswith(("http://", "https://"))]
    if links:  # SimpleDownloader.exe <link> ...
        app.urls.insert("1.0", "\n".join(links))
        app.after(300, app.add)
    app.mainloop()
