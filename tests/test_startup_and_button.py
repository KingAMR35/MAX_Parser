"""Offline regression tests. bot.py initializes live services on import, so load
only the functions under test into an isolated namespace.
"""
import ast
import importlib.util
import logging
import os
from pathlib import Path
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def bot_functions(names, **namespace):
    tree = ast.parse((ROOT / "bot.py").read_text(encoding="utf-8"))
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    if len(nodes) != len(names):
        raise AssertionError("Missing or duplicate bot functions")
    scope = {"threading": threading, "time": time, "debug_logger": logging.getLogger("test"),
             "log_preview": lambda value, limit=180: str(value)[:limit], **namespace}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "bot.py", "exec"), scope)
    return scope


class StartupSelectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        stub = types.ModuleType("debug_log")
        stub.logger = logging.getLogger("test")
        stub.preview = str
        spec = importlib.util.spec_from_file_location("parser_under_test", ROOT / "max_playwright_parser.py")
        cls.parser = importlib.util.module_from_spec(spec)
        previous = os.getcwd()
        try:
            os.chdir(cls.temp.name)
            with patch.dict("sys.modules", {"debug_log": stub}):
                spec.loader.exec_module(cls.parser)
        finally:
            os.chdir(previous)
        cls.parser.SEEN_MESSAGES_FILE = str(Path(cls.temp.name) / "seen.json")

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_calendar_window_including_year_boundary(self):
        from datetime import date
        check = self.parser._is_yesterday_or_today
        today = date(2027, 1, 1)
        for day, expected in [("31.12.2026", True), ("01.01.2027", True),
                              ("30.12.2026", False), ("02.01.2027", False), ("", False)]:
            with self.subTest(day=day):
                self.assertEqual(check({"date": day}, today=today), expected)

    def test_initial_selection_limits_and_skips_known_and_old(self):
        from datetime import date
        p = self.parser
        messages = [{"source_id": str(i), "name": "User", "text": f"text {i}",
                     "time": "12:00", "date": "20.12.2026"} for i in range(1, 10)]
        messages[0]["date"] = "18.12.2026"
        messages[1]["date"] = "19.12.2026"
        p.mark_message_seen(p._message_cache_stub(messages[2]), chat_id=101)
        with patch.object(p, "_is_yesterday_or_today",
                          side_effect=lambda m: p._message_datetime(m).date() in
                          {date(2026, 12, 19), date(2026, 12, 20)}):
            selected, baseline, known = p._select_initial_max_messages(messages, 101)
        self.assertEqual([m["source_id"] for m in selected], ["5", "6", "7", "8", "9"])
        self.assertEqual({m["source_id"] for m in baseline}, {"1", "2", "3", "4"})
        self.assertEqual(known, 1)

    def test_initial_boundary_allows_selected_and_new_but_blocks_old(self):
        p = self.parser
        messages = [{"source_id": str(i), "name": "User", "text": f"text {i}",
                     "date": "20.12.2026", "time": f"12:0{i}"} for i in range(1, 5)]
        baseline = p._build_message_baseline(messages[:3], messages[2:3])
        self.assertTrue(p._message_is_before_initial_boundary(messages[0], baseline, 102))
        self.assertFalse(p._message_is_before_initial_boundary(messages[2], baseline, 102))
        self.assertFalse(p._message_is_before_initial_boundary(messages[3], baseline, 102))

    def test_generation_changes_only_when_connection_changes(self):
        baseline = {"initialized": True, "connection_generation": "one"}
        self.assertEqual(self.parser._baseline_for_connection_generation(baseline, "one"), (baseline, False))
        self.assertEqual(self.parser._baseline_for_connection_generation(baseline, "two"), ({}, True))


