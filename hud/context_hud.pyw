#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Antigravity 桌面边角迷你置顶胶囊 HUD（类 Codex / ZCode 上下文悬浮条）。

特性：
- 零第三方依赖，纯 Python 标准库 + Tkinter。
- 支持 `--self-test` 参数：立即扫描活跃会话并输出精确 JSON 后退出。
- 左键拖拽记住坐标（支持多显示器）；单击展开/收起详情面板（含最近趋势柱、一键复制 `/compact`、切换上限、智能前台跟随）。
- 自绘深色右键菜单：开启状态始终清晰显示亮绿色 `✓` 勾选标记，不依赖系统主题。
"""

from __future__ import annotations

import ctypes
import json
import math
import os
import re
import sys
import tkinter as tk
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
RUNTIME_DIR = PLUGIN_ROOT / ".runtime"
POS_FILE = RUNTIME_DIR / "hud_pos.json"
ID_RE = re.compile(r"^[0-9a-f-]{8,}$", re.I)

LIMIT_PRESETS = [0, 128_000, 200_000, 500_000, 1_000_000, 2_000_000]

# Windows API 强类型声明（防止 64 位 Python 下 HWND / HANDLE 被默认 c_int 截断）
_MUTEX_HANDLE = None
_WIN32_READY = False
if os.name == "nt":
    try:
        from ctypes import wintypes

        _user32 = ctypes.WinDLL("user32", use_last_error=True)
        _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        _user32.GetForegroundWindow.argtypes = []
        _user32.GetForegroundWindow.restype = wintypes.HWND

        _user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        _user32.GetAncestor.restype = wintypes.HWND

        _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        _user32.GetWindowTextLengthW.restype = ctypes.c_int

        _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        _user32.GetWindowTextW.restype = ctypes.c_int

        _user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.DWORD),
        ]
        _user32.GetWindowThreadProcessId.restype = wintypes.DWORD

        _user32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        _user32.SetWindowPos.restype = wintypes.BOOL

        _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        _user32.GetSystemMetrics.restype = ctypes.c_int

        class _MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD),
            ]

        _MONITORENUMPROC = ctypes.WINFUNCTYPE(
            wintypes.BOOL,
            wintypes.HMONITOR,
            wintypes.HDC,
            ctypes.POINTER(wintypes.RECT),
            wintypes.LPARAM,
        )

        _user32.EnumDisplayMonitors.argtypes = [
            wintypes.HDC,
            ctypes.POINTER(wintypes.RECT),
            _MONITORENUMPROC,
            wintypes.LPARAM,
        ]
        _user32.EnumDisplayMonitors.restype = wintypes.BOOL

        _user32.GetMonitorInfoW.argtypes = [
            wintypes.HMONITOR,
            ctypes.POINTER(_MONITORINFO),
        ]
        _user32.GetMonitorInfoW.restype = wintypes.BOOL

        _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        _kernel32.OpenProcess.restype = wintypes.HANDLE

        _kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

        _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        _kernel32.CloseHandle.restype = wintypes.BOOL

        _kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        _kernel32.CreateMutexW.restype = wintypes.HANDLE

        _WIN32_READY = True
    except Exception:
        _WIN32_READY = False

GA_ROOT = 2
GA_ROOTOWNER = 3
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040


def _app_data_dir() -> Path:
    env = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if env:
        return Path(env)
    return Path.home() / ".gemini" / "antigravity"


def _load_config() -> dict:
    defaults = {
        "warn_ratio": 0.75,
        "comfort_tokens": 300_000,
        "model_limits": {
            "claude": 200_000,
            "gemini": 1_000_000,
            "deepseek": 1_000_000,
            "default": 1_000_000,
        },
    }
    cfg_path = PLUGIN_ROOT / "config.json"
    try:
        if cfg_path.is_file():
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                defaults.update({k: v for k, v in loaded.items() if k != "model_limits"})
                if isinstance(loaded.get("model_limits"), dict):
                    defaults["model_limits"].update(loaded["model_limits"])
    except Exception:
        pass
    return defaults


def _resolve_limit(model: str, cfg: dict, override: int = 0) -> int:
    if override > 0:
        return override
    lower = (model or "").lower()
    limits = cfg.get("model_limits", {})
    for k, v in limits.items():
        if k != "default" and k.lower() in lower:
            try:
                return max(1, int(v))
            except Exception:
                pass
    try:
        return max(1, int(limits.get("default", 1_000_000)))
    except Exception:
        return 1_000_000


def fmt_tok(n: int) -> str:
    if n >= 1_000_000:
        v = n / 1_000_000.0
        return f"{v:.1f}M" if v < 10 else f"{v:.0f}M"
    if n >= 1_000:
        v = n / 1_000.0
        return f"{v:.1f}K" if v < 100 else f"{v:.0f}K"
    return str(int(n))


def _read_active_state() -> dict | None:
    app_data = _app_data_dir()
    candidates = []
    plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    if plugin_data:
        candidates.append(Path(plugin_data) / "active_state.json")
    candidates.extend(
        [
            RUNTIME_DIR / "active_state.json",
            app_data / "plugin_data" / "context-window" / "active_state.json",
        ]
    )
    best = None
    for p in candidates:
        try:
            if not p.is_file():
                continue
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if not best or float(data.get("updatedTs", 0)) > float(best.get("updatedTs", 0)):
                    best = data
        except Exception:
            pass
    return best


def _find_latest_transcript() -> tuple[str, Path] | None:
    brain = _app_data_dir() / "brain"
    latest_mtime = -1.0
    latest_pair: tuple[str, Path] | None = None
    if brain.is_dir():
        try:
            for ent in brain.iterdir():
                if not ent.is_dir() or not ID_RE.match(ent.name):
                    continue
                tp = ent / ".system_generated" / "logs" / "transcript.jsonl"
                try:
                    st = tp.stat()
                    if st.st_mtime > latest_mtime:
                        latest_mtime = st.st_mtime
                        latest_pair = (ent.name, tp)
                except Exception:
                    pass
        except Exception:
            pass

    active = _read_active_state()
    if active and ID_RE.match(str(active.get("activeConversationId", ""))):
        cid = str(active["activeConversationId"])
        tp_raw = str(active.get("activeTranscriptPath") or "").strip()
        default_tp = brain / cid / ".system_generated" / "logs" / "transcript.jsonl"
        tp = default_tp
        if tp_raw:
            cand = Path(tp_raw)
            # 接受 Hook 显式保存的合法 .jsonl 路径（避免依赖路径命名或 Windows 大小写）
            if cand.suffix.lower() == ".jsonl" and cand.is_file():
                tp = cand
        try:
            act_ts = float(active.get("updatedTs", 0))
            if latest_pair is None or act_ts >= latest_mtime - 2.0:
                return (cid, tp)
        except Exception:
            pass
    return latest_pair


def _safe_nonneg_int(val) -> int | None:
    if val is None or val == "":
        return 0
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val >= 0 else None
    if isinstance(val, float):
        return int(round(val)) if (math.isfinite(val) and val >= 0) else None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return 0
        try:
            f = float(s)
        except Exception:
            return None
        return int(round(f)) if (math.isfinite(f) and f >= 0) else None
    return None


def parse_transcript_snapshot_result(
    conv_id: str, path: Path, limit_override: int = 0
) -> tuple[str, dict | None]:
    """读取并解析会话日志，明确区分 ('ok', snap) / ('empty', None) / ('error', None)。"""
    try:
        st = path.stat()
    except FileNotFoundError:
        return ("empty", None)
    except Exception:
        return ("error", None)

    cfg = _load_config()
    size = st.st_size
    tail_bytes = 524_288  # 512 KB 尾部扫描，兼顾趋势图与速度
    try:
        with path.open("rb") as f:
            if size > tail_bytes:
                f.seek(size - tail_bytes)
                raw = f.read().decode("utf-8", errors="replace")
                lines = raw.splitlines()[1:]
            else:
                raw = f.read().decode("utf-8", errors="replace")
                lines = raw.splitlines()
    except FileNotFoundError:
        return ("empty", None)
    except Exception:
        return ("error", None)

    def _extract(raw_lines: list[str]) -> list[dict]:
        out = []
        for line in raw_lines:
            if '"input_tokens"' not in line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if not isinstance(obj, dict) or "input_tokens" not in obj:
                continue
            if obj.get("type") not in ("PLANNER_RESPONSE", "CHECKPOINT"):
                continue
            uncached = _safe_nonneg_int(obj.get("input_tokens"))
            cached = _safe_nonneg_int(obj.get("cache_read_tokens"))
            out_tok = _safe_nonneg_int(obj.get("output_tokens"))
            if uncached is None or cached is None or out_tok is None:
                continue
            prompt = uncached + cached
            out.append(
                {
                    "stepIndex": obj.get("step_index", len(out)),
                    "type": obj.get("type"),
                    "model": obj.get("model") or "auto",
                    "usedTokens": prompt + out_tok,
                    "promptTokens": prompt,
                    "uncachedInputTokens": uncached,
                    "cacheReadTokens": cached,
                    "outputTokens": out_tok,
                    "cacheHitRate": (cached / prompt) if prompt > 0 else 0.0,
                }
            )
        return out

    entries = _extract(lines)
    if not entries and size > tail_bytes:
        try:
            entries = _extract(path.read_text(encoding="utf-8", errors="replace").splitlines())
        except FileNotFoundError:
            return ("empty", None)
        except Exception:
            return ("error", None)

    if not entries:
        return ("empty", None)

    last = entries[-1]
    model = str(last["model"])
    limit_tok = _resolve_limit(model, cfg, limit_override)
    used_tok = int(last["usedTokens"])
    return (
        "ok",
        {
            "conversationId": conv_id,
            "transcriptPath": str(path),
            "mtime": st.st_mtime,
            "size": st.st_size,
            "model": model,
            "usedTokens": used_tok,
            "limitTokens": limit_tok,
            "usageRatio": used_tok / float(limit_tok),
            "uncachedInputTokens": last["uncachedInputTokens"],
            "cacheReadTokens": last["cacheReadTokens"],
            "outputTokens": last["outputTokens"],
            "cacheHitRate": last["cacheHitRate"],
            "isPostCheckpoint": last["type"] == "CHECKPOINT",
            "warnRatio": float(cfg.get("warn_ratio", 0.75)),
            "comfortTokens": int(cfg.get("comfort_tokens", 300_000)),
            "recentSteps": entries[-10:],
        },
    )


def parse_transcript_snapshot(conv_id: str, path: Path, limit_override: int = 0) -> dict | None:
    _status, snap = parse_transcript_snapshot_result(conv_id, path, limit_override)
    return snap


def collect_self_test() -> dict:
    pair = _find_latest_transcript()
    if not pair:
        return {"ok": False, "error": "no_transcript_found"}
    conv_id, tp = pair
    snap = parse_transcript_snapshot(conv_id, tp)
    if not snap:
        return {"ok": False, "conversationId": conv_id, "error": "no_token_entries"}
    return {"ok": True, "snapshot": snap}


def _query_process_name_by_pid(pid: int) -> str:
    """根据 PID 查询可执行文件名（小写），64 位安全。"""
    if not _WIN32_READY or pid <= 0:
        return ""
    handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        exe_buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(exe_buf))
        if _kernel32.QueryFullProcessImageNameW(handle, 0, exe_buf, ctypes.byref(size)):
            return Path(exe_buf.value).name.lower()
    except Exception:
        pass
    finally:
        try:
            _kernel32.CloseHandle(handle)
        except Exception:
            pass
    return ""


def _window_title(hwnd: int) -> str:
    if not _WIN32_READY or not hwnd:
        return ""
    try:
        length = _user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 2)
        _user32.GetWindowTextW(hwnd, buf, length + 2)
        return buf.value or ""
    except Exception:
        return ""


def _window_pid(hwnd: int) -> int:
    if not _WIN32_READY or not hwnd:
        return 0
    try:
        pid_val = wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
        return int(pid_val.value)
    except Exception:
        return 0


def _foreground_info() -> tuple[set[int], set[str], list[str]]:
    """返回前台窗口及其根属主窗口的 (pids, exe_names_lower, titles)。"""
    pids: set[int] = set()
    exes: set[str] = set()
    titles: list[str] = []
    if not _WIN32_READY:
        return pids, exes, titles
    try:
        hwnd = _user32.GetForegroundWindow()
        if not hwnd:
            return pids, exes, titles
        candidates = [hwnd]
        for flag in (GA_ROOT, GA_ROOTOWNER):
            anc = _user32.GetAncestor(hwnd, flag)
            if anc and anc not in candidates:
                candidates.append(anc)
        for h in candidates:
            t = _window_title(h)
            if t:
                titles.append(t)
            p = _window_pid(h)
            if p:
                pids.add(p)
                name = _query_process_name_by_pid(p)
                if name:
                    exes.add(name)
    except Exception:
        pass
    return pids, exes, titles


def _monitor_work_areas(root: tk.Tk) -> list[tuple[int, int, int, int]]:
    """返回所有当前在线显示器的实际工作区列表 [(left, top, right, bottom), ...]。"""
    areas: list[tuple[int, int, int, int]] = []
    if _WIN32_READY:
        try:
            def _cb(hmon, _hdc, _lprect, _lparam):
                mi = _MONITORINFO()
                mi.cbSize = ctypes.sizeof(_MONITORINFO)
                if _user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                    r = mi.rcWork
                    if r.right > r.left and r.bottom > r.top:
                        areas.append((int(r.left), int(r.top), int(r.right), int(r.bottom)))
                return True

            _user32.EnumDisplayMonitors(None, None, _MONITORENUMPROC(_cb), 0)
        except Exception:
            areas = []
    if not areas:
        areas.append((0, 0, root.winfo_screenwidth(), root.winfo_screenheight()))
    return areas


def _is_rect_visible_on_monitors(
    x: int,
    y: int,
    w: int,
    h: int,
    areas: list[tuple[int, int, int, int]],
    min_vis_w: int = 80,
    min_vis_h: int = 24,
) -> bool:
    """检查窗口矩形是否与至少一个真实显示器工作区存在足够可见的相交区域。"""
    x2 = x + max(1, w)
    y2 = y + max(1, h)
    for left, top, right, bottom in areas:
        ix = min(x2, right) - max(x, left)
        iy = min(y2, bottom) - max(y, top)
        if ix >= min_vis_w and iy >= min_vis_h:
            return True
    return False


def _work_area_for_point(
    px: int,
    py: int,
    areas: list[tuple[int, int, int, int]],
) -> tuple[int, int, int, int]:
    """返回包含点 (px, py) 的显示器工作区；若不在任何屏内则选最近工作区。"""
    for area in areas:
        left, top, right, bottom = area
        if left <= px < right and top <= py < bottom:
            return area
    best = areas[0]
    best_dist = float("inf")
    for area in areas:
        left, top, right, bottom = area
        dx = 0 if left <= px <= right else min(abs(px - left), abs(px - right))
        dy = 0 if top <= py <= bottom else min(abs(py - top), abs(py - bottom))
        d2 = dx * dx + dy * dy
        if d2 < best_dist:
            best_dist = d2
            best = area
    return best


def _set_win32_topmost_noactivate(widget: tk.Misc) -> None:
    """在 Windows 下强制置顶并显示，不抢占当前应用输入焦点。"""
    if not _WIN32_READY:
        return
    try:
        widget.update_idletasks()
        raw_id = widget.winfo_id()
        hwnd = _user32.GetAncestor(raw_id, GA_ROOT) or raw_id
        _user32.SetWindowPos(
            hwnd,
            wintypes.HWND(-1),  # HWND_TOPMOST
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
        )
    except Exception:
        pass


class ContextHudApp:
    def __init__(self) -> None:
        self.root = tk.Tk()
        self.root.title("Antigravity Context HUD")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", 0.93)
        self.root.configure(bg="#181b22")

        self.smart_hide = False
        self._hidden = False
        self._pos = self._default_pos()
        self.limit_idx = 0
        self.last_sig: tuple[str, float, int, int] | None = None
        self.last_snap: dict | None = None
        self.detail_win: tk.Toplevel | None = None
        self.menu_win: tk.Toplevel | None = None
        self._drag_start = (0, 0)
        self._win_start = (0, 0)
        self._moved = False

        # 主胶囊外框
        self.frame = tk.Frame(
            self.root,
            bg="#181b22",
            highlightbackground="#343b4a",
            highlightthickness=1,
            bd=0,
        )
        self.frame.pack(fill="both", expand=True)

        top = tk.Frame(self.frame, bg="#181b22", padx=10, pady=5)
        top.pack(fill="x")

        self.lbl_icon = tk.Label(
            top, text="🌿", bg="#181b22", fg="#34d399", font=("Segoe UI Emoji", 10)
        )
        self.lbl_icon.pack(side="left", padx=(0, 5))

        self.lbl_main = tk.Label(
            top,
            text="等待对话…",
            bg="#181b22",
            fg="#eef2f7",
            font=("Consolas", 10, "bold"),
        )
        self.lbl_main.pack(side="left")

        self.lbl_cache = tk.Label(
            top,
            text="",
            bg="#181b22",
            fg="#38bdf8",
            font=("Consolas", 9),
        )
        self.lbl_cache.pack(side="right", padx=(8, 0))

        # 底部 3px 进度条
        self.bar_canvas = tk.Canvas(
            self.frame, height=3, bg="#262b36", highlightthickness=0, bd=0
        )
        self.bar_canvas.pack(fill="x", side="bottom")
        self.bar_rect = self.bar_canvas.create_rectangle(0, 0, 0, 3, fill="#34d399", width=0)

        for w in (self.frame, top, self.lbl_icon, self.lbl_main, self.lbl_cache, self.bar_canvas):
            w.bind("<ButtonPress-1>", self._on_press)
            w.bind("<B1-Motion>", self._on_drag)
            w.bind("<ButtonRelease-1>", self._on_release)
            w.bind("<Button-3>", self._on_right_click)

        self._load_position()
        self.root.after(80, self._data_tick)
        self.root.after(200, self._visibility_tick)

    def _default_pos(self) -> tuple[int, int]:
        sw = self.root.winfo_screenwidth()
        return (max(20, sw - 295), 42)

    def _load_position(self) -> None:
        x, y = self._default_pos()
        try:
            if POS_FILE.is_file():
                d = json.loads(POS_FILE.read_text(encoding="utf-8"))
                self.smart_hide = bool(d.get("smart_hide", False))
                px, py = int(d.get("x", x)), int(d.get("y", y))
                self.root.update_idletasks()
                hw = max(220, self.root.winfo_reqwidth())
                hh = max(32, self.root.winfo_reqheight())
                areas = _monitor_work_areas(self.root)
                if _is_rect_visible_on_monitors(px, py, hw, hh, areas):
                    x, y = px, py
        except Exception:
            pass
        self._pos = (x, y)
        self.root.geometry(f"+{x}+{y}")

    def _save_position(self) -> None:
        try:
            if not self._hidden and self.root.state() != "withdrawn":
                cx, cy = self.root.winfo_x(), self.root.winfo_y()
                hw = max(220, self.root.winfo_width() or self.root.winfo_reqwidth())
                hh = max(32, self.root.winfo_height() or self.root.winfo_reqheight())
                areas = _monitor_work_areas(self.root)
                if _is_rect_visible_on_monitors(cx, cy, hw, hh, areas, min_vis_w=40, min_vis_h=20):
                    self._pos = (cx, cy)
            RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
            POS_FILE.write_text(
                json.dumps(
                    {
                        "x": self._pos[0],
                        "y": self._pos[1],
                        "smart_hide": self.smart_hide,
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        except Exception:
            pass

    def reset_position(self) -> None:
        x, y = self._default_pos()
        self._pos = (x, y)
        self.root.geometry(f"+{x}+{y}")
        self._save_position()
        if self.detail_win is not None:
            self._position_detail()

    def toggle_smart_hide(self) -> None:
        self.smart_hide = not self.smart_hide
        self._save_position()
        if not self.smart_hide:
            self._show_hud()
        if self.detail_win is not None:
            self._render_detail()

    def copy_compact(self) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append("/compact")
        self.lbl_cache.configure(text="已复制!", fg="#34d399")
        self.root.after(1200, self.force_refresh)

    def force_refresh(self) -> None:
        self.last_sig = None
        self._refresh_data()

    def quit_app(self) -> None:
        self._close_menu()
        self._save_position()
        self.root.destroy()

    def _on_press(self, event: tk.Event) -> None:
        self._close_menu()
        self._drag_start = (event.x_root, event.y_root)
        self._win_start = (self.root.winfo_x(), self.root.winfo_y())
        self._moved = False

    def _on_drag(self, event: tk.Event) -> None:
        dx = event.x_root - self._drag_start[0]
        dy = event.y_root - self._drag_start[1]
        if abs(dx) >= 4 or abs(dy) >= 4:
            self._moved = True
        if self._moved:
            nx, ny = self._win_start[0] + dx, self._win_start[1] + dy
            self._pos = (nx, ny)
            self.root.geometry(f"+{nx}+{ny}")
            if self.detail_win is not None:
                self._position_detail()

    def _on_release(self, _event: tk.Event) -> None:
        if self._moved:
            self._save_position()
        else:
            self._toggle_detail()

    # ---------- 自绘深色右键菜单（亮绿 ✓ 常显，解决 Windows 原生菜单暗色下看不清对钩的问题） ----------
    def _close_menu(self) -> None:
        if self.menu_win is not None:
            try:
                self.menu_win.destroy()
            except Exception:
                pass
            self.menu_win = None

    def _on_menu_focus_out(self, _event: tk.Event) -> None:
        def _check() -> None:
            if self.menu_win is None:
                return
            try:
                focused = self.menu_win.focus_get()
                if focused is None or focused.winfo_toplevel() != self.menu_win:
                    self._close_menu()
            except Exception:
                self._close_menu()

        self.root.after(30, _check)

    def _on_right_click(self, event: tk.Event) -> None:
        self._close_menu()

        menu = tk.Toplevel(self.root)
        menu.overrideredirect(True)
        menu.attributes("-topmost", True)
        menu.attributes("-alpha", 0.97)
        menu.configure(bg="#1d212a", highlightbackground="#3b4354", highlightthickness=1)
        self.menu_win = menu

        body = tk.Frame(menu, bg="#1d212a", padx=4, pady=4)
        body.pack(fill="both", expand=True)

        def add_item(
            label: str,
            action,
            checked: bool | None = None,
            fg: str = "#eef2f7",
        ) -> None:
            row = tk.Frame(body, bg="#1d212a", cursor="hand2")
            row.pack(fill="x", pady=1)

            mark_text = "✓" if checked is True else ""
            mark_fg = "#34d399" if checked is True else "#64748b"
            lbl_mark = tk.Label(
                row,
                text=mark_text,
                width=2,
                anchor="center",
                bg="#1d212a",
                fg=mark_fg,
                font=("Segoe UI", 10, "bold"),
                cursor="hand2",
            )
            lbl_mark.pack(side="left", padx=(4, 2), pady=4)

            lbl_text = tk.Label(
                row,
                text=label,
                anchor="w",
                bg="#1d212a",
                fg=fg,
                font=("Microsoft YaHei UI", 9),
                padx=2,
                pady=4,
                cursor="hand2",
            )
            lbl_text.pack(side="left", fill="x", expand=True, padx=(0, 10))

            def on_enter(_e) -> None:
                for w in (row, lbl_mark, lbl_text):
                    w.configure(bg="#2b3242")

            def on_leave(_e) -> None:
                for w in (row, lbl_mark, lbl_text):
                    w.configure(bg="#1d212a")

            def on_click(_e) -> None:
                self._close_menu()
                action()

            for w in (row, lbl_mark, lbl_text):
                w.bind("<Enter>", on_enter)
                w.bind("<Leave>", on_leave)
                w.bind("<ButtonRelease-1>", on_click)

        def add_sep() -> None:
            tk.Frame(body, height=1, bg="#2f3646").pack(fill="x", padx=6, pady=4)

        add_item("立即刷新", self.force_refresh)
        add_item("复制 /compact", self.copy_compact)
        add_item(
            "智能隐身（仅Antigravity前台显示）",
            self.toggle_smart_hide,
            checked=self.smart_hide,
        )
        add_item("重置悬浮窗到右上角", self.reset_position)
        add_sep()
        add_item("退出悬浮窗", self.quit_app, fg="#f87171")

        menu.update_idletasks()
        mw = menu.winfo_reqwidth()
        mh = menu.winfo_reqheight()
        vl, vt, vr, vb = _work_area_for_point(
            event.x_root, event.y_root, _monitor_work_areas(self.root)
        )
        mx = event.x_root
        my = event.y_root
        if mx + mw > vr - 6:
            mx = max(vl + 6, vr - mw - 6)
        if my + mh > vb - 6:
            my = max(vt + 6, my - mh)
        menu.geometry(f"+{mx}+{my}")

        menu.bind("<Escape>", lambda _e: self._close_menu())
        menu.bind("<FocusOut>", self._on_menu_focus_out)
        menu.lift()
        menu.focus_force()

    def _position_detail(self) -> None:
        if self.detail_win is None:
            return
        self.root.update_idletasks()
        self.detail_win.update_idletasks()
        rx = self.root.winfo_x()
        ry = self.root.winfo_y()
        x = rx
        y = ry + self.root.winfo_height() + 4
        dw = max(280, self.detail_win.winfo_reqwidth())
        dh = max(140, self.detail_win.winfo_reqheight())
        vl, vt, vr, vb = _work_area_for_point(rx, ry, _monitor_work_areas(self.root))
        if x + dw > vr - 8:
            x = max(vl + 8, vr - dw - 8)
        if y + dh > vb - 8:
            y = max(vt + 8, ry - dh - 4)
        self.detail_win.geometry(f"+{x}+{y}")

    def _toggle_detail(self) -> None:
        if self.detail_win is not None:
            self.detail_win.destroy()
            self.detail_win = None
            return
        win = tk.Toplevel(self.root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.attributes("-alpha", 0.96)
        win.configure(bg="#1d212a", highlightbackground="#343b4a", highlightthickness=1)
        self.detail_win = win
        self._render_detail()
        self._position_detail()

    def _cycle_limit(self) -> None:
        self.limit_idx = (self.limit_idx + 1) % len(LIMIT_PRESETS)
        self.force_refresh()

    def _render_detail(self) -> None:
        if self.detail_win is None:
            return
        for child in self.detail_win.winfo_children():
            child.destroy()

        snap = self.last_snap
        box = tk.Frame(self.detail_win, bg="#1d212a", padx=12, pady=10, width=280)
        box.pack(fill="both", expand=True)

        if not snap:
            tk.Label(box, text="暂无活跃会话上下文记录", bg="#1d212a", fg="#9aa3b2", font=("Microsoft YaHei UI", 9)).pack(anchor="w")
        else:
            pct = snap["usageRatio"] * 100.0
            tk.Label(box, text=f"模型: {snap['model']}", bg="#1d212a", fg="#eef2f7", font=("Consolas", 9, "bold")).pack(anchor="w")
            tk.Label(
                box,
                text=f"占用: {fmt_tok(snap['usedTokens'])} / {fmt_tok(snap['limitTokens'])} ({pct:.1f}%)",
                bg="#1d212a",
                fg="#34d399" if pct < 50 else ("#f59e0b" if pct < 75 else "#f87171"),
                font=("Consolas", 9),
            ).pack(anchor="w", pady=(3, 0))
            tk.Label(
                box,
                text=f"缓存: {fmt_tok(snap['cacheReadTokens'])} ({snap['cacheHitRate']*100:.0f}%)  新增: {fmt_tok(snap['uncachedInputTokens'])}  输出: {fmt_tok(snap['outputTokens'])}",
                bg="#1d212a",
                fg="#9aa3b2",
                font=("Microsoft YaHei UI", 8),
            ).pack(anchor="w", pady=(2, 6))

            if snap.get("isPostCheckpoint"):
                tk.Label(box, text="✨ 刚刚执行 /compact，下轮发消息后更新", bg="#1d212a", fg="#c084fc", font=("Microsoft YaHei UI", 8)).pack(anchor="w", pady=(0, 6))

            # 最近 10 步微缩柱状图
            steps = snap.get("recentSteps", [])
            if steps:
                c = tk.Canvas(box, width=246, height=38, bg="#151820", highlightthickness=0)
                c.pack(pady=(0, 8))
                max_t = max(1, max((s["usedTokens"] for s in steps), default=1))
                bw = 20
                gap = 4
                for i, s in enumerate(steps):
                    x0 = 6 + i * (bw + gap)
                    bh = max(3, int((s["usedTokens"] / max_t) * 30))
                    color = "#c084fc" if s["type"] == "CHECKPOINT" else "#34d399"
                    c.create_rectangle(x0, 35 - bh, x0 + bw, 35, fill=color, width=0)

        btn_row = tk.Frame(box, bg="#1d212a")
        btn_row.pack(fill="x")
        preset_lbl = "自动上限" if LIMIT_PRESETS[self.limit_idx] == 0 else fmt_tok(LIMIT_PRESETS[self.limit_idx])
        tk.Button(
            btn_row, text=f"上限:{preset_lbl}", command=self._cycle_limit,
            bg="#262b36", fg="#eef2f7", bd=0, padx=7, pady=3, font=("Microsoft YaHei UI", 8), cursor="hand2"
        ).pack(side="left", padx=(0, 4))
        tk.Button(
            btn_row, text="复制 /compact", command=self.copy_compact,
            bg="#262b36", fg="#34d399", bd=0, padx=7, pady=3, font=("Microsoft YaHei UI", 8), cursor="hand2"
        ).pack(side="left", padx=(0, 4))
        tk.Button(
            btn_row,
            text="✓ 智能隐身" if self.smart_hide else "智能隐身:关",
            command=self.toggle_smart_hide,
            bg="#262b36",
            fg="#34d399" if self.smart_hide else "#9aa3b2",
            bd=0,
            padx=7,
            pady=3,
            font=("Microsoft YaHei UI", 8),
            cursor="hand2",
        ).pack(side="left", padx=(0, 4))
        tk.Button(
            btn_row, text="退出", command=self.quit_app,
            bg="#262b36", fg="#f87171", bd=0, padx=7, pady=3, font=("Microsoft YaHei UI", 8), cursor="hand2"
        ).pack(side="right")

    def _reset_empty_ui(self, label: str = "等待首笔账单…") -> None:
        self.last_snap = None
        self.lbl_icon.configure(fg="#34d399")
        self.lbl_main.configure(text=label)
        self.lbl_cache.configure(text="", fg="#38bdf8")
        self.bar_canvas.coords(self.bar_rect, 0, 0, 0, 3)
        self.bar_canvas.itemconfig(self.bar_rect, fill="#34d399")
        if self.detail_win is not None:
            self._render_detail()
            self._position_detail()

    def _refresh_data(self) -> None:
        pair = _find_latest_transcript()
        if not pair:
            if self.last_snap is not None or self.last_sig is not None:
                self.last_sig = None
                self._reset_empty_ui("等待对话…")
            return
        conv_id, tp = pair
        limit_ov = LIMIT_PRESETS[self.limit_idx]
        try:
            st = tp.stat()
            sig = (conv_id, st.st_mtime, st.st_size, limit_ov)
        except FileNotFoundError:
            sig = (conv_id, -1.0, -1, limit_ov)
            if sig != self.last_sig:
                self.last_sig = sig
                self._reset_empty_ui("等待首笔账单…")
            return
        except Exception:
            # 短暂共享读锁等 OSError 时不缓存签名，留待下轮自动重试
            return

        if sig == self.last_sig:
            return
        status, snap = parse_transcript_snapshot_result(conv_id, tp, limit_ov)
        if status == "error":
            # 遇到短暂文件共享冲突等读取失败时不缓存 sig，保持现状并在下次轮询自动重试
            return
        if status != "ok" or not snap:
            self.last_sig = sig
            self._reset_empty_ui("等待首笔账单…")
            return
        self.last_sig = sig
        self.last_snap = snap

        ratio = snap["usageRatio"]
        pct = ratio * 100.0
        color = "#f87171" if ratio >= snap["warnRatio"] else ("#f59e0b" if ratio >= 0.5 else "#34d399")
        self.lbl_icon.configure(fg=color)
        self.lbl_main.configure(text=f"{fmt_tok(snap['usedTokens'])} / {fmt_tok(snap['limitTokens'])} ({pct:.1f}%)")
        cp_tag = " ✨" if snap.get("isPostCheckpoint") else ""
        self.lbl_cache.configure(text=f"⚡{snap['cacheHitRate']*100:.0f}%{cp_tag}", fg="#c084fc" if cp_tag else "#38bdf8")

        self.root.update_idletasks()
        cw = max(self.bar_canvas.winfo_width(), 220)
        fill_w = max(2, int(min(1.0, ratio) * cw))
        self.bar_canvas.coords(self.bar_rect, 0, 0, fill_w, 3)
        self.bar_canvas.itemconfig(self.bar_rect, fill=color)

        if self.detail_win is not None:
            self._render_detail()
            self._position_detail()

    def _show_hud(self) -> None:
        if not self._hidden and self.root.state() != "withdrawn":
            return
        self._hidden = False
        self.root.geometry(f"+{self._pos[0]}+{self._pos[1]}")
        self.root.deiconify()
        self.root.attributes("-topmost", True)
        self.root.lift()
        _set_win32_topmost_noactivate(self.root)

    def _hide_hud(self) -> None:
        if self._hidden and self.root.state() == "withdrawn":
            return
        self._save_position()
        self._close_menu()
        if self.detail_win is not None:
            try:
                self.detail_win.destroy()
            except Exception:
                pass
            self.detail_win = None
        self.root.withdraw()
        self._hidden = True

    def _check_smart_visibility(self) -> None:
        if not self.smart_hide:
            if self._hidden:
                self._show_hud()
            return
        # 右键菜单打开时保持显示，避免操作中断
        if self.menu_win is not None:
            return
        pids, exes, titles = _foreground_info()
        # 无法获取前台窗口（例如刚切换焦点瞬间）时不误隐藏
        if not pids and not exes and not titles:
            return
        is_self = os.getpid() in pids
        is_agy = (
            is_self
            or any("antigravity" in e for e in exes)
            or any("antigravity" in t.lower() for t in titles)
        )
        if is_agy:
            self._show_hud()
        else:
            self._hide_hud()

    def _visibility_tick(self) -> None:
        try:
            self._check_smart_visibility()
        except Exception:
            pass
        finally:
            self.root.after(250, self._visibility_tick)

    def _data_tick(self) -> None:
        try:
            self._refresh_data()
        except Exception:
            pass
        finally:
            self.root.after(1200, self._data_tick)

    def run(self) -> None:
        self.root.mainloop()


def _acquire_single_instance() -> bool:
    global _MUTEX_HANDLE
    if not _WIN32_READY:
        return True
    try:
        handle = _kernel32.CreateMutexW(None, False, "Local\\AntigravityContextHudMutex")
        if handle and ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            _kernel32.CloseHandle(handle)
            return False
        _MUTEX_HANDLE = handle
    except Exception:
        pass
    return True


def main() -> None:
    if "--self-test" in sys.argv:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        print(json.dumps(collect_self_test(), ensure_ascii=False, indent=2))
        sys.exit(0)

    if not _acquire_single_instance():
        sys.exit(0)

    if os.name == "nt":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass

    app = ContextHudApp()
    app.run()


if __name__ == "__main__":
    main()
