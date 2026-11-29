#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Antigravity 桌面边角迷你置顶胶囊 HUD（类 Codex / ZCode 上下文悬浮条）。

特性：
- 零第三方依赖，纯 Python 标准库 + Tkinter。
- 支持 `--self-test` 参数：立即扫描活跃会话并输出精确 JSON 后退出。
- 左键拖拽记住坐标；单击展开/收起详情面板（含最近趋势柱、一键复制 `/compact`、切换上限、智能前台跟随）。
- 右键菜单支持刷新、智能前台跟随、重置位置与退出。
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import sys
import time
import tkinter as tk
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
RUNTIME_DIR = PLUGIN_ROOT / ".runtime"
POS_FILE = RUNTIME_DIR / "hud_pos.json"
ID_RE = re.compile(r"^[0-9a-f-]{8,}$", re.I)

LIMIT_PRESETS = [0, 128_000, 200_000, 500_000, 1_000_000, 2_000_000]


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
    candidates = [
        RUNTIME_DIR / "active_state.json",
        app_data / "plugin_data" / "context-window" / "active_state.json",
    ]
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
    if not brain.is_dir():
        return None
    latest_mtime = -1.0
    latest_pair: tuple[str, Path] | None = None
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
        return None

    active = _read_active_state()
    if active and ID_RE.match(str(active.get("activeConversationId", ""))):
        cid = str(active["activeConversationId"])
        tp_raw = str(active.get("activeTranscriptPath") or "")
        tp = Path(tp_raw) if tp_raw else (brain / cid / ".system_generated" / "logs" / "transcript.jsonl")
        try:
            if tp.is_file():
                act_ts = float(active.get("updatedTs", 0))
                if latest_pair is None or act_ts >= latest_mtime - 2.0:
                    return (cid, tp)
        except Exception:
            pass
    return latest_pair


