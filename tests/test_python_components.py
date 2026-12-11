import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_module(name: str, rel_path: str, stub_tk: bool = False):
    if stub_tk and "tkinter" not in sys.modules:
        class _Dummy:
            def __init__(self, *a, **kw):
                self._cfg = dict(kw)
                self._state = "normal"

            def __getattr__(self, _name):
                return lambda *a, **kw: None

            def winfo_screenwidth(self):
                return 1920

            def winfo_screenheight(self):
                return 1080

            def winfo_width(self):
                return 240

            def winfo_reqwidth(self):
                return 240

            def winfo_height(self):
                return 32

            def winfo_reqheight(self):
                return 32

            def winfo_x(self):
                return 100

            def winfo_y(self):
                return 40

            def winfo_children(self):
                return []

            def state(self):
                return self._state

            def configure(self, **kw):
                self._cfg.update(kw)

            config = configure

            def create_rectangle(self, *a, **kw):
                return 1

        tk_mod = types.ModuleType("tkinter")
        for cls in ("Tk", "Toplevel", "Frame", "Label", "Canvas", "Menu", "Button"):
            setattr(tk_mod, cls, _Dummy)
        tk_mod.Event = object
        tk_mod.Misc = object
        sys.modules["tkinter"] = tk_mod

    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel_path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


hook_mod = _load_module("context_hook_test", "hooks/context_hook.py")
hud_mod = _load_module("context_hud_test", "hud/context_hud.pyw", stub_tk=True)


