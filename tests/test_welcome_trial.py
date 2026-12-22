"""Offline checks for the private /start trial announcement."""
import ast
from datetime import datetime, timezone
import logging
from pathlib import Path
from types import SimpleNamespace
import unittest
from zoneinfo import ZoneInfo
import re

ROOT = Path(__file__).resolve().parents[1]


def load_functions(names, **scope):
    tree = ast.parse((ROOT / "bot.py").read_text())
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    if len(nodes) != len(names):
        raise AssertionError("Missing or duplicate functions")
    for node in nodes:
        node.decorator_list = []
    scope.update(ZoneInfo=ZoneInfo, re=re, debug_logger=logging.getLogger("test"),
                 NO_PREVIEW={"disable_web_page_preview": True})
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "bot.py", "exec"), scope)
    return scope


class WelcomeTrialTests(unittest.TestCase):
    def make_scope(self, until):
        events = []
        class Bot:
            def send_message(self, chat_id, text, **kwargs):
                events.append(("notice", chat_id, text, kwargs))
        scope = load_functions(
            {"start_bot", "_welcome_trial_notice_text", "_send_welcome_trial_notice"},
            bot=Bot(), register_private_start=lambda *args: until,
            track_user=lambda *args, **kwargs: events.append(("track",)),
            _handle_start_route=lambda message: events.append(("start",)),
        )
        return scope, events

    def message(self):
        return SimpleNamespace(
            chat=SimpleNamespace(type="private", id=42),
            from_user=SimpleNamespace(id=42, username="", first_name="Имя", last_name=""),
            text="/start",
        )

    def test_notice_follows_start_and_shows_local_expiration(self):
        until = datetime(2027, 1, 21, 12, 30, tzinfo=timezone.utc)
        scope, events = self.make_scope(until)
        scope["start_bot"](self.message())
        self.assertEqual([event[0] for event in events], ["track", "start", "notice"])
        self.assertIn("21.01.2027 в 16:30", events[-1][2])
        self.assertIn("30 дней", events[-1][2])
        self.assertEqual(events[-1][3]["parse_mode"], "HTML")

    def test_existing_user_gets_no_notice(self):
        scope, events = self.make_scope(None)
        scope["start_bot"](self.message())
        self.assertEqual([event[0] for event in events], ["track", "start"])

    def test_early_return_route_still_announces_grant(self):
        until = datetime(2027, 1, 21, 12, 30, tzinfo=timezone.utc)
        scope, events = self.make_scope(until)
        message = self.message()
        message.text = "/start maxsend_123"
        def route(_):
            events.append(("deep_link",))
            return
        scope["_handle_start_route"] = route
        scope["start_bot"](message)
        self.assertEqual([event[0] for event in events], ["track", "deep_link", "notice"])


if __name__ == "__main__":
    unittest.main()
