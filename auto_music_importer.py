#!/usr/bin/env python3
"""
auto_music_importer.py
URL → 高音質 m4a(AAC) 抽出 → タグ/アートワーク埋め込み → ミュージック.app「自動的に追加」へ投入

使い方:
    python3 auto_music_importer.py URL [URL ...]   # 引数のURL(動画 / 再生リスト)を処理
    python3 auto_music_importer.py                 # urls.txt → 無ければクリップボードを処理
    python3 auto_music_importer.py --watch         # クリップボードを監視し、URLをコピーするたび処理
    python3 auto_music_importer.py --help          # その他オプション

依存: yt-dlp, ffmpeg, deno(YouTubeの解析に必要) … すべて Homebrew で導入。Python は標準ライブラリのみ。

注意: 自分の動画、ライセンス上ダウンロードが許可されている動画、権利者の許諾がある動画にのみ使用してください。
"""
from __future__ import annotations  # macOS標準の python3 (3.9) でも動くように

import argparse
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from pathlib import Path

# ---------------------------------------------------------------------------
# 設定
# ---------------------------------------------------------------------------
SCRIPT_DIR = Path(__file__).resolve().parent
URLS_FILE = SCRIPT_DIR / "urls.txt"
# 履歴・ログは GUI 版と共通の場所に保存(どちらで取り込んでも重複しない)
DATA_DIR = Path.home() / "Library" / "Application Support" / "AutoMusicImporter"
ARCHIVE_FILE = DATA_DIR / "downloaded_archive.txt"
LOG_FILE = DATA_DIR / "auto_music_importer.log"
FALLBACK_DIR = Path.home() / "Music" / "AutoMusicImporter_未取込"

# 作業用ディレクトリ。/tmp ではなくホームと同じボリュームに置くことで、
# 最後の shutil.move が「コピー」ではなく「アトミックなリネーム」になり、
# ミュージック.app が書き込み途中のファイルを拾う余地が完全になくなる。
STAGING_ROOT = Path.home() / "Library" / "Caches" / "auto_music_importer"

# ミュージック.appの監視フォルダ候補。
# ※ Finder上の「自動的に追加」は表示名で、ディスク上の実名は英語
#   ("Automatically Add to Music.localized")。両方を探索する。
MUSIC_ROOT = Path.home() / "Music"
WATCH_FOLDER_CANDIDATES = [
    MUSIC_ROOT / "Music/Media.localized/Automatically Add to Music.localized",
    MUSIC_ROOT / "Music/Media/Automatically Add to Music.localized",
    # iTunes から移行した Mac では、Music.app はここに新しい監視フォルダを作る
    MUSIC_ROOT / "iTunes/iTunes Media/Automatically Add to Music.localized",
    MUSIC_ROOT / "Music/Media.localized/自動的に追加.localized",
    # 以下は旧 iTunes 用(macOS 10.14 以前)。Music.app はもう監視していない
    MUSIC_ROOT / "iTunes/iTunes Media/Automatically Add to iTunes.localized",
    MUSIC_ROOT / "iTunes/iTunes Media/Automatically Add to iTunes",
    MUSIC_ROOT / "iTunes/iTunes Media/自動的に追加",
]

# AppleScript で直接追加したファイルの置き場所。ミュージックの設定
# 「ライブラリへの追加時にファイルを[Music Media]フォルダにコピー」がオフの場合、
# ミュージックはこのファイルを直接参照するので、消さずに残す。
LIBRARY_FILES_DIR = MUSIC_ROOT / "AutoMusicImporter"

# 取り込む曲のアーティスト名(アルバムアーティストも同じ名前にする)
ARTIST_NAME = "iPhone2"
# 取り込む曲のアルバム名。全曲をこの1つのアルバムにまとめる(曲ごと・再生リストごとに
# アルバムが分かれるのを防ぐ)。GUIの「アルバム名」/ --album で変更できる。
ALBUM_NAME = "YouTube"