class TestContextHookRegressions(unittest.TestCase):
    def test_p1_lock_timeout_skips_write_without_overwriting_state(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            state_file = p / "active_state.json"
            original = {"activeConversationId": "11111111-1111-1111-1111-111111111111", "sessions": {}}
            state_file.write_text(json.dumps(original), encoding="utf-8")

            # 先持锁，使第二个 _handle 在短超时下获取锁失败
            with hook_mod._state_lock(state_file, timeout_sec=1.0) as held:
                self.assertTrue(held)
                real_lock = hook_mod._state_lock
                with mock.patch.dict(os.environ, {"PLUGIN_DATA": td}), mock.patch.object(
                    hook_mod,
                    "_state_lock",
                    side_effect=lambda sf, timeout_sec=2.5: real_lock(sf, timeout_sec=0.05),
                ):
                    res = hook_mod._handle(
                        {
                            "hookEventName": "PreInvocation",
                            "conversationId": "22222222-2222-2222-2222-222222222222",
                        }
                    )
                    self.assertEqual(res, {})

            after = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(after["activeConversationId"], original["activeConversationId"])

    def test_p2_equal_length_rewrite_invalidates_cursor(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            tp = p / "transcript.jsonl"
            cid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
            line_111 = json.dumps({"type": "PLANNER_RESPONSE", "step_index": 2, "model": "claude-sonnet", "input_tokens": 111, "cache_read_tokens": 0, "output_tokens": 0})
            line_999 = json.dumps({"type": "PLANNER_RESPONSE", "step_index": 2, "model": "claude-sonnet", "input_tokens": 999, "cache_read_tokens": 0, "output_tokens": 0})
            self.assertEqual(len(line_111), len(line_999))

            tp.write_text(line_111 + "\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"PLUGIN_DATA": td}):
                hook_mod._handle({"hookEventName": "Stop", "conversationId": cid, "transcriptPath": str(tp)})
                st1 = json.loads((p / "active_state.json").read_text(encoding="utf-8"))
                self.assertEqual(st1["sessions"][cid]["usedTokens"], 111)

                # 等长重写同一日志文件
                tp.write_text(line_999 + "\n", encoding="utf-8")
                hook_mod._handle({"hookEventName": "Stop", "conversationId": cid, "transcriptPath": str(tp)})
                st2 = json.loads((p / "active_state.json").read_text(encoding="utf-8"))
                self.assertEqual(st2["sessions"][cid]["usedTokens"], 999)

    def test_p2_truncate_rescan_clears_stale_token_cache(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            tp = p / "transcript.jsonl"
            cid = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
            tp.write_text(
                json.dumps({"type": "USER_INPUT", "step_index": 1}) + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "step_index": 2, "model": "claude-sonnet", "input_tokens": 50000, "cache_read_tokens": 0, "output_tokens": 100}) + "\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"PLUGIN_DATA": td}):
                hook_mod._handle({"hookEventName": "PreInvocation", "conversationId": cid, "transcriptPath": str(tp)})
                st1 = json.loads((p / "active_state.json").read_text(encoding="utf-8"))
                self.assertIn("lastTokenEntry", st1["sessions"][cid])

                # 截短为一条仅包含 USER_INPUT 的日志
                tp.write_text(json.dumps({"type": "USER_INPUT", "step_index": 3}) + "\n", encoding="utf-8")
                res1 = hook_mod._handle({"hookEventName": "PreInvocation", "conversationId": cid, "transcriptPath": str(tp)})
                self.assertEqual(res1, {})
                st2 = json.loads((p / "active_state.json").read_text(encoding="utf-8"))
                self.assertNotIn("lastTokenEntry", st2["sessions"][cid])
                self.assertNotIn("usedTokens", st2["sessions"][cid])

                # 再次调用不会向新一轮注入旧账单
                res2 = hook_mod._handle({"hookEventName": "PreInvocation", "conversationId": cid, "transcriptPath": str(tp)})
                self.assertEqual(res2, {})

    def test_p2_malformed_numeric_token_row_is_skipped_and_later_valid_row_wins(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            tp = p / "transcript.jsonl"
            cid = "cccccccc-cccc-cccc-cccc-cccccccccccc"
            tp.write_text(
                json.dumps({"type": "PLANNER_RESPONSE", "step_index": 1, "input_tokens": "bad_num", "output_tokens": 10}) + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "step_index": 2, "input_tokens": True, "output_tokens": 10}) + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "step_index": 3, "model": "gemini-2.5", "input_tokens": 2000, "cache_read_tokens": 8000, "output_tokens": 250}) + "\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"PLUGIN_DATA": td}):
                hook_mod._handle({"hookEventName": "Stop", "conversationId": cid, "transcriptPath": str(tp)})
                st = json.loads((p / "active_state.json").read_text(encoding="utf-8"))
                self.assertEqual(st["sessions"][cid]["usedTokens"], 10250)


class TestHudRegressions(unittest.TestCase):
    def test_p2_accepts_explicit_hook_transcript_path_without_cid_name(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            custom_tp = p / "custom_log_name.jsonl"
            custom_tp.write_text(
                json.dumps({"type": "PLANNER_RESPONSE", "step_index": 1, "model": "gemini-2.5", "input_tokens": 1000, "cache_read_tokens": 3000, "output_tokens": 100}) + "\n",
                encoding="utf-8",
            )
            cid = "dddddddd-dddd-dddd-dddd-dddddddddddd"
            (p / "active_state.json").write_text(
                json.dumps({"activeConversationId": cid, "activeTranscriptPath": str(custom_tp), "updatedTs": 9999999999.0}),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": str(p / "app"), "PLUGIN_DATA": td}):
                pair = hud_mod._find_latest_transcript()
                self.assertIsNotNone(pair)
                self.assertEqual(pair[0], cid)
                self.assertEqual(pair[1], custom_tp)

    def test_p3_transient_open_error_does_not_cache_sig_and_retries_next_poll(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            tp = p / "transcript.jsonl"
            cid = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
            tp.write_text(
                json.dumps({"type": "PLANNER_RESPONSE", "step_index": 1, "model": "gemini-2.5", "input_tokens": 1500, "cache_read_tokens": 4500, "output_tokens": 200}) + "\n",
                encoding="utf-8",
            )
            (p / "active_state.json").write_text(
                json.dumps({"activeConversationId": cid, "activeTranscriptPath": str(tp), "updatedTs": 9999999999.0}),
                encoding="utf-8",
            )

            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": str(p / "app"), "PLUGIN_DATA": td}):
                app = hud_mod.ContextHudApp()
                orig_open = Path.open
                fail_once = {"flag": True}

                def flaky_open(self_path, *a, **kw):
                    if fail_once["flag"] and self_path == tp:
                        fail_once["flag"] = False
                        raise PermissionError("sharing violation")
                    return orig_open(self_path, *a, **kw)

                with mock.patch.object(Path, "open", flaky_open):
                    app._refresh_data()
                    # 短暂读取失败时不得缓存 sig，避免空闲会话永远跳过读取
                    self.assertIsNone(app.last_sig)
                    self.assertIsNone(app.last_snap)

                # 文件恢复可读，mtime/size 未变 -> 下一次轮询仍会自动重试并成功加载
                app._refresh_data()
                self.assertIsNotNone(app.last_snap)
                self.assertEqual(app.last_snap["usedTokens"], 6200)


if __name__ == "__main__":
    unittest.main()
