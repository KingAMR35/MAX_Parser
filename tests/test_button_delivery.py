"""Offline regression tests for Telegram inline keyboard delivery."""
import re
import threading
import types
import unittest

from test_startup_and_button import bot_functions


class InlineMarkup:
    pass


class RemoveKeyboard:
    pass


class DeliveryTests(unittest.TestCase):
    def make_scope(self, calls_to_send, eligible=True, edit_failure=False):
        events, records = [], []
        keyboard = InlineMarkup()
        class Bot:
            next_id = 100

            def _result(self, method, kwargs):
                self.next_id += 1
                events.append((method, self.next_id, kwargs.get("reply_markup")))
                return types.SimpleNamespace(message_id=self.next_id)

            def send_message(self, chat, *args, **kwargs):
                return self._result("message", kwargs)

            def send_photo(self, chat, *args, **kwargs):
                return self._result("photo", kwargs)

            def send_media_group(self, chat, media, **kwargs):
                return [self._result("album_item", kwargs) for _ in media]

            def edit_message_reply_markup(self, chat, mid, reply_markup):
                events.append(("edit", mid, reply_markup))
                if edit_failure and reply_markup is not None:
                    raise RuntimeError("network timeout")

        bot = Bot()
        local = threading.local()
        clock = iter(range(1000, 1000000, 100))
        scope = bot_functions(
            {"_telegram_call", "_send_post", "_finish_parser_send_keyboard"},
            bot=bot, _send_context=local, _telegram_last_send=0,
            _telegram_last_send_by_chat={}, _telegram_group_send_times={},
            _telegram_send_lock=threading.Lock(), TELEGRAM_MIN_SEND_INTERVAL_SECONDS=0,
            time=types.SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda _: None),
            re=re, types=types.SimpleNamespace(InlineKeyboardMarkup=InlineMarkup,
                                             ReplyKeyboardRemove=RemoveKeyboard),
            get_chat_by_id=lambda _: {"destination_chat_id": -10},
            _max_send_button_is_eligible=lambda _: eligible,
            _public_max_send_button_keyboard=lambda _: keyboard,
            _telegram_result_ids=lambda value: [
                str(item.message_id) for item in (value if isinstance(value, list) else [value])
            ],
            _telegram_call_has_media_caption=lambda *args: False,
            _telegram_payload_preview=lambda *args: "",
            _rewind_telegram_uploads=lambda _: None,
            _record_parser_sent_post=lambda *args, **kwargs: records.append(kwargs),
            _remember_sent_poll=lambda *args, **kwargs: None,
            _clear_max_send_anchor=lambda chat, dest, mid: (
                bot.edit_message_reply_markup(dest, mid, reply_markup=None) or True
            ),
        )
        def impl(chat_id, post, destination_chat_id):
            for method in calls_to_send:
                if method == "album":
                    scope["_telegram_call"](bot.send_media_group, destination_chat_id, [1, 2])
                else:
                    scope["_telegram_call"](getattr(bot, "send_" + method), destination_chat_id, "body")
        scope["_send_post_impl"] = impl
        return scope, events, records, keyboard

    def test_text_and_photo_receive_inline_keyboard_on_first_request(self):
        for method in ("message", "photo"):
            with self.subTest(method=method):
                scope, events, records, keyboard = self.make_scope([method])
                self.assertEqual(scope["_send_post"](1, {"source_id": "1"}, -10), (True, 101))
                self.assertEqual(events, [(method, 101, keyboard)])
                self.assertEqual(records[0]["button_message_ids"], [101])

    def test_multipart_keeps_only_last_keyboard(self):
        scope, events, records, keyboard = self.make_scope(["photo", "message"])
        self.assertEqual(scope["_send_post"](1, {}, -10), (True, 102))
        self.assertEqual(events, [("photo", 101, keyboard), ("message", 102, keyboard),
                                  ("edit", 101, None)])
        self.assertEqual(records[0]["button_message_ids"], [102])

    def test_album_attaches_to_last_item(self):
        scope, events, records, keyboard = self.make_scope(["album"])
        self.assertEqual(scope["_send_post"](1, {}, -10), (True, 102))
        self.assertEqual(events[-1], ("edit", 102, keyboard))
        self.assertEqual(records[0]["button_message_ids"], [102])

    def test_failed_album_edit_keeps_previous_keyboard(self):
        scope, events, records, keyboard = self.make_scope(["message", "album"], edit_failure=True)
        scope["_send_post"](1, {}, -10)
        self.assertNotIn(("edit", 101, None), events)
        self.assertEqual(records[0]["button_message_ids"], [101])

    def test_rejected_keyboard_retries_message_then_restores_markup(self):
        scope, events, records, keyboard = self.make_scope(["message"])
        original = scope["bot"].send_message
        def rejected(chat, *args, **kwargs):
            if kwargs.get("reply_markup") is keyboard:
                raise RuntimeError("Bad Request: BUTTON_URL_INVALID")
            return original(chat, *args, **kwargs)
        # Match the Telegram method name used by the send wrapper.
        rejected.__name__ = "send_message"
        scope["bot"].send_message = rejected
        self.assertEqual(scope["_send_post"](1, {}, -10), (True, 101))
        self.assertEqual(events[-1], ("edit", 101, keyboard))
        self.assertEqual(records[0]["button_message_ids"], [101])

    def test_outgoing_echo_gets_keyboard_when_delivered_to_telegram(self):
        scope, events, records, keyboard = self.make_scope(["message"], eligible=True)
        self.assertEqual(scope["_send_post"](1, {"is_outgoing": True}, -10), (True, 101))
        self.assertEqual(events, [("message", 101, keyboard)])
        self.assertEqual(records[0]["button_message_ids"], [101])

    def test_ineligible_posts_have_no_max_keyboard(self):
        for post in ({"is_outgoing": True}, {}):
            with self.subTest(post=post):
                scope, events, records, keyboard = self.make_scope(["message"], eligible=False)
                scope["_send_post"](1, post, -10)
                self.assertNotEqual(events[0][2], keyboard)
                self.assertEqual(records[0]["button_message_ids"], [])