# クリップボード/監視モードで拾うURL(誤爆防止のため対応サイトに限定)
CLIPBOARD_URL_PATTERN = re.compile(
    r"https?://(?:www\.|m\.|music\.)?(?:youtube\.com|youtu\.be)/\S+", re.I
)
ANY_URL_PATTERN = re.compile(r"https?://\S+", re.I)

# Finder/Mac から起動しても Homebrew のコマンドが見つかるように
if sys.platform == "darwin":
    os.environ["PATH"] = "/opt/homebrew/bin:/usr/local/bin:" + os.environ.get("PATH", "")

log = logging.getLogger("auto_music_importer")


# ---------------------------------------------------------------------------
# ユーティリティ
# ---------------------------------------------------------------------------
def setup_logging(verbose: bool) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    log.setLevel(logging.DEBUG)
    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(fmt)
    file_h = logging.FileHandler(LOG_FILE, encoding="utf-8")
    file_h.setLevel(logging.DEBUG)
    file_h.setFormatter(fmt)
    log.addHandler(console)
    log.addHandler(file_h)


def sanitize_filename(name: str, max_bytes: int = 200) -> str:
    """macOS/Windows/iPhone いずれでも安全なファイル名にする。"""
    name = unicodedata.normalize("NFC", name)
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', "_", name)  # 禁止文字・制御文字
    name = re.sub(r"\s+", " ", name).strip(" .")             # 先頭末尾の空白/ドット
    if name.startswith("."):                                 # 隠しファイル化を防止
        name = "_" + name[1:]
    # macOS のファイル名上限は255バイト(日本語は1文字3バイト)。文字境界で切る。
    stem, dot, ext = name.rpartition(".") if "." in name else (name, "", "")
    budget = max_bytes - len((dot + ext).encode("utf-8"))
    while len(stem.encode("utf-8")) > budget:
        stem = stem[:-1]
    return (stem.rstrip(" .") or "untitled") + dot + ext


def const_template(value: str) -> str:
    """yt-dlp の出力テンプレートで「常に value」を返す式(%(title&X|X)s)を作る。
    テンプレート/--parse-metadata の区切り文字になる文字は空白に置換する。"""
    v = re.sub(r"[|()%:\\\r\n]", " ", value).strip() or ALBUM_NAME
    return f"%(title&{v}|{v})s"


def unique_path(dest: Path) -> Path:
    """同名ファイルがあれば ' (2)' などを付ける。"""
    if not dest.exists():
        return dest
    i = 2
    while True:
        cand = dest.with_name(f"{dest.stem} ({i}){dest.suffix}")
        if not cand.exists():
            return cand
        i += 1


def extract_urls(text: str, pattern: re.Pattern = ANY_URL_PATTERN) -> list[str]:
    """テキストからURLを抽出(重複除去・順序維持、# 以降のコメント行は無視)。"""
    urls: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        for u in pattern.findall(line):
            u = u.rstrip(").,>]}\"'」』")
            if u not in urls:
                urls.append(u)
    return urls


def read_clipboard() -> str:
    try:
        return subprocess.run(
            ["pbpaste"], capture_output=True, text=True, timeout=5
        ).stdout
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return ""


def check_dependencies() -> str:
    """yt-dlp / ffmpeg の存在確認。yt-dlp の実行パスを返す。"""
    ytdlp = shutil.which("yt-dlp")
    missing = [n for n, p in (("yt-dlp", ytdlp), ("ffmpeg", shutil.which("ffmpeg"))) if not p]
    if missing:
        log.error("必要なコマンドが見つかりません: %s", ", ".join(missing))
        log.error("→ brew install yt-dlp ffmpeg deno を実行してください。")
        sys.exit(1)
    if not (shutil.which("deno") or shutil.which("node")):
        log.warning("deno が見つかりません。YouTube の解析に失敗する場合は brew install deno を実行してください。")
    return ytdlp  # type: ignore[return-value]


