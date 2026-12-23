"""Offline regression checks for discount, photo deduplication and debug capture."""
import ast
import base64
import io
import logging
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw
from test_photo_quality import load_parser, image_bytes
from test_startup_and_button import bot_functions, ROOT


def price_scope():
    tree = ast.parse((ROOT / "bot.py").read_text())
    names = {"SUBSCRIPTION_PRICES", "SUBSCRIPTION_DISCOUNT_PERCENT", "SUBSCRIPTION_SHORT_LABELS",
             "SUBSCRIPTION_PERIOD_LABELS", "SUBSCRIPTION_SHORT_PERIOD_LABELS"}
    constants = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            if node.targets[0].id in names:
                constants[node.targets[0].id] = ast.literal_eval(node.value)
    if len(constants) != len(names):
        raise AssertionError("Missing pricing constants")
    class Button:
        def __init__(self, text, callback_data):
            self.text, self.callback_data = text, callback_data
    class Keyboard:
        def __init__(self, **kwargs):
            self.buttons = []
        def add(self, button):
            self.buttons.append(button)
    return bot_functions(
        {"_format_rubles", "_discounted_price_kopecks", "_strikethrough_button_text",
         "_subscription_product_button_label", "_subscription_product_price_hidden",
         "_subscription_discount_text_html", "subscription_period_keyboard"},
        **constants, types=SimpleNamespace(InlineKeyboardButton=Button, InlineKeyboardMarkup=Keyboard),
        ADMIN_ID=1, has_active_multi_subscription=lambda _: False,
        is_subscription_active=lambda *_: False,
    )


class DiscountTests(unittest.TestCase):
    def test_all_prices_and_buttons_use_original_price(self):
        scope = price_scope()
        expected = {"self": (9960, 23960, 99960), "project": (19960, 47960, 219960),
                    "multi": (23960, 59960, 259960)}
        for plan, amounts in expected.items():
            keyboard = scope["subscription_period_keyboard"](plan)
            for i, months in enumerate((1, 3, 12)):
                with self.subTest(plan=plan, months=months):
                    self.assertEqual(scope["_discounted_price_kopecks"](plan, months), amounts[i])
                    label = keyboard.buttons[i].text
                    self.assertIn("\u0336", label)
                    self.assertIn(scope["_format_rubles"](amounts[i]), label)
                    self.assertEqual(keyboard.buttons[i].callback_data, f"subscription_buy_{plan}_{months}")
            self.assertIn("<s>", scope["_subscription_discount_text_html"](plan))


class PhotoDedupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parser = load_parser()
        cls.image = Image.new("RGB", (900, 1200), "#dbba86")
        draw = ImageDraw.Draw(cls.image)
        for y in range(0, 1200, 17):
            draw.line((0, y, 899, y), fill=(40, 80 + y % 100, 145), width=4)
        draw.ellipse((140, 180, 640, 800), fill="#a93835")
        cls.original = image_bytes(cls.image, "PNG")
        cls.renamed = image_bytes(cls.image.resize((450, 600)), "JPEG", quality=84)
        cls.other = image_bytes(Image.new("RGB", (900, 1200), "#159e33"), "PNG")

    def setUp(self):
        self.p = self.parser
        self.p.photo_cache_by_chat.clear()

    def media(self, data):
        return {"type": "image", "bytes": data, "hash": self.p.get_media_hash(data=data)}

    def test_same_photo_recompressed_and_resized_keeps_original_bytes(self):
        first, second = self.media(self.original), self.media(self.renamed)
        self.p.mark_photo_delivery_seen(first, 123, "Подпись")
        post = {"text": "Подпись", "media_files": [second]}
        filtered, count, duplicate = self.p.filter_delivered_photos(post, 123)
        self.assertEqual((count, duplicate, filtered["media_files"]), (1, True, []))
        self.assertEqual(second["bytes"], self.renamed)
        self.assertEqual(first["bytes"], self.original)
        self.assertEqual(self.p.filter_delivered_photos(post, 456)[1:], (0, False))

    def test_new_caption_and_other_photo_are_not_dropped(self):
        self.p.mark_photo_delivery_seen(self.media(self.original), 123, "Старая подпись")
        post = {"text": "Новая подпись", "media_files": [self.media(self.renamed)]}
        filtered, count, duplicate = self.p.filter_delivered_photos(post, 123)
        self.assertEqual((count, duplicate, filtered["text"]), (1, False, "Новая подпись"))
        post = {"text": "Старая подпись", "media_files": [self.media(self.renamed), self.media(self.other)]}
        filtered, count, duplicate = self.p.filter_delivered_photos(post, 123)
        self.assertEqual((count, duplicate), (1, False))
        self.assertEqual(filtered["media_files"][0]["bytes"], self.other)

    def test_persistent_cache_and_spooled_original(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(self.p, "PHOTO_CACHE_FILE", str(Path(folder)/"seen.json")):
            path = Path(folder)/"photo.png"
            path.write_bytes(self.original)
            media = {"type": "image", "temp_path": str(path)}
            self.p.mark_photo_delivery_seen(media, 123, "Подпись")
            self.p.save_photo_cache()
            self.p.photo_cache_by_chat.clear()
            self.p.load_photo_cache()
            self.assertEqual(self.p.filter_delivered_photos(
                {"text": "Подпись", "media_files": [self.media(self.renamed)]}, 123)[1:], (1, True))
            self.assertEqual(path.read_bytes(), self.original)
            self.assertEqual(sorted(p.name for p in Path(folder).iterdir()), ["photo.png", "seen.json"])

    def test_invalid_images_and_other_media_are_preserved(self):
        bad = {"type": "image", "bytes": b"invalid"}
        document = {"type": "document", "bytes": self.original}
        post = {"text": "", "media_files": [bad, document]}
        self.assertEqual(self.p.filter_delivered_photos(post, 123), (post, 0, False))


class DeliveryIntegrationTests(unittest.TestCase):
    def test_delivery_deduplicates_only_after_success_and_allows_explicit_replay(self):
        p = load_parser()
        first = image_bytes(Image.new("RGB", (800, 1000), "#884422"), "PNG")
        second = image_bytes(Image.new("RGB", (800, 1000), "#227744"), "PNG")
        events = []
        should_fail = [False]
        def send(chat, post, destination, **kwargs):
            if should_fail[0]:
                raise RuntimeError("temporary")
            events.append((post["source_id"], post["text"], len(post["media_files"])))
            return True, len(events)
        scope = bot_functions(
            {"_process_posts", "_commit_successful_post"},
            is_max_outbound_post=lambda *_: False,
            is_message_reparse_requested=lambda post, _: bool(post.get("force")),
            _attach_caption_to_prior_media=lambda *_: False,
            _upgrade_legacy_photo_record=lambda *_: False,
            is_new_message=lambda *_args, **_kwargs: True,
            filter_delivered_photos=p.filter_delivered_photos,
            mark_message_seen=p.mark_message_seen,
            mark_photo_delivery_seen=p.mark_photo_delivery_seen,
            mark_media_seen=p.mark_media_seen,
            save_message_cache=lambda: None, save_photo_cache=lambda: None,
            _send_post=send, _cleanup_post_media=lambda *_: None,
            _diagnostic_post=lambda *args: args, get_chat_by_id=lambda _: None,
            increment_message_count=lambda _: None, _schedule_max_send_button_sync=lambda _: None,
            _notify_admin_chat_error=Mock(),
            log_preview=lambda value, *_: str(value),
        )
        def post(id_, data, caption="", force=False):
            return {"source_id": str(id_), "text": caption, "force": force,
                    "media_files": [{"type": "image", "bytes": data, "hash": p.get_media_hash(data=data)}]}
        def process(item):
            return scope["_process_posts"](123, "test", [item], record_diagnostics=False)
        self.assertEqual(process(post(1, first, "A")), (1, 0))
        self.assertEqual(process(post(2, first, "A")), (0, 1))
        self.assertEqual(process(post(3, first, "B")), (1, 0))
        self.assertEqual(events[-1], ("3", "B", 0))
        should_fail[0] = True
        self.assertEqual(process(post(4, second)), (0, 0))
        should_fail[0] = False
        self.assertEqual(process(post(4, second)), (1, 0))
        self.assertEqual(process(post(1, first, "A", force=True)), (1, 0))
        self.assertEqual(events, [("1", "A", 1), ("3", "B", 0), ("4", "", 1), ("1", "A", 1)])


class CheckoutTests(unittest.TestCase):
    def test_existing_invoice_uses_its_recorded_amount(self):
        tree = ast.parse((ROOT / "bot.py").read_text())
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "handle_pre_checkout_query")
        node.decorator_list = []
        bot = Mock()
        claim = Mock(return_value=True)
        scope = {"bot": bot, "debug_logger": logging.getLogger("test"),
                 "SUBSCRIPTION_PRICES": {"self": {1: 249}},
                 "get_payment_order": lambda _: {"plan_code": "self", "duration_months": 1,
                                                  "amount": 12450, "currency": "RUB"},
                 "claim_payment_order_for_checkout": claim}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "bot.py", "exec"), scope)
        query = SimpleNamespace(id="q", invoice_payload="order", total_amount=12450,
                                currency="RUB", from_user=SimpleNamespace(id=42))
        scope["handle_pre_checkout_query"](query)
        bot.answer_pre_checkout_query.assert_called_once_with("q", ok=True)
        claim.assert_called_once_with(payload="order", user_id=42, currency="RUB", total_amount=12450)
        bot.reset_mock()
        claim.reset_mock()
        query.total_amount = 9960
        scope["handle_pre_checkout_query"](query)
        self.assertFalse(bot.answer_pre_checkout_query.call_args.kwargs["ok"])
        claim.assert_not_called()
        bot.reset_mock()
        query.total_amount = 12450
        claim.return_value = False
        scope["handle_pre_checkout_query"](query)
        self.assertFalse(bot.answer_pre_checkout_query.call_args.kwargs["ok"])


class DebugCaptureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.p = load_parser()

    def test_cdp_capture_avoids_playwright_font_wait(self):
        session = Mock()
        session.send.return_value = {"data": base64.b64encode(b"png data").decode()}
        page = Mock()
        page.context.new_cdp_session.return_value = session
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder)/"debug.png")
            self.assertEqual(self.p._save_max_debug_screenshot(page, path, 1), path)
            self.assertEqual(Path(path).read_bytes(), b"png data")
        page.screenshot.assert_not_called()
        session.detach.assert_called_once()

    def test_failed_debug_capture_does_not_mask_original_error(self):
        page = Mock()
        page.context.new_cdp_session.side_effect = RuntimeError("no CDP")
        page.screenshot.side_effect = TimeoutError("fonts")
        self.assertEqual(self.p._save_max_debug_screenshot(page, "/unused", 1), "")
        self.assertEqual(page.screenshot.call_args.kwargs["timeout"], 4000)


@unittest.skipUnless(os.getenv("RUN_LOCAL_BROWSER_TESTS") == "1", "local Chromium test is opt-in")
class DebugBrowserTests(unittest.TestCase):
    def test_capture_while_web_font_is_loading(self):
        from playwright.sync_api import sync_playwright
        p = load_parser()
        with tempfile.TemporaryDirectory() as folder, sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=pw.chromium.executable_path, headless=True)
            try:
                page = browser.new_page()
                pending_fonts = []
                page.route("https://fonts.test/**", lambda route: pending_fonts.append(route))
                page.set_content("""<style>@font-face {font-family:Slow;src:url(https://fonts.test/font.woff2)}
                                     body {font-family:Slow}</style><p>Проверка</p>""",
                                 wait_until="domcontentloaded")
                page.wait_for_function("document.fonts.status === 'loading'", timeout=5000)
                path = Path(folder)/"debug.png"
                self.assertEqual(p._save_max_debug_screenshot(page, str(path), 1), str(path))
                self.assertTrue(path.read_bytes().startswith(b"\x89PNG"))
                self.assertEqual(page.evaluate("document.fonts.status"), "loading")
                for route in pending_fonts:
                    route.abort()
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
