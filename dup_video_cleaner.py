# -*- coding: utf-8 -*-
"""重複動画削除ソフト

選択フォルダ配下（サブフォルダ含む）の動画から重複を検出し、一覧確認のうえ削除する。
  - 完全一致（バイナリ同一）: 1つ残して削除候補に
  - 類似（画質違い等の同一内容）: 最大容量を残して削除候補に
"""

import hashlib
import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

VIDEO_EXTS = {
    ".mp4", ".avi", ".mkv", ".mov", ".wmv", ".flv", ".webm",
    ".mpg", ".mpeg", ".m4v", ".ts", ".m2ts", ".3gp", ".ogv",
    ".vob", ".asf", ".rm", ".rmvb", ".divx",
}

PARTIAL_CHUNK = 1024 * 1024      # 部分ハッシュで読む先頭/末尾のサイズ
FULL_CHUNK = 4 * 1024 * 1024     # 全体ハッシュのチャンクサイズ
FRAME_SAMPLES = 10               # 類似判定でサンプリングするフレーム数
HAMMING_THRESHOLD = 10           # 64bit dHash 1枚あたりの平均ハミング距離の閾値
DURATION_TOL_SEC = 2.0           # 再生時間の許容差（秒）
DURATION_TOL_RATIO = 0.02        # 再生時間の許容差（比率）
SIG_VERSION = 2                  # signature の計算方式バージョン（変更時にキャッシュを無効化）

# これらだけが残ったフォルダは「空」とみなす（OS が自動生成する残骸）
JUNK_FILES = {"thumbs.db", ".ds_store", "desktop.ini"}

def _cache_dir() -> Path:
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "DupVideoCleaner"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "DupVideoCleaner"
    return Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache"))) / "DupVideoCleaner"


CACHE_DIR = _cache_dir()
CACHE_FILE = CACHE_DIR / "cache.json"


def enable_windows_dpi_awareness():
    """高DPI環境でウィンドウがぼやける（ビットマップ拡大される）のを防ぐ。"""
    if sys.platform == "win32":
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass


def _is_junk(name: str) -> bool:
    return name.lower() in JUNK_FILES or name.startswith("._")


def remove_empty_dirs(dirs, root: str):
    """削除ファイルの親フォルダ群から出発し、空になったフォルダを削除する。

    残骸ファイル（JUNK_FILES / AppleDouble）のみのフォルダも「空」として
    残骸ごと削除する。空になった親フォルダへも遡るが、root 自体は削除しない。
    削除したフォルダのパスのリストを返す。
    """
    root_norm = os.path.normcase(os.path.normpath(root))
    removed = []
    for d in dirs:
        cur = os.path.normpath(d)
        while True:
            cur_norm = os.path.normcase(cur)
            if cur_norm == root_norm:
                break
            try:
                if os.path.commonpath([cur_norm, root_norm]) != root_norm:
                    break  # root 配下でないフォルダには触らない
            except ValueError:
                break  # ドライブが異なる等
            try:
                entries = list(os.scandir(cur))
                if any(e.is_dir() or not _is_junk(e.name) for e in entries):
                    break  # 中身が残っている
                for e in entries:
                    os.remove(e.path)
                os.rmdir(cur)
            except OSError:
                break  # 消せない場合は静かに中断
            removed.append(cur)
            cur = os.path.dirname(cur)
    return removed


def open_in_player(path: str):
    """OS 既定のプレーヤーでファイルを開く。"""
    try:
        if sys.platform == "win32":
            os.startfile(path)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except OSError:
        pass


# ---------------------------------------------------------------- データ構造

@dataclass
class VideoInfo:
    path: str
    size: int
    mtime: float
    partial_hash: str = ""
    full_hash: str = ""
    duration: float = -1.0
    signature: list = field(default_factory=list)  # dHash(int) のリスト


@dataclass
class DupGroup:
    kind: str            # "exact" | "similar"
    keep: VideoInfo
    delete: list         # list[VideoInfo]
    similarity: float = 100.0


class CancelledError(Exception):
    pass


# ---------------------------------------------------------------- キャッシュ