def watch_folder_candidates() -> list[Path]:
    """存在する「自動的に追加」フォルダをすべて返す(Music.app用を優先した順)。"""
    hits: list[Path] = [c for c in WATCH_FOLDER_CANDIDATES if c.is_dir()]
    if MUSIC_ROOT.is_dir():  # ライブラリの場所を変えている場合に備えて浅く探索
        for pattern in ("*/*/Automatically Add to*", "*/*/*/Automatically Add to*"):
            for hit in sorted(MUSIC_ROOT.glob(pattern)):
                if hit.is_dir() and hit not in hits:
                    hits.append(hit)
    is_music = [h for h in hits if "iTunes" not in h.name]
    return is_music + [h for h in hits if h not in is_music]


def find_watch_folder(override: str | None) -> Path:
    """ミュージック.appの「自動的に追加」フォルダを探す。無ければフォールバック。"""
    if override:
        p = Path(override).expanduser()
        p.mkdir(parents=True, exist_ok=True)
        return p
    hits = watch_folder_candidates()
    music = [h for h in hits if "iTunes" not in h.name]
    if music:
        # 複数ある場合は、ミュージック.appが最近触った(更新日時が新しい)ものを採用
        return max(music, key=lambda h: h.stat().st_mtime)
    if hits:
        log.warning("旧 iTunes 用の監視フォルダしか見つかりません。ミュージック.appを一度起動してください。")
        return hits[0]
    FALLBACK_DIR.mkdir(parents=True, exist_ok=True)
    log.warning("ミュージック.appの「自動的に追加」フォルダが見つかりませんでした。")
    log.warning("  ・ミュージック.appを一度起動するとフォルダが作成されます。")
    log.warning("  ・ライブラリを別の場所に置いている場合は --out でフォルダを指定してください。")
    log.warning("  → 今回は %s に出力します(手動でミュージック.appへドラッグしてください)。", FALLBACK_DIR)
    return FALLBACK_DIR


# ---------------------------------------------------------------------------
# yt-dlp 実行
# ---------------------------------------------------------------------------
def build_ytdlp_cmd(ytdlp: str, url: str, workdir: Path, args: argparse.Namespace) -> list[str]:
    cmd = [
        ytdlp,
        # --- 音声フォーマット -------------------------------------------------
        # YouTubeのAAC(m4a)をそのまま取得 = 再エンコードなしで劣化ゼロ。
        # m4aが無いサイトのみ最高音質を取得し AAC に変換する。
        "-f", "bestaudio[ext=m4a]/bestaudio/best",
        "-x", "--audio-format", "m4a", "--audio-quality", "0",
        # --- メタデータ ------------------------------------------------------
        "--embed-metadata",
        # アーティスト / アルバムアーティストは固定名(ARTIST_NAME)にする
        # ※ %(title&X|X)s は「常に X」を返すテンプレート(yt-dlp で定数を書く書き方)
        "--parse-metadata", f"%(title&{ARTIST_NAME}|{ARTIST_NAME})s:%(meta_artist)s",
        "--parse-metadata", f"%(title&{ARTIST_NAME}|{ARTIST_NAME})s:%(meta_album_artist)s",
        # 本来のチャンネル名は「作曲者」欄に残す(" - Topic" は除去)
        "--parse-metadata", r"%(artist,uploader,channel|)s:^(?P<meta_composer>.+?)(?: - Topic)?$",
        # アルバムは常に固定名にする(曲名や再生リスト名にすると曲ごとに別アルバムになる)
        "--parse-metadata",
        f"{const_template(getattr(args, 'album_name', None) or ALBUM_NAME)}:%(meta_album)s",
        "--parse-metadata", "%(webpage_url)s:%(meta_comment)s",
        # --- アートワーク ----------------------------------------------------
        # サムネイルはjpgで書き出し、埋め込みは後段の embed_artwork() で ffmpeg が行う
        "--write-thumbnail", "--convert-thumbnails", "jpg",
        # --- ファイル名・保存 ------------------------------------------------
        "-o", str(workdir / "%(title).150B.%(ext)s"),  # バイト単位で切り詰め(日本語対策)
        "--windows-filenames",                          # : ? * 等をサニタイズ
        "--no-playlist",               # watch?v=..&list=.. は1曲だけ(純粋な再生リストURLは全曲)
        "--download-archive", str(ARCHIVE_FILE),        # 取得済みはスキップ
        "--ignore-errors",             # 再生リスト中の非公開/削除動画をスキップして続行
        "--no-overwrites", "--no-mtime",
        "--retries", "5", "--fragment-retries", "5",
        "--sleep-requests", "0.5",     # 連続アクセスでのブロック対策
        "--newline", "--no-colors",
        # 全工程(DL→変換→タグ)を終えたファイルのパスだけを記録 = 「完成品」の判定に使う
        "--print-to-file", "after_move:%(filepath)s", str(workdir / DONE_LIST),
    ]
    if args.cookies_from_browser:
        # 「ボットではないことを確認」エラー対策: ログイン済みブラウザのCookieを利用
        cmd += ["--cookies-from-browser", args.cookies_from_browser]
    if not args.verbose:
        cmd += ["--quiet", "--progress", "--no-warnings"]
    if getattr(args, "machine_progress", False):
        # GUI 用: 進捗を解析しやすい1行形式で出力させる
        cmd += ["--progress-template",
                "download:@@P %(progress._percent_str)s|%(info.playlist_index|1)s"
                "|%(info.n_entries|1)s|%(info.title)s"]
    cmd += ["--", url]
    return cmd