class ButtonAndJobTests(unittest.TestCase):
    def make_button_scope(self, failure=None):
        events = []
        chat = {"chat_id": 1, "destination_chat_id": -10, "destination_type": "group",
                "max_send_button_message_id": 10}
        records = [{"chat_id": 1, "destination_chat_id": -10, "message_ids": [10]},
                   {"chat_id": 1, "destination_chat_id": -10, "message_ids": [20, 21]},
                   {"chat_id": 1, "destination_chat_id": -10, "message_ids": [30], "is_outgoing": True},
                   {"chat_id": 1, "destination_chat_id": -10, "message_ids": [40], "origin": "bot"}]
        class Bot:
            def edit_message_reply_markup(self, destination, mid, reply_markup):
                events.append(("attach", mid))
                if failure:
                    raise RuntimeError(failure)
        scope = bot_functions(
            {"_parser_anchors_for_destination", "_sync_max_send_button"},
            get_chat_by_id=lambda _: chat, get_all_chats=lambda: [chat],
            _sync_send_to_max_command_menu=lambda *_: None,
            _max_send_button_sync_lock=threading.RLock(),
            _max_send_button_is_eligible=lambda _: True,
            _sent_parser_records_snapshot=lambda: records, is_max_outbound_post=lambda *_: False,
            _public_max_send_button_keyboard=lambda source: source,
            _clear_max_send_anchor=lambda source, dest, mid: events.append(("clear", mid)) or True,
            set_max_send_button_message_id=lambda source, mid: events.append(("save", mid)),
            _remove_legacy_max_send_buttons=lambda *_: None,
            _remove_tracked_max_send_buttons=lambda *_: None,
            _max_send_button_disabled_reasons={},
            _sent_record_is_outgoing_anchor=lambda *_: False, bot=Bot(),
        )
        return scope, events

    def test_newest_delivered_button_attached_before_old_removed(self):
        scope, events = self.make_button_scope()
        self.assertTrue(scope["_sync_max_send_button"](1))
        self.assertEqual(events, [("attach", 30), ("clear", 10), ("save", None), ("save", 30)])

    def test_telegram_failure_preserves_existing_button(self):
        scope, events = self.make_button_scope("network timeout")
        self.assertFalse(scope["_sync_max_send_button"](1))
        self.assertEqual(events, [("attach", 30)])

    def test_stale_scan_cannot_deliver_after_reconnection(self):
        cleaned, delivered = [], []
        current = {"is_active": True, "max_url": "new", "connection_generation": "two"}
        scope = bot_functions(
            {"_process_chat_posts_if_present"}, CHAT_LIFECYCLE_LOCK=threading.RLock(),
            get_chat_by_id=lambda _: current, _cleanup_post_media=cleaned.append,
            _process_posts=lambda *args, **kwargs: delivered.append(args) or (1, 0),
        )
        post = {"text": "old"}
        self.assertIsNone(scope["_process_chat_posts_if_present"](
            1, "chat", [post], expected_generation="one", expected_url="old"))
        self.assertEqual(cleaned, [post])
        self.assertEqual(delivered, [])
        self.assertEqual(scope["_process_chat_posts_if_present"](
            1, "chat", [post], expected_generation="two", expected_url="new"), (1, 0))

    def test_immediate_job_coalesces_without_losing_reconnect(self):
        started, release, completed = threading.Event(), threading.Event(), threading.Event()
        calls = []
        def process(chat, wait=False):
            calls.append(chat["chat_id"])
            self.assertTrue(wait)
            if len(calls) == 1:
                started.set()
                release.wait(3)
            else:
                completed.set()
        scope = bot_functions(
            {"_request_chat_parse"}, _parse_jobs_lock=threading.Lock(),
            _requested_parse_jobs=set(), _parse_jobs_pending=set(),
            get_chat_by_id=lambda cid: {"chat_id": cid}, process_single_chat=process,
        )
        self.assertTrue(scope["_request_chat_parse"](42))
        self.assertTrue(started.wait(3))
        self.assertFalse(scope["_request_chat_parse"](42))
        release.set()
        self.assertTrue(completed.wait(3))
        self.assertEqual(calls, [42, 42])

    def test_overlapping_scans_do_not_run_twice(self):
        started, release = threading.Event(), threading.Event()
        def process(chat):
            started.set()
            release.wait(3)
            return True
        scope = bot_functions(
            {"_parse_job_lock", "process_single_chat"}, _parse_jobs_lock=threading.Lock(),
            _parse_job_locks={}, get_chat_by_id=lambda cid: {"chat_id": cid, "is_active": True, "max_url": "url"},
            _process_single_chat=process,
        )
        worker = threading.Thread(target=scope["process_single_chat"], args=({"chat_id": 42},))
        worker.start()
        self.assertTrue(started.wait(3))
        try:
            self.assertFalse(scope["process_single_chat"]({"chat_id": 42}))
        finally:
            release.set()
            worker.join(3)
        self.assertFalse(worker.is_alive())


if __name__ == "__main__":
    unittest.main()