class HashCache:
    """パス+サイズ+更新日時をキーに計算結果を保存し、再スキャンを高速化する。"""

    def __init__(self):
        self.data = {}
        self.lock = threading.Lock()
        self.dirty = False
        try:
            if CACHE_FILE.exists():
                self.data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        except Exception:
            self.data = {}

    @staticmethod
    def _key(v: VideoInfo) -> str:
        return f"{v.path}|{v.size}|{v.mtime:.0f}"

    def get(self, v: VideoInfo) -> dict:
        with self.lock:
            return self.data.get(self._key(v), {})

    def update(self, v: VideoInfo, **fields):
        with self.lock:
            entry = self.data.setdefault(self._key(v), {})
            entry.update(fields)
            self.dirty = True

    def save(self):
        with self.lock:
            if not self.dirty:
                return
            try:
                CACHE_DIR.mkdir(parents=True, exist_ok=True)
                CACHE_FILE.write_text(
                    json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
                self.dirty = False
            except Exception:
                pass


# ---------------------------------------------------------------- ハッシュ計算

def partial_hash(path: str, size: int) -> str:
    h = hashlib.blake2b(digest_size=16)
    with open(path, "rb") as f:
        h.update(f.read(PARTIAL_CHUNK))
        if size > PARTIAL_CHUNK * 2:
            f.seek(-PARTIAL_CHUNK, os.SEEK_END)
            h.update(f.read(PARTIAL_CHUNK))
    return h.hexdigest()


def full_hash(path: str, cancel: threading.Event) -> str:
    h = hashlib.blake2b(digest_size=16)
    with open(path, "rb") as f:
        while True:
            if cancel.is_set():
                raise CancelledError()
            chunk = f.read(FULL_CHUNK)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def probe_duration(path: str):
    """再生時間だけを取得する（フレームのデコードなし・高速）。失敗時は None。"""
    import cv2
    cap = cv2.VideoCapture(path)
    try:
        if not cap.isOpened():
            return None
        fps = cap.get(cv2.CAP_PROP_FPS) or 0
        frame_count = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0
        if fps <= 0 or frame_count <= 0:
            return None
        return frame_count / fps
    finally:
        cap.release()


def compute_signature(path: str):
    """再生時間と、等間隔サンプルフレームの dHash 列を返す。失敗時は (None, None)。"""
    import cv2
    import numpy as np
    cap = cv2.VideoCapture(path)
    try:
        if not cap.isOpened():
            return None, None
        fps = cap.get(cv2.CAP_PROP_FPS) or 0
        frame_count = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0
        if fps <= 0 or frame_count <= 0:
            return None, None
        duration = frame_count / fps
        hashes = []
        for i in range(FRAME_SAMPLES):
            pos = frame_count * (0.05 + 0.90 * i / (FRAME_SAMPLES - 1))
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(pos))
            ok, frame = cap.read()
            if not ok or frame is None:
                hashes.append(0)
                continue
            # 先に縮小してから色変換する方が画素数が少なく速い
            small = cv2.resize(frame, (9, 8), interpolation=cv2.INTER_AREA)
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            diff = gray[:, :-1] > gray[:, 1:]
            hashes.append(int.from_bytes(np.packbits(diff).tobytes(), "big"))
        return duration, hashes
    finally:
        cap.release()


if hasattr(int, "bit_count"):  # Python 3.10+
    def hamming(a: int, b: int) -> int:
        return (a ^ b).bit_count()
else:
    def hamming(a: int, b: int) -> int:
        return bin(a ^ b).count("1")


def signature_distance(sig_a: list, sig_b: list) -> float:
    if not sig_a or not sig_b or len(sig_a) != len(sig_b):
        return 64.0
    return sum(hamming(x, y) for x, y in zip(sig_a, sig_b)) / len(sig_a)


# ---------------------------------------------------------------- Union-Find

class UnionFind:
    def __init__(self, n):
        self.parent = list(range(n))

    def find(self, x):
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


# ---------------------------------------------------------------- スキャナ本体