class RecoveryTests(unittest.TestCase):
    def test_saved_anchor_newer_than_history_is_restored_even_if_menu_fails(self):
        events = []
        chat = {"chat_id": 1, "destination_chat_id": -10, "destination_type": "group",
                "max_send_button_message_id": 50}
        def menu(*args):
            raise RuntimeError("menu unavailable")
        class Bot:
            def edit_message_reply_markup(self, destination, mid, reply_markup):
                events.append((destination, mid, reply_markup))
        scope = bot_functions(
            {"_parser_anchors_for_destination", "_sync_max_send_button"},
            get_chat_by_id=lambda _: chat, get_all_chats=lambda: [chat],
            _sync_send_to_max_command_menu=menu, _max_send_button_sync_lock=threading.RLock(),
            _max_send_button_is_eligible=lambda _: True, _max_send_button_disabled_reasons={},
            _sent_parser_records_snapshot=lambda: [{"chat_id": 1, "destination_chat_id": -10,
                                                    "message_ids": [20], "max_button_managed": True}],
            _sent_record_is_outgoing_anchor=lambda *_: False, bot=Bot(),
            _public_max_send_button_keyboard=lambda source: f"button-{source}",
            set_max_send_button_message_id=lambda *_: None,
            _remove_tracked_max_send_buttons=lambda *_: None,
            _remove_legacy_max_send_buttons=lambda *_: None,
        )
        self.assertTrue(scope["_sync_max_send_button"](1))
        self.assertEqual(events, [(-10, 50, "button-1")])

    def test_delivered_outgoing_echo_is_a_valid_anchor(self):
        scope = bot_functions(
            {"_parser_anchors_for_destination"},
            _sent_parser_records_snapshot=lambda: [
                {"chat_id": 1, "destination_chat_id": -10, "message_ids": [20],
                 "max_button_managed": True},
                {"chat_id": 1, "destination_chat_id": -10, "message_ids": [30],
                 "is_outgoing": True, "max_button_managed": True},
            ],
            is_max_outbound_post=lambda *_: True,
        )
        self.assertEqual(scope["_parser_anchors_for_destination"](-10, {1}), [(30, 1), (20, 1)])

    def test_eligibility_excludes_channels_but_allows_groups_and_private_owner(self):
        scope = bot_functions(
            {"_max_send_button_disabled_reason", "_max_send_button_is_eligible"},
            os=types.SimpleNamespace(path=types.SimpleNamespace(exists=lambda _: True)),
            _session_path_for_chat=lambda chat: "session",
            _user_needs_subscription=lambda *args: False,
        )
        check = scope["_max_send_button_is_eligible"]
        chat = {"chat_id": 1, "destination_chat_id": -10, "destination_type": "group",
                "owner_id": 42, "is_active": True, "max_url": "https://max.ru/example"}
        self.assertTrue(check(chat))
        self.assertFalse(check(dict(chat, max_source_type="channel", max_source_type_manual=True)))
        self.assertTrue(check(dict(chat, destination_type="private", destination_chat_id=42)))
        self.assertFalse(check(dict(chat, destination_type="private", destination_chat_id=43)))
        self.assertFalse(check(dict(chat, is_active=False)))

    def test_tracked_cleanup_never_removes_current_or_other_chat(self):
        events = []
        records = [{"chat_id": 1, "destination_chat_id": -10, "button_message_ids": [11, 12]},
                   {"chat_id": 2, "destination_chat_id": -20, "button_message_ids": [13]}]
        scope = bot_functions(
            {"_remove_tracked_max_send_buttons"},
            _sent_parser_records_snapshot=lambda: [dict(r) for r in records],
            _sent_parser_messages=records, _sent_parser_messages_lock=threading.RLock(),
            _clear_max_send_anchor=lambda source, dest, mid: events.append((dest, mid)) or True,
            _save_sent_parser_messages_locked=lambda: None,
        )
        scope["_remove_tracked_max_send_buttons"](-10, 12)
        self.assertEqual(events, [(-10, 11)])
        self.assertEqual(records[0]["button_message_ids"], [12])
        self.assertEqual(records[1]["button_message_ids"], [13])


if __name__ == "__main__":
    unittest.main()
