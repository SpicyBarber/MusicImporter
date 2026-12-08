#!/usr/bin/env python3
"""
Music Importer (GUI版)
URL → 高音質 m4a(AAC) → タグ/アートワーク → ミュージック.app「自動的に追加」へ自動投入

処理の中身は同じフォルダの auto_music_importer.py(CLI版)を共有しています。
起動: python3 auto_music_importer_app.py  (または build_app.sh で作った .app をダブルクリック)

注意: 自分の動画、ライセンス上ダウンロードが許可されている動画、権利者の許諾がある動画にのみ使用してください。
"""
from __future__ import annotations

import argparse
import logging
import queue
import re
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk

sys.path.insert(0, str(Path(__file__).resolve().parent))
import auto_music_importer as core  # noqa: E402

APP_NAME = "Music Importer"

# .app の中には書き込まない。履歴・ログ・設定は Application Support に置く
DATA_DIR = core.DATA_DIR  # 履歴・ログは CLI 版と共通
DATA_DIR.mkdir(parents=True, exist_ok=True)
SETTINGS_FILE = DATA_DIR / "settings.txt"

COOKIE_BROWSERS = {
    "使わない": None,
    "Chrome": "chrome",
    "Safari": "safari",
    "Firefox": "firefox",
    "Edge": "edge",
    "Brave": "brave",
}
PROGRESS_RE = re.compile(r"^@@P\s*([\d.]+|N/A)%?\|(\S*)\|(\S*)\|(.*)$")