class Scanner:
    """バックグラウンドスレッドで動作。進捗は progress_cb(phase, done, total) で通知。"""

    def __init__(self, root_dir: str, progress_cb, cancel: threading.Event,
                 result_cb=None):
        self.root_dir = root_dir
        self.progress_cb = progress_cb
        self.result_cb = result_cb or (lambda kind, groups: None)
        self.cancel = cancel
        self.cache = HashCache()
        self.workers = max(2, (os.cpu_count() or 4))
        # ヘッダ読みや小容量読みだけの I/O バウンド処理向け（CPU をほぼ使わない）
        self.io_workers = min(32, self.workers * 4)

    def _check_cancel(self):
        if self.cancel.is_set():
            raise CancelledError()

    def run(self):
        """完全一致グループが確定した時点で result_cb("exact", ...) を即時通知し、
        その後に類似チェックを行って result_cb("similar", ...) を通知する。"""
        try:
            videos = self._collect_files()
            exact_groups, remaining = self._find_exact(videos)
            self.result_cb("exact", exact_groups)
            self.cache.save()  # ここまでの計算結果を確定保存
            similar_groups = self._find_similar(remaining)
            self.result_cb("similar", similar_groups)
            return exact_groups + similar_groups
        finally:
            self.cache.save()

    # --- フェーズ1: ファイル走査
    def _collect_files(self):
        # os.scandir の entry.stat() はディレクトリ列挙時の情報を使うため
        # ファイルごとの os.stat() より大幅に速い（特に Windows）
        videos = []
        stack = [self.root_dir]
        while stack:
            self._check_cancel()
            try:
                entries = os.scandir(stack.pop())
            except OSError:
                continue
            with entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                            continue
                        if os.path.splitext(entry.name)[1].lower() not in VIDEO_EXTS:
                            continue
                        st = entry.stat()
                    except OSError:
                        continue
                    if st.st_size == 0:
                        continue
                    videos.append(VideoInfo(path=entry.path, size=st.st_size,
                                            mtime=st.st_mtime))
                    if len(videos) % 100 == 0:
                        self.progress_cb("ファイル走査中", len(videos), 0)
        self.progress_cb("ファイル走査完了", len(videos), len(videos))
        return videos

    # --- フェーズ2: 完全一致
    def _find_exact(self, videos):
        by_size = {}
        for v in videos:
            by_size.setdefault(v.size, []).append(v)
        size_dups = [g for g in by_size.values() if len(g) > 1]

        # 部分ハッシュ
        targets = [v for g in size_dups for v in g]
        self._parallel(targets, self._calc_partial, "完全一致チェック（高速判定）",
                       workers=self.io_workers)

        by_partial = {}
        for g in size_dups:
            for v in g:
                if v.partial_hash:
                    by_partial.setdefault((v.size, v.partial_hash), []).append(v)
        partial_dups = [g for g in by_partial.values() if len(g) > 1]

        # 全体ハッシュ
        targets = [v for g in partial_dups for v in g]
        self._parallel(targets, self._calc_full, "完全一致チェック（全体ハッシュ）")

        by_full = {}
        for g in partial_dups:
            for v in g:
                if v.full_hash:
                    by_full.setdefault(v.full_hash, []).append(v)

        exact_groups = []
        exact_deleted = set()
        for g in by_full.values():
            if len(g) < 2:
                continue
            # 残す基準: パスが短い（浅い階層）→ 更新日時が古い
            g.sort(key=lambda v: (len(v.path), v.mtime))
            keep, rest = g[0], g[1:]
            exact_groups.append(DupGroup(kind="exact", keep=keep, delete=rest))
            exact_deleted.update(v.path for v in rest)

        remaining = [v for v in videos if v.path not in exact_deleted]
        return exact_groups, remaining

    def _calc_partial(self, v: VideoInfo):
        cached = self.cache.get(v)
        if "partial" in cached:
            v.partial_hash = cached["partial"]
            return
        try:
            v.partial_hash = partial_hash(v.path, v.size)
            self.cache.update(v, partial=v.partial_hash)
        except OSError:
            v.partial_hash = ""

    def _calc_full(self, v: VideoInfo):
        cached = self.cache.get(v)
        if "full" in cached:
            v.full_hash = cached["full"]
            return
        try:
            v.full_hash = full_hash(v.path, self.cancel)
            self.cache.update(v, full=v.full_hash)
        except CancelledError:
            raise
        except OSError:
            v.full_hash = ""

    # --- フェーズ3: 類似（画質違い）
    def _find_similar(self, videos):
        # まず軽い「再生時間の取得」だけを全件に行い、再生時間が近い相手が
        # 存在する動画だけを重いフレーム解析の対象にする（大量件数対策）。
        self._parallel(videos, self._calc_duration, "類似チェック（再生時間取得）",
                       workers=self.io_workers)

        with_dur = [v for v in videos if v.duration > 0]
        with_dur.sort(key=lambda v: v.duration)
        candidates = set()
        for i in range(len(with_dur) - 1):
            a, b = with_dur[i], with_dur[i + 1]
            tol = max(DURATION_TOL_SEC, a.duration * DURATION_TOL_RATIO)
            if b.duration - a.duration <= tol:
                candidates.add(id(a))
                candidates.add(id(b))
        targets = [v for v in with_dur if id(v) in candidates]

        self._parallel(targets, self._calc_signature, "類似チェック（フレーム解析）")

        valid = [v for v in targets if v.duration > 0 and v.signature]
        valid.sort(key=lambda v: v.duration)

        uf = UnionFind(len(valid))
        pair_dist = {}
        for i in range(len(valid)):
            self._check_cancel()
            a = valid[i]
            tol = max(DURATION_TOL_SEC, a.duration * DURATION_TOL_RATIO)
            for j in range(i + 1, len(valid)):
                b = valid[j]
                if b.duration - a.duration > tol:
                    break  # 時間順ソート済みなので以降は全て範囲外
                d = signature_distance(a.signature, b.signature)
                if d <= HAMMING_THRESHOLD:
                    uf.union(i, j)
                    pair_dist[(i, j)] = d
            if i % 50 == 0:
                self.progress_cb("類似チェック（比較中）", i, len(valid))

        clusters = {}
        for i in range(len(valid)):
            clusters.setdefault(uf.find(i), []).append(i)

        groups = []
        for members in clusters.values():
            if len(members) < 2:
                continue
            vids = [valid[i] for i in members]
            vids.sort(key=lambda v: (-v.size, len(v.path), v.mtime))
            keep, rest = vids[0], vids[1:]
            dists = [d for (i, j), d in pair_dist.items()
                     if i in members and j in members]
            avg = sum(dists) / len(dists) if dists else 0.0
            similarity = max(0.0, 100.0 * (1 - avg / 64.0))
            groups.append(DupGroup(kind="similar", keep=keep, delete=rest,
                                   similarity=similarity))
        return groups

    def _calc_duration(self, v: VideoInfo):
        cached = self.cache.get(v)
        if "duration" in cached:
            v.duration = cached["duration"]
            return
        try:
            duration = probe_duration(v.path)
        except Exception:
            duration = None
        v.duration = duration if duration is not None else -1.0
        self.cache.update(v, duration=v.duration)

    def _calc_signature(self, v: VideoInfo):
        cached = self.cache.get(v)
        # 計算方式が変わった旧バージョンの sig は使わず再計算する
        if "sig" in cached and cached.get("sigv") == SIG_VERSION:
            v.signature = cached["sig"]
            return
        try:
            duration, sig = compute_signature(v.path)
        except Exception:
            duration, sig = None, None
        v.signature = sig if sig is not None else []
        self.cache.update(v, sig=v.signature, sigv=SIG_VERSION)

    # --- 並列実行ヘルパ
    def _parallel(self, items, fn, phase, workers=None):
        if not items:
            return
        total = len(items)
        done = 0
        self.progress_cb(phase, 0, total)
        with ThreadPoolExecutor(max_workers=workers or self.workers) as pool:
            futures = [pool.submit(fn, v) for v in items]
            try:
                for fut in as_completed(futures):
                    self._check_cancel()
                    fut.result()
                    done += 1
                    if done % 5 == 0 or done == total:
                        self.progress_cb(phase, done, total)
                    if done % 500 == 0:
                        self.cache.save()  # 途中キャンセルしても進捗を無駄にしない
            except CancelledError:
                for f in futures:
                    f.cancel()
                self.cache.save()
                raise