DONE_LIST = "_completed.txt"
BOT_HINTS = ("sign in to confirm", "not a bot")


def run_ytdlp(cmd: list[str], timeout: int, on_line=None, cancel: threading.Event | None = None) -> int:
    """yt-dlp を実行し、出力を1行ずつ on_line(なければ標準出力)へ渡す。中止・タイムアウト対応。"""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace", bufsize=1)
    deadline = time.monotonic() + timeout
    state = {"reason": None}

    def watchdog() -> None:  # 出力が止まっていても中止/タイムアウトを効かせるための監視
        while proc.poll() is None:
            if cancel is not None and cancel.is_set():
                state["reason"] = "cancel"
            elif time.monotonic() > deadline:
                state["reason"] = "timeout"
            if state["reason"]:
                proc.terminate()
                return
            time.sleep(0.3)

    threading.Thread(target=watchdog, daemon=True).start()
    bot = False
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.rstrip("\n")
        bot = bot or any(h in line.lower() for h in BOT_HINTS)
        if on_line:
            on_line(line)
        else:
            print(line, flush=True)
    rc = proc.wait()
    if state["reason"] == "timeout":
        log.error("タイムアウトしました")
    elif state["reason"] == "cancel":
        log.warning("中止しました")
    if bot:
        log.error("YouTube にボット判定されました。YouTube にログイン済みのブラウザを"
                  "「ログイン情報 / --cookies-from-browser」で指定して再実行してください。")
    return rc


