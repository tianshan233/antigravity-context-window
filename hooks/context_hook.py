#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Antigravity 上下文窗口生命周期钩子（PreInvocation / Stop）。

职责：
1. 增量读取当前会话的 transcript.jsonl，精确解析最后一次模型调用的账单 Token。
2. 在文件锁保护下原子更新插件运行时状态 active_state.json，供 Sidecar 面板与桌面 HUD 跟随当前会话。
3. 在每轮用户发送新消息后的首次 PreInvocation 注入状态条；同一轮内多次工具调用自动去重，
   仅在跨越台阶或突破警告阈值时补充提醒，并在 /compact 用量回落后重新启用告警。

消息通道说明：
- 默认 `inline_channel` 为 `"system_message"`（通过 systemMessage 注入一行极轻量提示，约 20~40 Tokens），
  以规避部分 Antigravity 语言服务器版本对 `metadata.user_markdown`（map<string, string>）的反射 panic。
- 若希望完全零 Token 扰动，可将 `config.json` 的 `inline_mode` 设为 `"off"`（仅使用 Sidecar 与桌面 HUD），
  或在已修复该问题的宿主版本中显式配置 `"inline_channel": "user_markdown"`。
"""

from __future__ import annotations

import json
import os
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


def _ensure_utf8_stdio() -> None:
    for stream_name in ("stdin", "stdout"):
        stream = getattr(sys, stream_name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _load_config() -> dict:
    default_cfg = {
        "inline_mode": "every_turn",
        "inline_channel": "system_message",
        "warn_ratio": 0.75,
        "comfort_tokens": 300000,
        "step_jump_alert_tokens": 150000,
        "model_limits": {
            "claude": 200000,
            "gemini": 1000000,
            "deepseek": 1000000,
            "default": 1000000,
        },
    }
    cfg_path = PLUGIN_ROOT / "config.json"
    try:
        if cfg_path.is_file():
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                default_cfg.update({k: v for k, v in loaded.items() if k != "model_limits"})
                if isinstance(loaded.get("model_limits"), dict):
                    default_cfg["model_limits"].update(loaded["model_limits"])
    except Exception:
        pass
    return default_cfg


def _state_dir() -> Path:
    plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    if plugin_data:
        return Path(plugin_data)
    return PLUGIN_ROOT / ".runtime"


def _resolve_model_limit(model_name: str, cfg: dict) -> int:
    limits = cfg.get("model_limits", {})
    lower = (model_name or "").lower()
    for key, val in limits.items():
        if key != "default" and key.lower() in lower:
            try:
                return max(1, int(val))
            except Exception:
                pass
    try:
        return max(1, int(limits.get("default", 1000000)))
    except Exception:
        return 1000000


def _fmt_tokens(n: int) -> str:
    if n >= 1_000_000:
        val = n / 1_000_000.0
        return f"{val:.1f}M" if val < 10 else f"{val:.0f}M"
    if n >= 1_000:
        val = n / 1_000.0
        return f"{val:.1f}K" if val < 100 else f"{val:.0f}K"
    return str(n)


def _progress_bar(ratio: float, width: int = 10) -> str:
    clamped = max(0.0, min(1.0, ratio))
    filled = int(round(clamped * width))
    if clamped > 0 and filled == 0:
        filled = 1
    return "▪" * filled + "·" * (width - filled)


def _resolve_transcript_path(payload: dict) -> Path | None:
    raw = str(payload.get("transcriptPath") or "").strip()
    if raw:
        p = Path(raw)
        if p.is_file():
            return p
    conv_id = str(payload.get("conversationId") or "").strip()
    if not conv_id:
        return None
    app_data = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    candidates = []
    if app_data:
        candidates.append(Path(app_data) / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl")
    home = Path.home()
    for product in ("antigravity", "antigravity-ide", "antigravity-cli"):
        candidates.append(home / ".gemini" / product / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl")
    for c in candidates:
        if c.is_file():
            return c
    return None


def _compact_token_entry(obj: dict) -> dict:
    return {
        "step_index": obj.get("step_index"),
        "type": obj.get("type"),
        "model": obj.get("model"),
        "input_tokens": int(obj.get("input_tokens") or 0),
        "cache_read_tokens": int(obj.get("cache_read_tokens") or 0),
        "output_tokens": int(obj.get("output_tokens") or 0),
    }


def _scan_transcript_incremental(
    path: Path,
    conv_state: dict,
) -> tuple[int | None, dict | None, int]:
    """按字节游标增量扫描 transcript.jsonl，避免长工具轮次反复全量读取。"""
    st = path.stat()
    size = st.st_size
    path_str = str(path)

    prev_path = str(conv_state.get("scanPath") or "")
    prev_offset = int(conv_state.get("scanOffset") or 0)
    use_incremental = (
        prev_path == path_str
        and 0 < prev_offset <= size
    )

    if use_incremental:
        last_user_step = conv_state.get("lastUserStep")
        cached_tok = conv_state.get("lastTokenEntry")
        last_token_entry = cached_tok if isinstance(cached_tok, dict) else None
        start_offset = prev_offset
    else:
        last_user_step = None
        last_token_entry = None
        start_offset = 0

    new_offset = start_offset
    with path.open("rb") as f:
        if start_offset > 0:
            f.seek(start_offset)
        while True:
            raw_line = f.readline()
            if not raw_line:
                break
            # 仅对已落盘完整行推进游标，避免截断正在写入的末尾半行
            if not raw_line.endswith(b"\n"):
                try:
                    line_txt = raw_line.decode("utf-8", errors="replace")
                    obj = json.loads(line_txt)
                except Exception:
                    break
                new_offset = f.tell()
            else:
                new_offset = f.tell()
                if b'"USER_INPUT"' not in raw_line and b'"input_tokens"' not in raw_line:
                    continue
                try:
                    obj = json.loads(raw_line.decode("utf-8", errors="replace"))
                except Exception:
                    continue

            if not isinstance(obj, dict):
                continue
            if obj.get("type") == "USER_INPUT" and "step_index" in obj:
                last_user_step = obj["step_index"]
            if "input_tokens" in obj and obj.get("type") in ("PLANNER_RESPONSE", "CHECKPOINT"):
                last_token_entry = _compact_token_entry(obj)

    return last_user_step, last_token_entry, new_offset


@contextmanager
def _state_lock(state_file: Path, timeout_sec: float = 2.5) -> Iterator[None]:
    """跨平台文件锁，保护 active_state.json 的完整读-改-写过程。"""
    state_file.parent.mkdir(parents=True, exist_ok=True)
    lock_path = state_file.parent / f"{state_file.name}.lock"
    lock_fp = lock_path.open("a+b")
    acquired = False
    deadline = time.monotonic() + timeout_sec
    try:
        if os.name == "nt":
            import msvcrt

            lock_fp.seek(0, os.SEEK_END)
            if lock_fp.tell() == 0:
                lock_fp.write(b"\0")
                lock_fp.flush()
            while True:
                try:
                    lock_fp.seek(0)
                    msvcrt.locking(lock_fp.fileno(), msvcrt.LK_NBLCK, 1)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.015)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.015)
        yield
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt

                    lock_fp.seek(0)
                    msvcrt.locking(lock_fp.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
        try:
            lock_fp.close()
        except Exception:
            pass


def _load_state(state_file: Path) -> dict:
    try:
        if state_file.is_file():
            data = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("sessions", {})
                return data
    except Exception:
        pass
    return {"activeConversationId": "", "activeTranscriptPath": "", "sessions": {}}


def _save_state_atomic(state_file: Path, state: dict) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    # 仅保留最近 50 个会话防止文件无限增长
    sessions = state.get("sessions", {})
    if len(sessions) > 50:
        ordered = sorted(
            sessions.items(),
            key=lambda kv: float(kv[1].get("updatedTs", 0)),
            reverse=True,
        )[:50]
        state["sessions"] = dict(ordered)
    tmp_file = state_file.parent / f"{state_file.name}.tmp.{os.getpid()}.{time.time_ns()}"
    tmp_file.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_file, state_file)


def _make_inject_output(text: str, channel: str = "system_message") -> dict:
    if channel == "user_markdown":
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": "",
                        "metadata": {
                            "user_markdown": text,
                        },
                    }
                }
            ]
        }
    # 默认规避部分 Antigravity 语言服务器版本对 metadata.user_markdown (map<string, string>)
    # 的反射 panic，仅传递纯 systemMessage 字段。
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": text,
                }
            }
        ]
    }


def _handle(payload: dict) -> dict:
    event_name = str(payload.get("hookEventName") or "")
    conv_id = str(payload.get("conversationId") or "").strip()
    transcript_path = _resolve_transcript_path(payload)
    cfg = _load_config()
    state_file = _state_dir() / "active_state.json"

    with _state_lock(state_file):
        state = _load_state(state_file)
        now_ts = time.time()
        now_iso = datetime.now(timezone.utc).isoformat()

        if conv_id:
            # 会话 ID 与日志路径成对同步更新；若新会话尚未生成日志则清空旧路径，避免串会
            state["activeConversationId"] = conv_id
            state["activeTranscriptPath"] = str(transcript_path) if transcript_path is not None else ""
            state["updatedAt"] = now_iso
            state["updatedTs"] = now_ts

        if transcript_path is None:
            if conv_id:
                _save_state_atomic(state_file, state)
            return {"decision": "allow"} if event_name == "Stop" else {}

        sessions = state.setdefault("sessions", {})
        conv_state = dict(sessions.get(conv_id, {})) if conv_id else {}

        last_user_step, last_tok, new_offset = _scan_transcript_incremental(transcript_path, conv_state)
        conv_state["transcriptPath"] = str(transcript_path)
        conv_state["scanPath"] = str(transcript_path)
        conv_state["scanOffset"] = new_offset
        if last_user_step is not None:
            conv_state["lastUserStep"] = last_user_step
        if last_tok is not None:
            conv_state["lastTokenEntry"] = last_tok
        conv_state["updatedAt"] = now_iso
        conv_state["updatedTs"] = now_ts

        if last_tok is None:
            if conv_id:
                sessions[conv_id] = conv_state
                _save_state_atomic(state_file, state)
            return {"decision": "allow"} if event_name == "Stop" else {}

        uncached = int(last_tok.get("input_tokens") or 0)
        cached = int(last_tok.get("cache_read_tokens") or 0)
        output_tok = int(last_tok.get("output_tokens") or 0)
        prompt_tok = uncached + cached
        used_tok = prompt_tok + output_tok
        cache_pct = int(round((cached * 100.0) / prompt_tok)) if prompt_tok > 0 else 0

        model_name = str(last_tok.get("model") or payload.get("modelName") or "auto")
        limit_tok = _resolve_model_limit(model_name, cfg)
        ratio = used_tok / float(limit_tok)
        pct_str = f"{ratio * 100:.1f}%"

        conv_state["usedTokens"] = used_tok
        conv_state["limitTokens"] = limit_tok
        conv_state["model"] = model_name
        conv_state["cacheHitRate"] = cache_pct

        warn_ratio = float(cfg.get("warn_ratio", 0.75))
        comfort_tokens = int(cfg.get("comfort_tokens", 300000))
        step_alert = max(1, int(cfg.get("step_jump_alert_tokens", 150000)))
        current_bucket = used_tok // step_alert

        # 用量回落（例如 /compact 后）时自动重置告警标记与台阶水位，确保再次越线能够重新告警
        if ratio < warn_ratio:
            conv_state["warned"] = False
        if used_tok < comfort_tokens:
            conv_state["comfortWarned"] = False
            conv_state["lastAlertBucket"] = -1
        elif "lastAlertBucket" in conv_state:
            prev_b = int(conv_state.get("lastAlertBucket", -1))
            if prev_b > current_bucket:
                conv_state["lastAlertBucket"] = current_bucket

        if conv_id:
            sessions[conv_id] = conv_state

        if event_name != "PreInvocation":
            _save_state_atomic(state_file, state)
            return {"decision": "allow"} if event_name == "Stop" else {}

        mode = str(cfg.get("inline_mode", "warn_only"))
        channel = str(cfg.get("inline_channel", "system_message"))

        last_shown_user_step = conv_state.get("lastShownUserStep")
        last_alert_bucket = int(conv_state.get("lastAlertBucket", -1))
        already_warned = bool(conv_state.get("warned", False))
        already_comfort_warned = bool(conv_state.get("comfortWarned", False))

        inject_text: str | None = None
        is_new_user_turn = last_user_step is not None and last_user_step != last_shown_user_step
        crossed_comfort = (not already_comfort_warned) and used_tok >= comfort_tokens
        crossed_warn = (not already_warned) and ratio >= warn_ratio
        crossed_bucket = (
            used_tok >= comfort_tokens
            and last_alert_bucket >= 0
            and current_bucket > last_alert_bucket
        )

        if mode == "every_turn" and is_new_user_turn:
            dot = "🔴" if ratio >= warn_ratio else ("🟡" if ratio >= 0.50 else "🟢")
            bar = _progress_bar(ratio)
            parts = [
                f"[Context Meter] {_fmt_tokens(used_tok)} / {_fmt_tokens(limit_tok)} ({pct_str}) {dot} {bar}",
                f"缓存命中 {cache_pct}%",
                f"新增输入 {_fmt_tokens(uncached)}",
                f"模型 {model_name}",
            ]
            if last_tok.get("type") == "CHECKPOINT":
                parts.append("已压缩")
            if used_tok >= comfort_tokens:
                parts.append("建议 /compact")
            inject_text = " | ".join(parts)
            conv_state["lastShownUserStep"] = last_user_step
            conv_state["lastAlertBucket"] = current_bucket if used_tok >= comfort_tokens else -1
            if used_tok >= comfort_tokens:
                conv_state["comfortWarned"] = True
            if ratio >= warn_ratio:
                conv_state["warned"] = True
        elif mode in ("every_turn", "warn_only") and (crossed_warn or crossed_comfort or crossed_bucket):
            inject_text = (
                f"[Context Meter 提醒] 当前对话上下文已达 {_fmt_tokens(used_tok)} / {_fmt_tokens(limit_tok)} ({pct_str})，"
                "任务告一段落后可用 /compact 释放上下文窗口。"
            )
            if last_user_step is not None:
                conv_state["lastShownUserStep"] = last_user_step
            conv_state["lastAlertBucket"] = current_bucket if used_tok >= comfort_tokens else -1
            if used_tok >= comfort_tokens:
                conv_state["comfortWarned"] = True
            if ratio >= warn_ratio:
                conv_state["warned"] = True

        if conv_id:
            sessions[conv_id] = conv_state
        _save_state_atomic(state_file, state)

        if inject_text:
            return _make_inject_output(inject_text, channel=channel)
        return {}


def main() -> None:
    _ensure_utf8_stdio()
    payload: dict = {}
    try:
        raw = sys.stdin.read()
        if raw.strip():
            payload = json.loads(raw)
    except Exception:
        payload = {}

    event_name = str(payload.get("hookEventName") or "")
    try:
        result = _handle(payload)
    except Exception:
        result = {"decision": "allow"} if event_name == "Stop" else {}

    sys.stdout.write(json.dumps(result, ensure_ascii=False))
    sys.stdout.flush()


if __name__ == "__main__":
    main()