# ---------------------------------------------------------------- CLI モード（テスト用）

def run_cli(folder: str):
    cancel = threading.Event()

    def cb(phase, done, total):
        print(f"  [{phase}] {done}/{total}", flush=True)

    groups = Scanner(folder, cb, cancel).run()
    print(f"\n=== 検出結果: {len(groups)} グループ ===")
    for g in groups:
        label = "完全一致" if g.kind == "exact" else f"類似 {g.similarity:.1f}%"
        print(f"[{label}]")
        print(f"  残す : {g.keep.path} ({g.keep.size:,} bytes)")
        for v in g.delete:
            print(f"  削除 : {v.path} ({v.size:,} bytes)")
    return groups


# ---------------------------------------------------------------- GUI

def format_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:,.1f} {unit}" if unit != "B" else f"{n:,.0f} B"
        n /= 1024
    return f"{n:,.1f} TB"


class App(tk.Tk):
    CHECK_ON = "☑"
    CHECK_OFF = "☐"
    KEEP_MARK = "✔ 残す"

    def __init__(self):
        super().__init__()
        self.title("重複動画削除ソフト")
        self.geometry("1000x650")
        self.minsize(760, 480)

        self.folder = tk.StringVar()
        self.status = tk.StringVar(value="フォルダを選択して「スキャン開始」を押してください")
        self.cancel_event = threading.Event()
        self.scan_thread = None
        self.msg_queue = queue.Queue()
        self.groups = []
        self.item_info = {}   # tree item id -> {"video": VideoInfo, "checked": bool, "group": DupGroup}

        self._build_ui()
        self.after(100, self._poll_queue)

    # --- UI 構築
    def _build_ui(self):
        top = ttk.Frame(self, padding=8)
        top.pack(fill="x")
        ttk.Button(top, text="フォルダ選択...", command=self.choose_folder).pack(side="left")
        ttk.Entry(top, textvariable=self.folder).pack(side="left", fill="x", expand=True, padx=8)
        self.scan_btn = ttk.Button(top, text="スキャン開始", command=self.start_scan)
        self.scan_btn.pack(side="left")
        self.cancel_btn = ttk.Button(top, text="キャンセル", command=self.cancel_scan, state="disabled")
        self.cancel_btn.pack(side="left", padx=(6, 0))

        prog = ttk.Frame(self, padding=(8, 0, 8, 4))
        prog.pack(fill="x")
        self.progressbar = ttk.Progressbar(prog, mode="determinate")
        self.progressbar.pack(fill="x")
        ttk.Label(prog, textvariable=self.status).pack(anchor="w")

        mid = ttk.Frame(self, padding=8)
        mid.pack(fill="both", expand=True)
        columns = ("size", "info")
        self.tree = ttk.Treeview(mid, columns=columns, show="tree headings")
        self.tree.heading("#0", text="ファイル（クリックでチェック切替 / ダブルクリックで再生）")
        self.tree.heading("size", text="サイズ")
        self.tree.heading("info", text="状態")
        self.tree.column("#0", width=620, stretch=True)
        self.tree.column("size", width=110, anchor="e", stretch=False)
        self.tree.column("info", width=160, anchor="w", stretch=False)
        vsb = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="left", fill="y")
        self.tree.tag_configure("keep", foreground="#008000")
        self.tree.tag_configure("group", font=("", 9, "bold"))
        self.tree.bind("<Button-1>", self._on_click)
        self.tree.bind("<Double-1>", self._on_double_click)

        bottom = ttk.Frame(self, padding=8)
        bottom.pack(fill="x")
        self.summary = tk.StringVar(value="")
        ttk.Label(bottom, textvariable=self.summary).pack(side="left")
        self.delete_btn = ttk.Button(bottom, text="🗑 削除実行", command=self.do_delete, state="disabled")
        self.delete_btn.pack(side="right")
        ttk.Button(bottom, text="すべて解除", command=lambda: self._set_all(False)).pack(side="right", padx=6)
        ttk.Button(bottom, text="すべて選択", command=lambda: self._set_all(True)).pack(side="right")

    # --- 操作
    def choose_folder(self):
        d = filedialog.askdirectory(title="スキャンするフォルダを選択")
        if d:
            self.folder.set(os.path.normpath(d))

    def start_scan(self):
        folder = self.folder.get().strip()
        if not folder or not os.path.isdir(folder):
            messagebox.showwarning("フォルダ未選択", "有効なフォルダを選択してください。")
            return
        self.cancel_event.clear()
        self.scan_btn.config(state="disabled")
        self.cancel_btn.config(state="normal")
        self.delete_btn.config(state="disabled")
        self.tree.delete(*self.tree.get_children())
        self.item_info.clear()
        self.groups = []
        self.summary.set("")
        self.scan_thread = threading.Thread(target=self._scan_worker, args=(folder,), daemon=True)
        self.scan_thread.start()

    def cancel_scan(self):
        self.cancel_event.set()
        self.status.set("キャンセル中...")

    def _scan_worker(self, folder):
        def cb(phase, done, total):
            self.msg_queue.put(("progress", phase, done, total))

        def result_cb(kind, groups):
            self.msg_queue.put(("groups", kind, groups))
        try:
            Scanner(folder, cb, self.cancel_event, result_cb).run()
            self.msg_queue.put(("done",))
        except CancelledError:
            self.msg_queue.put(("cancelled",))
        except Exception as e:
            self.msg_queue.put(("error", str(e)))

    def _poll_queue(self):
        try:
            while True:
                msg = self.msg_queue.get_nowait()
                kind = msg[0]
                if kind == "progress":
                    _, phase, done, total = msg
                    if total > 0:
                        self.progressbar.config(maximum=total, value=done)
                        self.status.set(f"{phase}: {done}/{total}")
                    else:
                        self.status.set(f"{phase}: {done} 件")
                elif kind == "groups":
                    self._append_groups(msg[1], msg[2])
                elif kind == "done":
                    self._on_scan_done()
                elif kind == "cancelled":
                    self._reset_buttons()
                    n = len(self.groups)
                    self.status.set(
                        f"キャンセルしました（検出済みの {n} グループは削除実行できます）"
                        if n else "キャンセルしました")
                elif kind == "error":
                    self._reset_buttons()
                    self.status.set("エラーが発生しました")
                    messagebox.showerror("エラー", msg[1])
        except queue.Empty:
            pass
        self.after(100, self._poll_queue)

    def _reset_buttons(self):
        self.scan_btn.config(state="normal")
        self.cancel_btn.config(state="disabled")

    # --- 結果表示（スキャン途中でも確定したグループから順次追加される）
    def _append_groups(self, kind, groups):
        for g in groups:
            self.groups.append(g)
            idx = len(self.groups)
            label = "完全一致" if g.kind == "exact" else f"類似（画質違い） 類似度{g.similarity:.0f}%"
            parent = self.tree.insert(
                "", "end", text=f"グループ{idx}【{label}】 {len(g.delete) + 1}ファイル",
                open=True, tags=("group",))
            kid = self.tree.insert(
                parent, "end", text=f"{self.KEEP_MARK}  {g.keep.path}",
                values=(format_size(g.keep.size), "残す"), tags=("keep",))
            self.item_info[kid] = {"video": g.keep, "checked": None, "group": g}
            for v in g.delete:
                did = self.tree.insert(
                    parent, "end", text=f"{self.CHECK_ON}  {v.path}",
                    values=(format_size(v.size), "削除予定"))
                self.item_info[did] = {"video": v, "checked": True, "group": g}
        if self.groups:
            self.delete_btn.config(state="normal")
        self._update_summary()
        if kind == "exact" and groups:
            self.status.set(
                f"完全一致 {len(groups)} グループを検出 — この時点で削除実行できます。"
                "類似チェックを継続中...")

    def _on_scan_done(self):
        self._reset_buttons()
        if not self.groups:
            self.status.set("スキャン完了: 重複は見つかりませんでした")
            self.progressbar.config(value=0)
            return
        n_exact = sum(1 for g in self.groups if g.kind == "exact")
        n_sim = len(self.groups) - n_exact
        self.status.set(
            f"スキャン完了: 完全一致 {n_exact} グループ / 類似 {n_sim} グループ")

    def _update_summary(self):
        files = [i for i in self.item_info.values() if i["checked"]]
        total = sum(i["video"].size for i in files)
        self.summary.set(f"削除予定: {len(files)} ファイル / 合計 {format_size(total)} 解放")

    def _on_click(self, event):
        item = self.tree.identify_row(event.y)
        if not item or item not in self.item_info:
            return
        info = self.item_info[item]
        if info["checked"] is None:  # 「残す」ファイルは切替不可
            return
        info["checked"] = not info["checked"]
        mark = self.CHECK_ON if info["checked"] else self.CHECK_OFF
        state = "削除予定" if info["checked"] else "除外"
        self.tree.item(item, text=f"{mark}  {info['video'].path}",
                       values=(format_size(info["video"].size), state))
        self._update_summary()

    def _on_double_click(self, event):
        item = self.tree.identify_row(event.y)
        if item in self.item_info:
            path = self.item_info[item]["video"].path
            if os.path.exists(path):
                open_in_player(path)

    def _set_all(self, value: bool):
        for item, info in self.item_info.items():
            if info["checked"] is None:
                continue
            info["checked"] = value
            mark = self.CHECK_ON if value else self.CHECK_OFF
            state = "削除予定" if value else "除外"
            self.tree.item(item, text=f"{mark}  {info['video'].path}",
                           values=(format_size(info["video"].size), state))
        self._update_summary()

    # --- 削除
    def do_delete(self):
        targets = [(item, info) for item, info in self.item_info.items() if info["checked"]]
        if not targets:
            messagebox.showinfo("削除対象なし", "削除対象のファイルがありません。")
            return
        total = sum(info["video"].size for _, info in targets)
        if not messagebox.askyesno(
                "削除の確認",
                f"{len(targets)} ファイル（{format_size(total)}）を完全に削除します。\n"
                "ごみ箱には入らず、元に戻せません。\n\nよろしいですか？",
                icon="warning", default="no"):
            return
        ok, failed = 0, []
        deleted_dirs = set()
        for item, info in targets:
            path = info["video"].path
            try:
                os.remove(path)
                ok += 1
                deleted_dirs.add(os.path.dirname(path))
                self.tree.delete(item)
                del self.item_info[item]
            except OSError as e:
                failed.append(f"{path}: {e.strerror}")
        # 空になったフォルダを削除（スキャン対象ルートは残す）
        removed_dirs = []
        root = self.folder.get().strip()
        if root and os.path.isdir(root):
            removed_dirs = remove_empty_dirs(deleted_dirs, root)
        # 削除対象が無くなったグループ（残す1件のみ）はツリーから除去
        for parent in self.tree.get_children(""):
            children = self.tree.get_children(parent)
            if all(self.item_info.get(c, {}).get("checked") is None for c in children):
                for c in children:
                    self.item_info.pop(c, None)
                self.tree.delete(parent)
        self._update_summary()
        dir_note = f"\n空になったフォルダ {len(removed_dirs)} 件を削除しました。" if removed_dirs else ""
        if failed:
            messagebox.showwarning(
                "削除完了（一部失敗）",
                f"削除成功: {ok} 件 / 失敗: {len(failed)} 件{dir_note}\n\n" + "\n".join(failed[:10]))
        else:
            messagebox.showinfo("削除完了", f"{ok} ファイルを削除しました。{dir_note}")
        if not self.tree.get_children(""):
            self.delete_btn.config(state="disabled")
            self.status.set("すべての重複を処理しました")


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--cli":
        run_cli(sys.argv[2])
        return
    enable_windows_dpi_awareness()
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()