class QueueLogHandler(logging.Handler):
    """ワーカースレッドのログを UI スレッドへ渡す(Tk はメインスレッドからのみ操作する)。"""

    def __init__(self, ui_queue: queue.Queue):
        super().__init__()
        self.ui_queue = ui_queue

    def emit(self, record: logging.LogRecord) -> None:
        self.ui_queue.put(("log", (record.levelno, self.format(record))))


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"{APP_NAME} — YouTube → ミュージック.app")
        self.geometry("720x640")
        self.minsize(640, 560)

        self.ui_queue: queue.Queue = queue.Queue()
        self.jobs: queue.Queue = queue.Queue()
        self.cancel = threading.Event()
        self.worker: threading.Thread | None = None
        self.session_total = 0
        self.last_clip = ""

        self._setup_logging()
        settings = self._load_settings()

        # 保存済みの出力先が「未取込フォルダ」や存在しない場所なら、起動のたびに自動検出し直す
        # (ミュージック.appを開く前に初回起動すると、退避先が保存されたままになる不具合の対策)
        saved = settings.get("out", "")
        if not saved or Path(saved).expanduser() == core.FALLBACK_DIR or not Path(saved).expanduser().is_dir():
            saved = str(core.find_watch_folder(None))
        self.out_var = tk.StringVar(value=saved)
        self.ck_var = tk.StringVar(value=settings.get("cookies", "使わない"))
        if self.ck_var.get() not in COOKIE_BROWSERS:
            self.ck_var.set("使わない")
        self.album_var = tk.StringVar(value=settings.get("album", core.ALBUM_NAME) or core.ALBUM_NAME)
        self.square_var = tk.BooleanVar(value=settings.get("square", "1") == "1")
        self.watch_var = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(value="URLを入力して「取り込み開始」を押してください")
        self.queue_var = tk.StringVar(value="")

        self._build_ui()
        self._set_icon()
        self.deps_ok = self._check_deps()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(100, self._poll_ui_queue)

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        pad = {"padx": 10, "pady": 4}
        root = ttk.Frame(self, padding=6)
        root.pack(fill="both", expand=True)
        root.columnconfigure(1, weight=1)

        # URL入力
        ttk.Label(root, text="URL\n(1行に1つ・\n再生リスト可)").grid(row=0, column=0, sticky="nw", **pad)
        self.url_text = tk.Text(root, height=6, wrap="none", undo=True)
        self.url_text.grid(row=0, column=1, columnspan=3, sticky="nsew", **pad)
        btns = ttk.Frame(root)
        btns.grid(row=1, column=1, columnspan=3, sticky="w", padx=10)
        ttk.Button(btns, text="クリップボードから貼り付け", command=self.paste_clipboard).pack(side="left")
        ttk.Button(btns, text="テキストファイル読込…", command=self.load_list).pack(side="left", padx=6)
        ttk.Button(btns, text="クリア", command=lambda: self.url_text.delete("1.0", "end")).pack(side="left")

        # 出力先
        ttk.Label(root, text="出力先").grid(row=2, column=0, sticky="w", **pad)
        ttk.Entry(root, textvariable=self.out_var).grid(row=2, column=1, sticky="we", **pad)
        ttk.Button(root, text="選択", command=self.choose_dir).grid(row=2, column=2, pady=4)
        ttk.Button(root, text="自動検出", command=self.detect_dir).grid(row=2, column=3, padx=(4, 10), pady=4)

        # オプション
        ttk.Label(root, text="ログイン情報").grid(row=3, column=0, sticky="w", **pad)
        opt = ttk.Frame(root)
        opt.grid(row=3, column=1, columnspan=3, sticky="w", padx=10)
        ttk.Combobox(opt, textvariable=self.ck_var, values=list(COOKIE_BROWSERS),
                     state="readonly", width=12).pack(side="left")
        ttk.Label(opt, text="← ボット判定エラー時に選択", foreground="gray").pack(side="left", padx=6)

        ttk.Label(root, text="アルバム名").grid(row=9, column=0, sticky="w", **pad)
        alb = ttk.Frame(root)
        alb.grid(row=9, column=1, columnspan=3, sticky="we", padx=10)
        ttk.Entry(alb, textvariable=self.album_var, width=24).pack(side="left")
        ttk.Button(alb, text="取り込み済みの曲も統一", command=self.fix_existing).pack(side="left", padx=8)
        ttk.Label(alb, text="← 全曲この1つのアルバムにまとまります", foreground="gray").pack(side="left")

        opt2 = ttk.Frame(root)
        opt2.grid(row=4, column=1, columnspan=3, sticky="w", padx=10, pady=2)
        ttk.Checkbutton(opt2, text="アートワークを正方形にトリミング",
                        variable=self.square_var).pack(side="left")
        ttk.Checkbutton(opt2, text="クリップボードを監視して自動追加", variable=self.watch_var,
                        command=self.toggle_watch).pack(side="left", padx=14)

        # 操作ボタン
        act = ttk.Frame(root)
        act.grid(row=5, column=0, columnspan=4, sticky="we", padx=10, pady=(8, 2))
        self.start_btn = ttk.Button(act, text="▶ 取り込み開始", command=self.start)
        self.start_btn.pack(side="left")
        self.stop_btn = ttk.Button(act, text="■ 中止", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=6)
        ttk.Button(act, text="出力先を開く", command=self.open_out).pack(side="left")
        ttk.Button(act, text="yt-dlpを更新", command=self.update_ytdlp).pack(side="right")
        ttk.Button(act, text="診断", command=self.run_diagnose).pack(side="right", padx=6)

        # 進捗
        self.progress = ttk.Progressbar(root, maximum=100)
        self.progress.grid(row=6, column=0, columnspan=4, sticky="we", padx=10, pady=(6, 0))
        st = ttk.Frame(root)
        st.grid(row=7, column=0, columnspan=4, sticky="we", padx=10)
        ttk.Label(st, textvariable=self.status_var).pack(side="left")
        ttk.Label(st, textvariable=self.queue_var, foreground="gray").pack(side="right")

        # ログ
        self.log_text = scrolledtext.ScrolledText(root, height=12, state="disabled", wrap="word")
        self.log_text.grid(row=8, column=0, columnspan=4, sticky="nsew", padx=10, pady=(4, 6))
        self.log_text.tag_config("warn", foreground="#b26a00")
        self.log_text.tag_config("err", foreground="#c62828")
        self.log_text.tag_config("ok", foreground="#2e7d32")
        root.rowconfigure(8, weight=1)
        root.rowconfigure(0, weight=0)

    def _set_icon(self) -> None:
        icon = Path(__file__).resolve().parent / "icon.png"
        if icon.exists():
            try:
                self._icon_img = tk.PhotoImage(file=str(icon))
                self.iconphoto(True, self._icon_img)  # macOS では Dock アイコンにも反映
            except tk.TclError:
                pass

    def _setup_logging(self) -> None:
        core.log.setLevel(logging.DEBUG)
        core.log.handlers.clear()
        h = QueueLogHandler(self.ui_queue)
        h.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))
        h.setLevel(logging.INFO)
        fh = logging.FileHandler(core.LOG_FILE, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        core.log.addHandler(h)
        core.log.addHandler(fh)

    def _append_log(self, level: int, text: str) -> None:
        tag = "err" if level >= logging.ERROR else "warn" if level >= logging.WARNING else ""
        if "✔" in text:
            tag = "ok"
        self.log_text.configure(state="normal")
        self.log_text.insert("end", text + "\n", tag)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    # ------------------------------------------------------------ 設定・依存
    def _load_settings(self) -> dict:
        try:
            return dict(l.split("=", 1) for l in SETTINGS_FILE.read_text(encoding="utf-8").splitlines() if "=" in l)
        except OSError:
            return {}

    def _save_settings(self) -> None:
        try:
            SETTINGS_FILE.write_text(
                f"out={self.out_var.get()}\ncookies={self.ck_var.get()}\nsquare={int(self.square_var.get())}\n"
                f"album={self.album_var.get().strip() or core.ALBUM_NAME}\n",
                encoding="utf-8")
        except OSError:
            pass

    def _check_deps(self) -> bool:
        missing = [n for n in ("yt-dlp", "ffmpeg") if not shutil.which(n)]
        if missing:
            msg = (f"必要なツールが見つかりません: {', '.join(missing)}\n\n"
                   "ターミナルで次を実行してから、アプリを再起動してください:\n\n"
                   "brew install yt-dlp ffmpeg deno")
            core.log.error(msg.replace("\n\n", " "))
            self.start_btn.config(state="disabled")
            self.after(300, lambda: messagebox.showerror(APP_NAME, msg))
            return False
        if not (shutil.which("deno") or shutil.which("node")):
            core.log.warning("deno が見つかりません。YouTube で失敗する場合は brew install deno を実行してください。")
        try:
            ver = subprocess.run(["yt-dlp", "--version"], capture_output=True, text=True, timeout=15).stdout.strip()
            core.log.info("準備OK (yt-dlp %s) / 出力先: %s", ver, self.out_var.get())
        except (OSError, subprocess.TimeoutExpired):
            pass
        return True

    # ------------------------------------------------------------ 入力操作
    def _get_clipboard(self) -> str:
        try:
            return self.clipboard_get()
        except tk.TclError:
            return core.read_clipboard()

    def paste_clipboard(self) -> None:
        urls = core.extract_urls(self._get_clipboard())
        if not urls:
            messagebox.showinfo(APP_NAME, "クリップボードにURLが見つかりませんでした。")
            return
        self._add_to_box(urls)

    def load_list(self) -> None:
        f = filedialog.askopenfilename(title="URLリスト(urls.txt など)を選択",
                                       filetypes=[("テキスト", "*.txt"), ("すべて", "*")])
        if f:
            urls = core.extract_urls(Path(f).read_text(encoding="utf-8", errors="replace"))
            self._add_to_box(urls)
            core.log.info("%s から %d 件のURLを読み込みました", Path(f).name, len(urls))

    def _add_to_box(self, urls: list[str]) -> None:
        existing = self.url_text.get("1.0", "end").strip()
        sep = "\n" if existing else ""
        self.url_text.insert("end", sep + "\n".join(urls))

    def choose_dir(self) -> None:
        d = filedialog.askdirectory(initialdir=self.out_var.get())
        if d:
            self.out_var.set(d)

    def detect_dir(self) -> None:
        self.out_var.set(str(core.find_watch_folder(None)))
        core.log.info("出力先: %s", self.out_var.get())

    def open_out(self) -> None:
        opener = "open" if sys.platform == "darwin" else "xdg-open"
        subprocess.Popen([opener, self.out_var.get()])

    # ------------------------------------------------------------ 実行制御
    def _job_options(self) -> argparse.Namespace:
        return argparse.Namespace(
            square_art=self.square_var.get(),
            cookies_from_browser=COOKIE_BROWSERS[self.ck_var.get()],
            verbose=False, timeout=3600, machine_progress=True, import_mode="auto",
            album_name=self.album_var.get().strip() or core.ALBUM_NAME,
        )

    def start(self) -> None:
        urls = core.extract_urls(self.url_text.get("1.0", "end"))
        if not urls:
            messagebox.showwarning(APP_NAME, "URLを入力してください(クリップボードから貼り付けも可)。")
            return
        self.url_text.delete("1.0", "end")
        self.enqueue(urls)

    def enqueue(self, urls: list[str]) -> None:
        if not self.deps_ok:
            return
        out = Path(self.out_var.get()).expanduser()
        try:
            out.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            messagebox.showerror(APP_NAME, f"出力先フォルダを作成できません:\n{e}")
            return
        self._save_settings()
        for u in urls:
            self.jobs.put(u)
        self._update_queue_label()
        if not (self.worker and self.worker.is_alive()):
            self.cancel.clear()
            self.session_total = 0
            self.start_btn.config(text="＋ キューに追加")
            self.stop_btn.config(state="normal")
            self.worker = threading.Thread(target=self._work, args=(out, self._job_options()), daemon=True)
            self.worker.start()

    def stop(self) -> None:
        self.cancel.set()
        while not self.jobs.empty():  # 残りのキューも破棄
            try:
                self.jobs.get_nowait()
            except queue.Empty:
                break
        self.status_var.set("中止しています…(完成済みの曲は取り込まれます)")

    def _work(self, out: Path, opts: argparse.Namespace) -> None:
        ytdlp = shutil.which("yt-dlp") or "yt-dlp"
        failed: list[str] = []
        while not self.cancel.is_set():
            try:
                url = self.jobs.get(timeout=0.5)
            except queue.Empty:
                break
            self.ui_queue.put(("queue", None))
            self.ui_queue.put(("progress", (0, f"準備中… {url}")))
            n, err = core.process_url(ytdlp, url, out, opts, on_line=self._on_line, cancel=self.cancel)
            self.session_total += n
            if err:
                failed.append(url)
        self.ui_queue.put(("done", failed))

    def _on_line(self, line: str) -> None:
        """yt-dlp の出力1行(ワーカースレッド)。進捗行はバーへ、それ以外はログへ。"""
        m = PROGRESS_RE.match(line.strip())
        if m:
            pct_s, idx, total, title = m.groups()
            pct = float(pct_s) if pct_s != "N/A" else 0.0
            pos = f"[{idx}/{total}] " if total not in ("", "1", "NA") else ""
            self.ui_queue.put(("progress", (pct, f"{pos}{title[:60]}  {pct:.0f}%")))
        elif line.strip():
            level = logging.ERROR if line.startswith("ERROR") else logging.INFO
            self.ui_queue.put(("log", (level, line.strip())))

    def _poll_ui_queue(self) -> None:
        try:
            while True:
                kind, payload = self.ui_queue.get_nowait()
                if kind == "log":
                    self._append_log(*payload)
                elif kind == "progress":
                    self.progress["value"], text = payload
                    self.status_var.set(text)
                elif kind == "queue":
                    self._update_queue_label()
                elif kind == "done":
                    self._finish(payload)
        except queue.Empty:
            pass
        self.after(100, self._poll_ui_queue)

    def _update_queue_label(self) -> None:
        n = self.jobs.qsize()
        self.queue_var.set(f"待ち: {n} 件" if n else "")

    def _finish(self, failed: list[str]) -> None:
        self.start_btn.config(text="▶ 取り込み開始")
        self.stop_btn.config(state="disabled")
        self.progress["value"] = 100 if not failed else self.progress["value"]
        self._update_queue_label()
        msg = f"完了: {self.session_total} 曲を取り込みました"
        if self.cancel.is_set():
            msg = f"中止しました(それまでに完成した {self.session_total} 曲は取り込み済み)"
        elif failed:
            msg += f" / エラー {len(failed)} 件(ログを確認)"
        self.status_var.set(msg)
        core.log.info("=" * 40)
        core.log.info(msg)
        if not self.jobs.empty() and not self.cancel.is_set():  # 終了間際に追加された分
            self.enqueue([])
        self._notify(msg)

    def _notify(self, msg: str) -> None:
        if sys.platform == "darwin" and not self.focus_displayof():
            subprocess.Popen(["osascript", "-e", f'display notification "{msg}" with title "{APP_NAME}"'])

    # ------------------------------------------------------------ クリップボード監視
    def toggle_watch(self) -> None:
        if self.watch_var.get():
            self.last_clip = self._get_clipboard()  # 有効化時点の内容は対象外
            core.log.info("クリップボード監視を開始: YouTube の URL をコピーすると自動で取り込みます")
            self.after(1000, self._watch_tick)
        else:
            core.log.info("クリップボード監視を停止しました")

    def _watch_tick(self) -> None:
        if not self.watch_var.get():
            return
        cur = self._get_clipboard()
        if cur != self.last_clip:
            self.last_clip = cur
            urls = core.extract_urls(cur, core.CLIPBOARD_URL_PATTERN)
            if urls:
                core.log.info("クリップボードから %d 件追加", len(urls))
                self.enqueue(urls)
        self.after(1000, self._watch_tick)

    # ------------------------------------------------------------ その他
    def run_diagnose(self) -> None:
        out = self.out_var.get()
        threading.Thread(target=lambda: core.diagnose(out), daemon=True).start()

    def fix_existing(self) -> None:
        album = self.album_var.get().strip() or core.ALBUM_NAME
        if not messagebox.askyesno(
                APP_NAME,
                f"ミュージック内のアーティスト「{core.ARTIST_NAME}」の曲すべてを、\n"
                f"アルバム「{album}」に統一します。よろしいですか?\n\n"
                "(アルバム名のみ変更。曲自体は変わりません。iPhoneには同期後に反映されます)"):
            return
        self._save_settings()
        core.log.info("既存曲のアルバム名を統一中… (曲数が多いと時間がかかります)")

        def run() -> None:
            good, msg = core.fix_albums(album)
            (core.log.info if good else core.log.error)(("✔ " if good else "✖ ") + msg)

        threading.Thread(target=run, daemon=True).start()

    def update_ytdlp(self) -> None:
        """YouTube 側の仕様変更で失敗し始めたら、まず yt-dlp の更新で直ることが多い。"""
        brew = shutil.which("brew")
        cmd = [brew, "upgrade", "yt-dlp"] if brew else [shutil.which("yt-dlp") or "yt-dlp", "-U"]
        core.log.info("更新中: %s", " ".join(cmd))

        def run() -> None:
            r = subprocess.run(cmd, capture_output=True, text=True)
            out = (r.stdout + r.stderr).strip().splitlines()[-3:]
            for l in out:
                core.log.info(l)
            core.log.info("yt-dlp の更新処理が終わりました (終了コード %d)", r.returncode)

        threading.Thread(target=run, daemon=True).start()

    def on_close(self) -> None:
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno(APP_NAME, "処理中です。中止して終了しますか?"):
                return
            self.stop()
        self._save_settings()
        self.destroy()


if __name__ == "__main__":
    App().mainloop()
