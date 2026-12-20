"""Offline regression tests for original-photo selection.

Set RUN_LOCAL_BROWSER_TESTS=1 to also exercise the viewer with local,
intercepted Playwright responses. No MAX or Telegram account is required.
"""
import importlib.util
import io
import logging
import os
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]


def load_parser():
    stub = types.ModuleType("debug_log")
    stub.logger = logging.getLogger("test-photo-quality")
    stub.preview = str
    spec = importlib.util.spec_from_file_location("photo_parser_under_test", ROOT / "max_playwright_parser.py")
    parser = importlib.util.module_from_spec(spec)
    with patch.dict("sys.modules", {"debug_log": stub}):
        spec.loader.exec_module(parser)
    return parser


def image_bytes(image, fmt="PNG", **kwargs):
    output = io.BytesIO()
    image.save(output, format=fmt, **kwargs)
    return output.getvalue()


def sample_image():
    image = Image.new("RGB", (1440, 1920), "#dfc794")
    draw = ImageDraw.Draw(image)
    for y in range(0, 1920, 12):
        draw.line((0, y, 1439, y), fill=(48, 77 + y % 100, 145), width=3)
    for x in range(0, 1440, 37):
        draw.rectangle((x, 150, x + 12, 1500), fill=(100 + x % 140, 50, 90))
    draw.ellipse((250, 400, 1000, 1150), fill="#a93835", outline="#112344", width=20)
    return image


class PhotoFixtures:
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cwd = os.getcwd()
        try:
            os.chdir(cls.temp.name)
            cls.parser = load_parser()
        finally:
            os.chdir(cwd)
        cls.image = sample_image()
        cls.original = image_bytes(cls.image)
        cls.thumb = image_bytes(cls.image.resize((320, 427)), "JPEG", quality=78)
        cls.other = image_bytes(Image.new("RGB", (1440, 1920), "#159e33"))

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

class PhotoQualityTests(PhotoFixtures, unittest.TestCase):
    def test_prefers_real_resolution_over_download_label(self):
        p = self.parser
        self.assertTrue(p._same_photo_rendition(self.thumb, self.original))
        self.assertFalse(p._same_photo_rendition(self.thumb, self.other))
        self.assertGreater(p._photo_rendition_score({"bytes": self.original}, "viewer"),
                           p._photo_rendition_score({"bytes": self.thumb}, "download"))
        self.assertFalse(p._photo_resolution_sufficient({"bytes": self.thumb}))
        self.assertTrue(p._photo_resolution_sufficient({"bytes": self.original}))
        self.assertFalse(p._photo_resolution_sufficient({"bytes": b"not an image"}, 0))

    def test_telegram_upload_keeps_supported_original_bytes(self):
        import ast
        import threading
        tree = ast.parse((ROOT / "bot.py").read_text(encoding="utf-8"))
        names = {"_NamedUploadFile", "_media_to_bytesio", "_telegram_photo_upload"}
        nodes = [node for node in tree.body
                 if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name in names]
        self.assertEqual(len(nodes), len(names))
        scope = {"io": io, "os": os, "debug_logger": logging.getLogger("test"),
                 "log_preview": str, "_send_context": threading.local()}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "bot.py", "exec"), scope)
        upload = scope["_telegram_photo_upload"]
        for fmt in ("JPEG", "PNG"):
            data = image_bytes(self.image, fmt)
            with self.subTest(format=fmt):
                stream = upload({"bytes": data, "filename": "photo"})
                try:
                    self.assertEqual(stream.read(), data)
                finally:
                    stream.close()
                with tempfile.TemporaryDirectory() as folder:
                    path = Path(folder) / "photo"
                    path.write_bytes(data)
                    stream = upload({"temp_path": str(path), "filename": "photo"})
                    try:
                        self.assertEqual(stream.read(), data)
                    finally:
                        stream.close()

    def test_network_responses_reject_other_photos_and_invalid_bytes(self):
        p = self.parser

        class Response:
            headers = {"content-type": "image/png"}
            def __init__(self, data, url):
                self.data, self.url = data, url
            def body(self):
                return self.data

        responses = [Response(self.other, "https://max.test/other.png"),
                     Response(b"<html>not an image</html>", "https://max.test/error"),
                     Response(self.original, "https://max.test/original.png")]
        result = list(p._photo_viewer_response_media(responses, self.thumb, 1, "42"))
        self.assertEqual([item["url"] for item in result], ["https://max.test/original.png"])
        self.assertEqual(result[0]["bytes"], self.original)