def process_url(ytdlp: str, url: str, dest_dir: Path, args: argparse.Namespace,
                on_line=None, cancel: threading.Event | None = None) -> tuple[int, bool]:
    """1つのURL(動画 or 再生リスト)を処理。(取り込んだ曲数, エラー有無) を返す。"""
    STAGING_ROOT.mkdir(parents=True, exist_ok=True)
    ARCHIVE_FILE.parent.mkdir(parents=True, exist_ok=True)  # 無いと履歴が書けず重複取り込みになる
    workdir = Path(tempfile.mkdtemp(prefix="job_", dir=STAGING_ROOT))
    imported, had_error = 0, False
    try:
        log.info("▶ 処理開始: %s", url)
        rc = run_ytdlp(build_ytdlp_cmd(ytdlp, url, workdir, args), args.timeout, on_line, cancel)
        if rc != 0:
            had_error = True
            log.warning("yt-dlp がエラーを報告しました(一部スキップの可能性): %s", url)
        # yt-dlp が完了を記録したファイルだけを対象にする(中止時も完成済みの曲は取り込む)
        done_file = workdir / DONE_LIST
        done = []
        if done_file.exists():
            for line in done_file.read_text(encoding="utf-8").splitlines():
                p = Path(line.strip())
                if line.strip() and p.exists() and p.suffix == ".m4a" and p not in done:
                    done.append(p)

        # アートワーク埋め込み(ここまで全て作業ディレクトリ内で完結)
        for f in done:
            thumb = next((t for t in workdir.glob(glob_escape(f.stem) + ".*")
                          if t.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp")), None)
            if thumb:
                embed_artwork(f, thumb, args.square_art)
            else:
                log.warning("  サムネイルが取得できませんでした(アートワークなし): %s", f.name)

        # 完成した m4a だけをミュージック.appへ(.part や処理途中のファイルは対象外)
        for f in done:
            try:
                deliver(f, dest_dir, getattr(args, "import_mode", "auto"))
                imported += 1
            except OSError as e:
                had_error = True
                if f.exists():
                    FALLBACK_DIR.mkdir(parents=True, exist_ok=True)
                    rescue = unique_path(FALLBACK_DIR / sanitize_filename(f.name))
                    shutil.move(str(f), str(rescue))
                    log.error("  ✖ 取り込みに失敗(%s)。%s に退避しました。", e, rescue)
                else:
                    log.error("  ✖ 取り込みに失敗(%s): %s", e, f.name)
        if imported == 0 and not had_error:
            log.info("  - 新規の曲はありません(取得済みのためスキップ)")
    except Exception as e:  # 想定外のエラーでもリスト全体は止めない
        had_error = True
        log.exception("想定外のエラー: %s (%s)", url, e)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return imported, had_error


_APPLESCRIPT_BLOCKED = False

ADD_SCRIPT = '''on run argv
    set f to POSIX file (item 1 of argv)
    tell application "Music"
        set t to add f
        set loc to ""
        try
            set loc to POSIX path of ((location of t) as alias)
        end try
        return (name of t) & tab & loc
    end tell
end run'''


def applescript_available() -> bool:
    return sys.platform == "darwin" and shutil.which("osascript") is not None and not _APPLESCRIPT_BLOCKED


def music_add(path: Path, timeout: int = 120) -> tuple[bool, str]:
    """ミュージック.appに直接追加する(未起動なら自動で起動)。(成否, 追加後の場所 or エラー) を返す。"""
    global _APPLESCRIPT_BLOCKED
    try:
        r = subprocess.run(["osascript", "-e", ADD_SCRIPT, str(path)],
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "ミュージック.appが応答しません(タイムアウト)"
    if r.returncode == 0 and r.stdout.strip():
        return True, r.stdout.rstrip("\n").split("\t", 1)[-1]
    err = r.stderr.strip()
    if "-1743" in err or "not allowed" in err.lower() or "許可" in err:
        _APPLESCRIPT_BLOCKED = True  # 以降は聞かずに監視フォルダ方式へ
        err = ("ミュージック.appの操作が許可されていません。システム設定 →「プライバシーとセキュリティ」"
               "→「オートメーション」で、Python(または Music Importer / ターミナル)の「ミュージック」を"
               "オンにしてください")
    return False, err or f"osascript 終了コード {r.returncode}"


def deliver(f: Path, dest_dir: Path, import_mode: str) -> bool:
    """完成したファイルをミュージック.appへ届ける。成功したら True。"""
    name = sanitize_filename(f.name)
    if import_mode in ("auto", "music") and applescript_available():
        LIBRARY_FILES_DIR.mkdir(parents=True, exist_ok=True)
        keep = unique_path(LIBRARY_FILES_DIR / name)
        shutil.move(str(f), str(keep))
        ok, info = music_add(keep)
        if ok:
            # ミュージックが Media フォルダへコピーした場合、こちらの複製は不要なので削除
            if info and Path(info).resolve() != keep.resolve():
                keep.unlink(missing_ok=True)
            log.info("  ✔ ミュージックに追加: %s", name)
            return True
        log.warning("  AppleScript での追加に失敗 → 監視フォルダ方式に切り替えます: %s", info)
        f = keep
    target = unique_path(dest_dir / name)
    shutil.move(str(f), str(target))
    log.info("  ✔ 監視フォルダへ出力: %s", target.name)
    if dest_dir == FALLBACK_DIR:
        log.warning("    ※ このフォルダはミュージック.appに監視されていません。手動でドラッグしてください。")
    return True


def glob_escape(s: str) -> str:
    return re.sub(r"([\[\]*?])", r"[\1]", s)


def embed_artwork(audio: Path, thumb: Path, square: bool) -> None:
    """ffmpeg でサムネイルをジャケット写真として m4a に埋め込む(音声は無劣化コピー)。"""
    out = audio.with_name(audio.stem + ".art.tmp.m4a")
    vf = ["-vf", "crop='min(iw,ih)':'min(iw,ih)'"] if square else []  # 中央を正方形に切り抜き
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error", "-i", str(audio), "-i", str(thumb),
        "-map", "0:a", "-map", "1:v", "-map_metadata", "0",
        "-c:a", "copy", "-c:v", "mjpeg", "-q:v", "2", *vf,
        "-disposition:v:0", "attached_pic", "-f", "ipod", str(out),
    ]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode == 0 and out.exists():
        os.replace(out, audio)
    else:
        out.unlink(missing_ok=True)
        log.warning("  アートワーク埋め込みに失敗(音声はそのまま取り込みます): %s", r.stderr.strip()[:300])


def run_batch(ytdlp: str, urls: list[str], dest_dir: Path, args: argparse.Namespace) -> int:
    total, failed = 0, []
    for i, url in enumerate(urls, 1):
        log.info("[%d/%d]", i, len(urls))
        n, err = process_url(ytdlp, url, dest_dir, args)
        total += n
        if err:
            failed.append(url)
    log.info("=" * 60)
    log.info("完了: %d 曲を取り込みました → %s", total, dest_dir)
    if failed:
        log.warning("エラーのあったURL(%d件)。詳細は %s を参照:", len(failed), LOG_FILE)
        for u in failed:
            log.warning("  %s", u)
    return 1 if failed else 0


def watch_clipboard(ytdlp: str, dest_dir: Path, args: argparse.Namespace) -> None:
    log.info("クリップボード監視中… YouTubeのURLをコピーすると自動で取り込みます(Ctrl+C で終了)")
    last = read_clipboard()  # 起動時点の内容は処理しない
    try:
        while True:
            time.sleep(1.0)
            cur = read_clipboard()
            if cur == last:
                continue
            last = cur
            urls = extract_urls(cur, CLIPBOARD_URL_PATTERN)
            if urls:
                run_batch(ytdlp, urls, dest_dir, args)
                log.info("監視を再開します…")
    except KeyboardInterrupt:
        log.info("監視を終了しました。")


FIX_SCRIPT = '''on run argv
    set a to item 1 of argv
    set ar to item 2 of argv
    set n to 0
    tell application "Music"
        set ts to (every track of library playlist 1 whose artist is ar)
        repeat with t in ts
            if (album of t) is not a then
                set album of t to a
                set n to n + 1
            end if
        end repeat
    end tell
    return n
end run'''


def fix_albums(album: str | None = None, artist: str = ARTIST_NAME) -> tuple[bool, str]:
    """ミュージックのライブラリ内で、アーティストが artist の曲のアルバム名を album に統一する。"""
    album = album or ALBUM_NAME
    if not applescript_available():
        return False, "AppleScript を使えません(macOS 以外、または許可されていません)"
    try:
        r = subprocess.run(["osascript", "-e", FIX_SCRIPT, album, artist],
                           capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        return False, "タイムアウトしました(曲数が多い場合は時間がかかります。もう一度実行してください)"
    if r.returncode == 0:
        return True, f"{r.stdout.strip() or 0} 曲のアルバム名を「{album}」に変更しました"
    return False, r.stderr.strip() or f"osascript 終了コード {r.returncode}"


# ---------------------------------------------------------------------------
# 診断
# ---------------------------------------------------------------------------
def _osa(script: str) -> tuple[bool, str]:
    try:
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=60)
        return r.returncode == 0, (r.stdout or r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)


def diagnose(saved_out: str | None = None) -> int:
    """「曲が入らない」原因を調べてログに出す。見つかった問題の数を返す。"""
    problems = 0

    def ok(msg: str, *a) -> None:
        log.info("  ✔ " + msg, *a)

    def ng(msg: str, *a) -> None:
        nonlocal problems
        problems += 1
        log.error("  ✖ " + msg, *a)

    log.info("=== 診断開始 ===")
    log.info("[1] 必要なツール")
    for tool in ("yt-dlp", "ffmpeg", "deno"):
        path = shutil.which(tool)
        if not path:
            ng("%s が見つかりません → brew install %s", tool, tool)
            continue
        flag = "-version" if tool == "ffmpeg" else "--version"
        try:
            ver = subprocess.run([path, flag], capture_output=True, text=True, timeout=20).stdout.splitlines()[0]
        except (OSError, subprocess.TimeoutExpired, IndexError):
            ver = "?"
        ok("%s: %s", tool, ver[:60])

    log.info("[2] 「自動的に追加」フォルダ")
    hits = watch_folder_candidates()
    if not hits:
        ng("見つかりません(ミュージック.appを一度起動すると作成されます)")
    chosen = find_watch_folder(None) if hits else None
    for h in hits:
        mark = "← 使用" if h == chosen else ""
        stuck = [f.name for f in h.glob("*") if f.is_file() and not f.name.startswith(".")]
        log.info("  ・%s %s", h, mark)
        if "iTunes" in h.name:
            log.warning("    旧 iTunes 用フォルダです。ミュージック.appはここを監視しません。")
        if stuck:
            ng("%d 個のファイルが取り込まれずに残っています(例: %s)。"
               "ミュージック.appが起動していないか、このフォルダを監視していません。", len(stuck), stuck[0])
        not_added = [p for p in h.glob("*") if p.is_dir() and "Not Added" in p.name]
        for na in not_added:
            files = [f.name for f in na.glob("*") if f.is_file()]
            if files:
                ng("ミュージック.appに拒否されたファイルが %d 個(%s)。例: %s", len(files), na.name, files[0])

    if saved_out:
        if Path(saved_out).expanduser() == FALLBACK_DIR or (chosen and Path(saved_out).expanduser() != chosen):
            ng("アプリの出力先が「%s」に保存されています。「自動検出」を押して直してください。", saved_out)
        else:
            ok("アプリの出力先: %s", saved_out)

    if FALLBACK_DIR.is_dir():
        left = list(FALLBACK_DIR.glob("*.m4a"))
        if left:
            ng("未取込フォルダに %d 曲あります: %s(ミュージック.appへドラッグしてください)", len(left), FALLBACK_DIR)

    if STAGING_ROOT.is_dir():
        jobs = [j for j in STAGING_ROOT.glob("job_*")]
        if jobs:
            log.warning("  作業フォルダに残骸が %d 個(強制終了の跡。削除して問題ありません): %s", len(jobs), STAGING_ROOT)

    log.info("[3] ミュージック.app")
    if sys.platform != "darwin":
        log.warning("  macOS ではないため確認をスキップ")
    else:
        running = subprocess.run(["pgrep", "-x", "Music"], capture_output=True).returncode == 0
        (ok if running else log.warning)("ミュージック.app 起動中: %s", "はい" if running else
                                          "いいえ(監視フォルダ方式では起動中しか取り込まれません)")
        good, out = _osa('tell application "Music" to count tracks of library playlist 1')
        if good:
            ok("AppleScript での操作: 許可されています(ライブラリ %s 曲)", out)
            good2, n = _osa(f'tell application "Music" to count (every track of library playlist 1 '
                            f'whose artist is "{ARTIST_NAME}")')
            ok("アーティスト「%s」の曲: %s 曲", ARTIST_NAME, n if good2 else "?")
        else:
            ng("AppleScript での操作が失敗: %s", out[:200])
            log.error("    → システム設定 →「プライバシーとセキュリティ」→「オートメーション」で"
                      "「ミュージック」をオンにしてください")

    log.info("[4] 取得履歴")
    n = len(ARCHIVE_FILE.read_text(encoding="utf-8").splitlines()) if ARCHIVE_FILE.exists() else 0
    log.info("  取得済み %d 件(%s)", n, ARCHIVE_FILE)
    log.info("  ※ 一度失敗した曲を再取得したい場合は、この履歴から該当行を削除してください")
    if LOG_FILE.exists():
        errs = [l for l in LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
                if "[ERROR]" in l and "診断" not in l and "✖" not in l][-5:]
        if errs:
            log.info("  直近のエラー:")
            for e in errs:
                log.info("    %s", e[:200])

    log.info("=== 診断終了: 問題 %d 件 ===", problems)
    return problems


# ---------------------------------------------------------------------------
# エントリポイント
# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(
        description="URL → m4a(AAC) → ミュージック.app 自動取り込み",
    )
    ap.add_argument("urls", nargs="*", help="動画/再生リストのURL(省略時: urls.txt → クリップボード)")
    ap.add_argument("--watch", action="store_true", help="クリップボードを監視し続ける")
    ap.add_argument("--out", help="出力先フォルダを手動指定(既定: 自動的に追加 フォルダ)")
    ap.add_argument("--cookies-from-browser", metavar="BROWSER",
                    help="ボット判定対策: chrome / safari / firefox / edge / brave")
    ap.add_argument("--no-square-art", dest="square_art", action="store_false",
                    help="アートワークを正方形にトリミングしない")
    ap.add_argument("--timeout", type=int, default=3600, help="1URLあたりのタイムアウト秒")
    ap.add_argument("--import-mode", choices=["auto", "music", "folder"], default="auto",
                    help="auto/music: AppleScriptでミュージックへ直接追加(失敗時は監視フォルダ) / folder: 監視フォルダのみ")
    ap.add_argument("--album", default=ALBUM_NAME, metavar="NAME",
                    help=f"全曲をまとめるアルバム名(既定: {ALBUM_NAME})")
    ap.add_argument("--fix-albums", action="store_true",
                    help=f"取り込み済みの曲(アーティスト「{ARTIST_NAME}」)のアルバム名を --album に統一する")
    ap.add_argument("--diagnose", action="store_true", help="曲が入らない原因を診断する")
    ap.add_argument("-v", "--verbose", action="store_true", help="yt-dlp の詳細ログを表示")
    args = ap.parse_args()

    setup_logging(args.verbose)
    args.album_name = args.album
    if args.fix_albums:
        good, msg = fix_albums(args.album)
        (log.info if good else log.error)(msg)
        return 0 if good else 1
    if args.diagnose:
        return 1 if diagnose() else 0
    ytdlp = check_dependencies()
    dest_dir = find_watch_folder(args.out)
    log.info("出力先: %s", dest_dir)

    if args.watch:
        watch_clipboard(ytdlp, dest_dir, args)
        return 0

    if args.urls:
        urls, source = extract_urls("\n".join(args.urls)), "コマンド引数"
    elif URLS_FILE.exists() and extract_urls(URLS_FILE.read_text(encoding="utf-8")):
        urls, source = extract_urls(URLS_FILE.read_text(encoding="utf-8")), URLS_FILE.name
    else:
        urls, source = extract_urls(read_clipboard(), CLIPBOARD_URL_PATTERN), "クリップボード"

    if not urls:
        log.error("処理するURLがありません。引数で渡すか、urls.txt に書くか、URLをコピーしてから実行してください。")
        return 1
    log.info("%s から %d 件のURLを検出しました。", source, len(urls))
    return run_batch(ytdlp, urls, dest_dir, args)


if __name__ == "__main__":
    sys.exit(main())