def parse_transcript_snapshot(conv_id: str, path: Path, limit_override: int = 0) -> dict | None:
    try:
        st = path.stat()
    except Exception:
        return None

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
    except Exception:
        return None

    entries = []
    for line in lines:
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
        uncached = int(obj.get("input_tokens") or 0)
        cached = int(obj.get("cache_read_tokens") or 0)
        out_tok = int(obj.get("output_tokens") or 0)
        prompt = uncached + cached
        used = prompt + out_tok
        entries.append(
            {
                "stepIndex": obj.get("step_index", len(entries)),
                "type": obj.get("type"),
                "model": obj.get("model") or "auto",
                "usedTokens": used,
                "promptTokens": prompt,
                "uncachedInputTokens": uncached,
                "cacheReadTokens": cached,
                "outputTokens": out_tok,
                "cacheHitRate": (cached / prompt) if prompt > 0 else 0.0,
            }
        )

    if not entries and size > tail_bytes:
        # 极端情况尾部全是工具输出，全量扫描兜底
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            for line in lines:
                if '"input_tokens"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if isinstance(obj, dict) and "input_tokens" in obj and obj.get("type") in ("PLANNER_RESPONSE", "CHECKPOINT"):
                    uncached = int(obj.get("input_tokens") or 0)
                    cached = int(obj.get("cache_read_tokens") or 0)
                    out_tok = int(obj.get("output_tokens") or 0)
                    prompt = uncached + cached
                    entries.append(
                        {
                            "stepIndex": obj.get("step_index", len(entries)),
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
        except Exception:
            pass

    if not entries:
        return None

    last = entries[-1]
    model = str(last["model"])
    limit_tok = _resolve_limit(model, cfg, limit_override)
    used_tok = int(last["usedTokens"])
    return {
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
    }


def collect_self_test() -> dict:
    pair = _find_latest_transcript()
    if not pair:
        return {"ok": False, "error": "no_transcript_found"}
    conv_id, tp = pair
    snap = parse_transcript_snapshot(conv_id, tp)
    if not snap:
        return {"ok": False, "conversationId": conv_id, "error": "no_token_entries"}
    return {"ok": True, "snapshot": snap}


def _foreground_info() -> tuple[int, str, str]:
    """返回前台窗口的 (pid, 可执行文件名小写, 窗口标题)。"""
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return 0, "", ""

        buf = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(hwnd, buf, 256)
        title = buf.value or ""

        pid_val = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
        pid = int(pid_val.value)

        exe_name = ""
        if pid:
            # PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if handle:
                try:
                    exe_buf = ctypes.create_unicode_buffer(512)
                    size = ctypes.c_ulong(512)
                    if kernel32.QueryFullProcessImageNameW(handle, 0, exe_buf, ctypes.byref(size)):
                        exe_name = Path(exe_buf.value).name.lower()
                finally:
                    kernel32.CloseHandle(handle)
        return pid, exe_name, title
    except Exception:
        return 0, "", ""


class ContextHudApp:
    def __init__(self) -> None:
        self.root = tk.Tk()
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", 0.93)
        self.root.configure(bg="#181b22")

        self.smart_hide = False
        self.limit_idx = 0
        self.last_sig: tuple[str, float, int, int] | None = None
        self.last_snap: dict | None = None
        self.detail_win: tk.Toplevel | None = None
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

        # 右键菜单
        self.smart_hide_var = tk.BooleanVar(value=self.smart_hide)
        self.menu = tk.Menu(self.root, tearoff=0, bg="#1f232c", fg="#eef2f7", activebackground="#2f3644")
        self.menu.add_command(label="立即刷新", command=self.force_refresh)
        self.menu.add_command(label="复制 /compact", command=self.copy_compact)
        self.menu.add_checkbutton(
            label="智能隐身（仅Antigravity前台显示）",
            variable=self.smart_hide_var,
            command=self._on_menu_smart_hide,
        )
        self.menu.add_command(label="重置悬浮窗到右上角", command=self.reset_position)
        self.menu.add_separator()
        self.menu.add_command(label="退出悬浮窗", command=self.quit_app)

        for w in (self.frame, top, self.lbl_icon, self.lbl_main, self.lbl_cache, self.bar_canvas):
            w.bind("<ButtonPress-1>", self._on_press)
            w.bind("<B1-Motion>", self._on_drag)
            w.bind("<ButtonRelease-1>", self._on_release)
            w.bind("<Button-3>", self._on_right_click)

        self._load_position()
        self.root.after(100, self._tick)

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
                sw = self.root.winfo_screenwidth()
                sh = self.root.winfo_screenheight()
                if 0 <= px <= sw - 80 and 0 <= py <= sh - 40:
                    x, y = px, py
        except Exception:
            pass
        self.smart_hide_var.set(self.smart_hide)
        self.root.geometry(f"+{x}+{y}")

    def _save_position(self) -> None:
        try:
            RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
            POS_FILE.write_text(
                json.dumps(
                    {
                        "x": self.root.winfo_x(),
                        "y": self.root.winfo_y(),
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
        self.root.geometry(f"+{x}+{y}")
        self._save_position()

    def _apply_smart_hide_change(self) -> None:
        self.smart_hide_var.set(self.smart_hide)
        self._save_position()
        if not self.smart_hide:
            self._show_hud()
        if self.detail_win is not None:
            self._render_detail()

    def _on_menu_smart_hide(self) -> None:
        self.smart_hide = bool(self.smart_hide_var.get())
        self._apply_smart_hide_change()

    def toggle_smart_hide(self) -> None:
        self.smart_hide = not self.smart_hide
        self._apply_smart_hide_change()

    def copy_compact(self) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append("/compact")
        self.lbl_cache.configure(text="已复制!", fg="#34d399")
        self.root.after(1200, self.force_refresh)

    def force_refresh(self) -> None:
        self.last_sig = None
        self._refresh_data()

    def quit_app(self) -> None:
        self._save_position()
        self.root.destroy()

    def _on_press(self, event: tk.Event) -> None:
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
            self.root.geometry(f"+{nx}+{ny}")
            if self.detail_win is not None:
                self._position_detail()

    def _on_release(self, _event: tk.Event) -> None:
        if self._moved:
            self._save_position()
        else:
            self._toggle_detail()

    def _on_right_click(self, event: tk.Event) -> None:
        try:
            self.menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.menu.grab_release()

    def _position_detail(self) -> None:
        if self.detail_win is None:
            return
        self.root.update_idletasks()
        x = self.root.winfo_x()
        y = self.root.winfo_y() + self.root.winfo_height() + 4
        sw = self.root.winfo_screenwidth()
        if x + 280 > sw:
            x = max(8, sw - 288)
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
        box = tk.Frame(self.detail_win, bg="#1d212a", padx=12, pady=10, width=272)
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
                max_t = max((s["usedTokens"] for s in steps), default=1)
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
            btn_row, text="隐藏" if not self.smart_hide else "常显", command=self.toggle_smart_hide,
            bg="#262b36", fg="#9aa3b2", bd=0, padx=7, pady=3, font=("Microsoft YaHei UI", 8), cursor="hand2"
        ).pack(side="left", padx=(0, 4))
        tk.Button(
            btn_row, text="退出", command=self.quit_app,
            bg="#262b36", fg="#f87171", bd=0, padx=7, pady=3, font=("Microsoft YaHei UI", 8), cursor="hand2"
        ).pack(side="right")

    def _refresh_data(self) -> None:
        pair = _find_latest_transcript()
        if not pair:
            return
        conv_id, tp = pair
        try:
            st = tp.stat()
        except Exception:
            return
        limit_ov = LIMIT_PRESETS[self.limit_idx]
        sig = (conv_id, st.st_mtime, st.st_size, limit_ov)
        if sig == self.last_sig:
            return
        snap = parse_transcript_snapshot(conv_id, tp, limit_ov)
        if not snap:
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
        if self.root.state() == "withdrawn":
            self.root.deiconify()
        # Windows 下 overrideredirect 窗口恢复后需重设 topmost 并置前，否则可能被主窗口遮挡
        self.root.attributes("-topmost", True)
        self.root.lift()

    def _hide_hud(self) -> None:
        if self.root.state() != "withdrawn":
            self.root.withdraw()
            if self.detail_win is not None:
                self.detail_win.destroy()
                self.detail_win = None

    def _check_smart_visibility(self) -> None:
        if not self.smart_hide:
            return
        pid, exe_name, title = _foreground_info()
        lower = title.lower()
        is_self = pid == os.getpid()
        is_game = ("原神" in title) or ("genshin" in lower)
        is_agy = is_self or ("antigravity" in exe_name) or ("antigravity" in lower)
        if is_game or ((exe_name or title) and not is_agy):
            self._hide_hud()
        else:
            self._show_hud()

    def _tick(self) -> None:
        self._check_smart_visibility()
        self._refresh_data()
        self.root.after(1200, self._tick)

    def run(self) -> None:
        self.root.mainloop()


def _acquire_single_instance() -> bool:
    if os.name != "nt":
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, "Local\\AntigravityContextHudMutex")
        if handle and kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            return False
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