@unittest.skipUnless(os.getenv("RUN_LOCAL_BROWSER_TESTS") == "1", "local Chromium test is opt-in")
class PhotoViewerBrowserTests(PhotoFixtures, unittest.TestCase):
    def test_exact_card_viewer_delayed_original_and_unrelated_response(self):
        from playwright.sync_api import sync_playwright
        p = self.parser
        resources = {
            "/thumb.jpg": ("image/jpeg", self.thumb),
            "/original.png": ("image/png", self.original),
            "/other.png": ("image/png", self.other),
        }
        import base64
        download_url = "data:image/png;base64," + base64.b64encode(self.original).decode()
        html = """<!doctype html><style>
          #viewer {position:fixed;inset:0;background:#222;display:grid;place-items:center}
          #viewer img {max-width:70vw;max-height:70vh}
          .item img {width:160px;height:210px}
        </style>
        <div class="item" data-max-parser-message-id="max-parser-message-0">
          <img src="/thumb.jpg" onclick="openViewer()">
        </div>
        <script>
        function openViewer() {
          const viewer=document.createElement('div'); viewer.id='viewer';
          viewer.setAttribute('role','dialog');
          const img=document.createElement('img'); img.src='/thumb.jpg';
          const download=document.createElement('a'); download.href=DOWNLOAD_URL_PLACEHOLDER;
          download.download='original.png'; download.textContent='Download'; download.setAttribute('aria-label','Download');
          viewer.append(img,download); document.body.append(viewer);
          fetch('/other.png').then(r=>r.blob());
          setTimeout(()=>{img.src='/original.png'},400);
        }
        document.addEventListener('keydown',e=>{if(e.key==='Escape')document.querySelector('#viewer')?.remove()});
        </script>"""
        html = html.replace("DOWNLOAD_URL_PLACEHOLDER", repr(download_url))
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=pw.chromium.executable_path, headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 800})
                def route_request(route):
                    from urllib.parse import urlparse
                    path = urlparse(route.request.url).path
                    if path == "/chat/1":
                        route.fulfill(status=200, content_type="text/html", body=html)
                    elif path in resources:
                        content_type, data = resources[path]
                        route.fulfill(status=200, content_type=content_type, body=data)
                    else:
                        route.abort()
                page.route("**/*", route_request)
                page.goto("https://max.test/chat/1")
                page.locator(".item img").wait_for()
                urls, opened, responses = p._open_exact_photo_viewer_candidate_urls(
                    page, {"dom_id": "max-parser-message-0"}, "https://max.test/thumb.jpg", chat_id=1
                )
                self.assertTrue(opened)
                self.assertIn("https://max.test/original.png", urls)
                self.assertNotIn("https://max.test/other.png", urls)
                media = list(p._photo_viewer_response_media(responses, self.thumb, 1, "42"))
                self.assertIn(self.original, [item["bytes"] for item in media])
                self.assertNotIn(self.other, [item["bytes"] for item in media])
                downloaded = p._download_open_photo_original(page, self.thumb, 1, "42")
                self.assertIsNotNone(downloaded)
                self.assertEqual(downloaded["bytes"], self.original)
                p._close_max_photo_viewer(page)
                self.assertFalse(page.locator("#viewer").count())
                urls, opened, _ = p._open_exact_photo_viewer_candidate_urls(
                    page, {"dom_id": "max-parser-message-0"}, "https://max.test/other.png", chat_id=1
                )
                self.assertFalse(opened)
                self.assertEqual(urls, [])
                page.locator(".item").evaluate("(el) => el.setAttribute('data-message-id', '999')")
                urls, opened, _ = p._open_exact_photo_viewer_candidate_urls(
                    page, {"dom_id": "max-parser-message-0", "data_message_id": "42"},
                    "https://max.test/thumb.jpg", chat_id=1
                )
                self.assertFalse(opened)
                self.assertEqual(urls, [])
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
