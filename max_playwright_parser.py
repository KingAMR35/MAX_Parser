import re
import time
import requests
import os
import json
import hashlib
import shutil
import io
import base64
import subprocess
import sys
from difflib import SequenceMatcher
from urllib.parse import unquote, urlparse
import queue
import threading
import traceback
import tempfile
import unicodedata
import zipfile
from datetime import datetime, timedelta
from typing import List, Dict, Union
from zoneinfo import ZoneInfo
from contextlib import nullcontext
from playwright.sync_api import sync_playwright
from debug_log import logger as debug_logger, preview as log_preview

SESSIONS_DIR = "sessions"
SEEN_MESSAGES_FILE = "seen_messages.json"
PHOTO_CACHE_FILE = "seen_images.json"
# Scan a bounded catch-up window so bursts are not silently truncated. The
# per-chat cache and age checks below suppress already-sent and stale history.
MAX_MESSAGES_TO_PARSE = 100
MAX_INITIAL_MESSAGES_TO_DELIVER = 5
MAX_UNCACHED_MESSAGE_AGE = timedelta(hours=36)
MAX_MEDIA_DOWNLOAD_BYTES = 47 * 1024 * 1024
# Avoid forwarding a chat thumbnail while MAX is still loading the original.
# Set to 0 only if small source photos should also be forwarded immediately.
try:
    MAX_MIN_PHOTO_SHORT_SIDE = max(0, int(os.getenv("MAX_MIN_PHOTO_SHORT_SIDE", "640")))
except ValueError:
    MAX_MIN_PHOTO_SHORT_SIDE = 640
MEDIA_SPOOL_DIR = os.path.join(tempfile.gettempdir(), "max_parser_media")
os.makedirs(MEDIA_SPOOL_DIR, exist_ok=True)
MAX_TIMEZONE_ID = "Europe/Samara"

os.makedirs(SESSIONS_DIR, exist_ok=True)

message_cache_by_chat = {}
photo_cache_by_chat = {}
recent_post_hashes_by_chat = {}
message_signatures_by_chat = {}
message_baseline_by_chat = {}
outbound_posts_by_chat = {}
forced_reparse_message_ids_by_chat = {}
ambiguous_forced_reparse_signatures_by_chat = {}
MESSAGE_CACHE_LOCK = threading.RLock()
_MAX_HOME_NAVIGATION_LOCK = threading.Lock()
_MAX_HOME_FAILURE_UNTIL = 0.0
_MAX_HOME_FAILURE_COUNT = 0


def is_max_home_circuit_open() -> bool:
    """Whether the shared MAX homepage is still in its outage backoff window."""
    with _MAX_HOME_NAVIGATION_LOCK:
        return time.monotonic() < _MAX_HOME_FAILURE_UNTIL


def _strip_browser_video_fallback(text: str) -> str:
    """Remove text rendered inside an unsupported video element, keeping captions."""
    text = str(text or "")
    text = re.sub(
        r"(?:your browser does not support (?:this )?video|your browser does not support the video tag|"
        r"ваш браузер не поддерживает (?:это )?видео)(?:\s+\d{1,2}:\d{2})?\.?",
        " ", text, flags=re.I,
    )
    return _normalize_message_lines(text)


def _strip_document_tile_metadata(
    text: str, media_files: list[dict], filename_hints=None,
) -> str:
    """Remove MAX file-card labels even when downloading the attachment failed."""
    documents = []
    for media in media_files or []:
        if not isinstance(media, dict):
            continue
        media_type = str(media.get("type") or "").casefold()
        mime_type = str(media.get("content_type") or media.get("mime_type") or "").casefold()
        if media_type in {"document", "file", "unknown"} or mime_type.startswith("application/"):
            documents.append(media)
    filename_hints = list(filename_hints or [])
    has_file_card_hint = bool(filename_hints)
    hinted_filenames = set()
    for value in filename_hints:
        name = os.path.basename(str(value or "").strip()).casefold()
        if name and name not in {"document.file", "file", "document"}:
            hinted_filenames.add(name)
    if not documents and not hinted_filenames and not has_file_card_hint:
        return str(text or "")

    filenames = {
        os.path.basename(str(item.get("filename") or "")).strip().casefold()
        for item in documents
        if str(item.get("filename") or "").strip()
    }
    filenames.update(hinted_filenames)
    cleaned_lines = []
    for raw_line in str(text or "").replace("\r", "").split("\n"):
        line = " ".join(raw_line.split())
        normalized = line.casefold().strip(" .:·•")
        if not normalized:
            cleaned_lines.append("")
            continue
        if normalized in filenames:
            continue
        if has_file_card_hint and re.fullmatch(
            r".+\.(?:pdf|docx?|xlsx?|pptx?|zip|rar|txt|rtf|odt|ods|odp)",
            normalized,
            re.I,
        ):
            continue
        if re.fullmatch(r"(?:pdf|docx?|xlsx?|pptx?|zip|rar|txt|rtf|odt|ods|odp|файл|документ)", normalized):
            continue
        if re.fullmatch(r"(?:document|file)(?:\.(?:pdf|docx?|xlsx?|pptx?|zip|rar|txt|rtf|odt|ods|odp|bin))?", normalized):
            continue
        if re.fullmatch(r"(?:скачать|download)(?:\s*[·•|]\s*.*)?", normalized):
            continue
        if re.fullmatch(r"\d+(?:[.,]\d+)?\s*(?:bytes?|b|kb|mb|gb|кб|мб|гб)", normalized):
            continue
        # The MAX card sometimes renders the file type, name and download size
        # in a single line. Drop that line only when the card had a filename hint.
        if filenames and any(name in normalized for name in filenames) and re.search(
            r"(?:скачать|download|\bpdf\b|\bfile\b|\bdocument\b|\d+(?:[.,]\d+)?\s*(?:kb|mb|кб|мб))",
            normalized,
            re.I,
        ):
            continue
        if has_file_card_hint and re.search(
            r"\.(?:pdf|docx?|xlsx?|pptx?|zip|rar|txt|rtf|odt|ods|odp)(?:\s|$)", normalized, re.I
        ) and re.search(r"(?:скачать|download|\d+(?:[.,]\d+)?\s*(?:kb|mb|кб|мб))", normalized, re.I):
            continue
        cleaned_lines.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(cleaned_lines)).strip()


def _save_max_debug_screenshot(page, path: str, chat_id: int) -> str:
    """Best-effort diagnostics. Chromium capture does not wait for web fonts."""
    session = None
    try:
        session = page.context.new_cdp_session(page)
        result = session.send("Page.captureScreenshot", {
            "format": "png", "fromSurface": True, "captureBeyondViewport": False,
        })
        data = base64.b64decode(result["data"], validate=True)
        if not data:
            raise ValueError("empty screenshot")
        with open(path, "wb") as output:
            output.write(data)
        return path
    except Exception as exc:
        debug_logger.debug("MAX_DEBUG_CDP_FAILED chat_id=%s error_type=%s", chat_id, type(exc).__name__)
    finally:
        if session is not None:
            try:
                session.detach()
            except Exception:
                pass
    try:
        page.screenshot(path=path, full_page=False, animations="disabled", timeout=4000)
        return path
    except Exception as exc:
        debug_logger.warning("MAX_DEBUG_SCREENSHOT_SKIPPED chat_id=%s error_type=%s", chat_id, type(exc).__name__)
        return ""


def _auth_browser_should_be_headless() -> bool:
    """Keep MAX authorization in the background on every host."""
    return True


def _has_auth_captcha(page) -> bool:
    """Detect MAX's human verification without attempting to solve it."""
    try:
        body_text = page.locator("body").inner_text(timeout=500).casefold()
    except Exception:
        body_text = ""
    if any(marker in body_text for marker in (
        "not a robot",
        "verify that you are human",
        "проверка, что вы не робот",
        "подтвердите, что вы не робот",
        "captcha",
    )):
        return True

    for selector in (
        "[class*='captcha-widget' i]",
        "[id*='captcha' i]",
        "iframe[src*='captcha' i]",
        "iframe[title*='captcha' i]",
    ):
        try:
            if page.locator(selector).first.is_visible(timeout=150):
                return True
        except Exception:
            continue

    # MAX renders its verification challenge in a visible iframe whose URL
    # may be an opaque one-time link without the word "captcha" in it.
    try:
        frames = page.locator("iframe")
        for index in range(frames.count()):
            if frames.nth(index).is_visible(timeout=150):
                return True
    except Exception:
        pass
    return False


def _normalize_message_lines(text: str) -> str:
    # These private-use chars are temporary separators used while flattening
    # MAX's rich-text DOM. Never allow them to leak into a Telegram message.
    text = str(text or "").replace("\uE000", "\n").replace("\uE001", "\n")
    text = re.sub(r"[\uE002\uE003]", "", text)
    lines = [
        re.sub(r"[\t ]+", " ", line).strip()
        for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    ]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _coalesce_leading_emoji_lines(text: str, emoji_values) -> str:
    """Keep a run of MAX's visually-spaced animated emoji on one text line."""
    values = sorted(
        {str(value).strip() for value in (emoji_values or []) if str(value).strip()},
        key=len,
        reverse=True,
    )
    if not values:
        return text

    lines = str(text or "").split("\n")
    emoji_lines = []
    index = 0
    while index < len(lines):
        line = lines[index].strip()
        if not line:
            if emoji_lines:
                index += 1
                continue
            index += 1
            continue
        remainder = line
        for emoji in values:
            remainder = remainder.replace(emoji, "")
        remainder = re.sub(r"[\s\u200d\u20e3\ufe0e\ufe0f]+", "", remainder)
        if not remainder:
            emoji_lines.append(line)
            index += 1
            continue
        break

    if not emoji_lines:
        return text
    while index < len(lines) and not lines[index].strip():
        index += 1
    if index < len(lines):
        first_line = " ".join([*emoji_lines, lines[index].strip()])
        return "\n".join([first_line, *lines[index + 1:]]).strip()
    return " ".join(emoji_lines)


def _coalesce_embedded_animated_emoji_lines(text: str, emoji_values) -> str:
    """Join MAX's block-wrapped animated emoji rows back into message text."""
    values = sorted(
        {str(value).strip() for value in (emoji_values or []) if str(value).strip()},
        key=len,
        reverse=True,
    )
    if not values:
        return text

    lines = str(text or "").split("\n")

    def is_emoji_line(value):
        remainder = str(value or "").strip()
        if not remainder:
            return False
        for emoji in values:
            remainder = remainder.replace(emoji, "")
        remainder = re.sub(r"[\s\u200d\u20e3\ufe0e\ufe0f\u200b\u2060]+", "", remainder)
        return not remainder

    output = []
    index = 0
    while index < len(lines):
        if not is_emoji_line(lines[index]):
            output.append(lines[index])
            index += 1
            continue

        emoji_rows = [lines[index].strip()]
        next_index = index + 1
        while next_index < len(lines):
            while next_index < len(lines) and not lines[next_index].strip():
                next_index += 1
            if next_index >= len(lines) or not is_emoji_line(lines[next_index]):
                break
            emoji_rows.append(lines[next_index].strip())
            next_index += 1

        # Blank lines around MAX's animated emoji blocks are layout artifacts.
        while output and not output[-1].strip():
            output.pop()
        emoji_text = " ".join(emoji_rows)
        if output:
            output[-1] = f"{output[-1].rstrip()} {emoji_text}".strip()
        else:
            output.append(emoji_text)

        if next_index < len(lines) and lines[next_index].strip():
            output[-1] = f"{output[-1]} {lines[next_index].strip()}".strip()
            index = next_index + 1
        else:
            index = next_index

    return re.sub(r"\n{3,}", "\n\n", "\n".join(output)).strip()


def _message_datetime(message: dict):
    """Parse MAX's displayed date/time when available; return None if uncertain."""
    date_text = str((message or {}).get("date") or "").strip()
    time_text = str((message or {}).get("time") or "").strip()
    parsed_date = None
    for date_format in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            parsed_date = datetime.strptime(date_text, date_format).date()
            break
        except (TypeError, ValueError):
            continue
    if parsed_date is None:
        return None

    parsed_time = None
    for time_format in ("%H:%M", "%I:%M %p", "%I:%M%p"):
        try:
            parsed_time = datetime.strptime(time_text.upper(), time_format).time()
            break
        except (TypeError, ValueError):
            continue
    if parsed_time is None:
        parsed_time = datetime.min.time()
    return datetime.combine(parsed_date, parsed_time)


def _is_yesterday_or_today(message: dict, today=None) -> bool:
    """Initial startup may replay only MAX messages dated today or yesterday."""
    message_datetime = _message_datetime(message)
    if message_datetime is None:
        return False
    if today is None:
        try:
            today = datetime.now(ZoneInfo(MAX_TIMEZONE_ID)).date()
        except Exception:
            today = datetime.now().astimezone().date()
    message_date = message_datetime.date()
    return today - timedelta(days=1) <= message_date <= today


def _cap_initial_message_batch(messages: list[dict]) -> list[dict]:
    """Initial catch-up is limited to the five newest eligible messages."""
    ordered = list(messages or [])
    if len(ordered) <= MAX_INITIAL_MESSAGES_TO_DELIVER:
        return ordered
    return ordered[-MAX_INITIAL_MESSAGES_TO_DELIVER:]


def _forced_reparse_signature_token(message: dict) -> str:
    message = message or {}
    stub = _message_cache_stub(message)
    has_identity = any((
        str(stub.get("name") or "").strip().casefold() not in {"", "аноним"},
        bool(str(stub.get("text") or "").strip()),
        bool(str(stub.get("time") or "").strip()),
        bool(str(stub.get("date") or "").strip()),
        bool(stub.get("special")),
    ))
    if not has_identity:
        return ""
    signature = _get_post_text_signature(stub)
    signature_hash = hashlib.sha256(signature.encode("utf-8")).hexdigest()[:24]
    return f"reparse-v1:sig:{signature_hash}"


def _forced_reparse_tokens(message: dict) -> tuple[str, ...]:
    source_id = str((message or {}).get("source_id") or "").strip()
    if not source_id:
        return ()
    message = message or {}
    tokens = []
    if not message.get("source_id_is_index"):
        tokens.append(f"reparse-v1:id:{source_id}")
    signature_token = _forced_reparse_signature_token(message)
    if signature_token:
        tokens.append(signature_token)
    # data-index can shift when MAX inserts/reorders system rows. Bind the
    # replay to author/text/date/time instead of that unstable position.
    return tuple(tokens)


def _forced_reparse_token(message: dict) -> str:
    tokens = _forced_reparse_tokens(message)
    return tokens[0] if tokens else ""


def get_message_reparse_token(message: dict) -> str:
    """Return the durable identity used by the admin's one-message replay action."""
    return _forced_reparse_token(message)


def get_message_reparse_tokens(message: dict) -> list[str]:
    """Return stable ID and content aliases for a replay request."""
    return list(_forced_reparse_tokens(message))


def is_message_reparse_requested(message: dict, chat_id=None) -> bool:
    """Public check used by delivery code to bypass ordinary duplicate guards."""
    return _is_forced_reparse_message(message, chat_id)


def _is_forced_reparse_message(message: dict, chat_id=None) -> bool:
    tokens = _forced_reparse_tokens(message)
    if not tokens:
        return False
    try:
        target_chat_id = int(chat_id if chat_id is not None else (message or {}).get("chat_id") or 0)
    except (TypeError, ValueError):
        return False
    with MESSAGE_CACHE_LOCK:
        pending = forced_reparse_message_ids_by_chat.get(target_chat_id, set())
        if any(token.startswith("reparse-v1:id:") and token in pending for token in tokens):
            return True
        ambiguous = ambiguous_forced_reparse_signatures_by_chat.get(target_chat_id, set())
        return any(
            token.startswith("reparse-v1:sig:")
            and token in pending
            and token not in ambiguous
            for token in tokens
        )


def _refresh_ambiguous_forced_reparse_signatures(chat_id: int, messages: list[dict]) -> None:
    """Prevent a content fallback from replaying multiple identical rows."""
    counts = {}
    for message in messages or []:
        token = _forced_reparse_signature_token(message)
        if token:
            counts[token] = counts.get(token, 0) + 1
    with MESSAGE_CACHE_LOCK:
        pending = forced_reparse_message_ids_by_chat.get(int(chat_id), set())
        ambiguous_forced_reparse_signatures_by_chat[int(chat_id)] = {
            token for token, count in counts.items()
            if count > 1 and token in pending
        }


def _is_older_than_uncached_window(message: dict, now=None, chat_id=None) -> bool:
    """Reject stale catch-up rows after a chat already has an initial baseline."""
    if _is_forced_reparse_message(message, chat_id):
        return False
    message_datetime = _message_datetime(message)
    if message_datetime is None:
        source_id = str((message or {}).get("source_id") or "").strip()
        try:
            target_chat_id = int(chat_id if chat_id is not None else (message or {}).get("chat_id") or 0)
        except (TypeError, ValueError):
            target_chat_id = 0
        baseline = message_baseline_by_chat.get(target_chat_id) or {}
        high_water_id = baseline.get("high_water_id")
        if (
            source_id and not (message or {}).get("source_id_is_index")
            and high_water_id is not None
        ):
            try:
                # Without a trustworthy date, only an increasing stable MAX ID
                # can establish that this is a genuinely new message.
                return int(source_id) <= int(high_water_id)
            except (TypeError, ValueError):
                pass
        return bool(baseline.get("initialized"))
    try:
        timezone = ZoneInfo(MAX_TIMEZONE_ID)
        current = now or datetime.now(timezone)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone)
        else:
            current = current.astimezone(timezone)
        message_datetime = message_datetime.replace(tzinfo=timezone)
        return current - message_datetime > MAX_UNCACHED_MESSAGE_AGE
    except Exception:
        current = now or datetime.now().astimezone()
        if current.tzinfo is not None:
            current = current.replace(tzinfo=None)
        return current - message_datetime > MAX_UNCACHED_MESSAGE_AGE


def _message_baseline_identity(message: dict) -> str:
    """Identity used only to keep a chat's initial history boundary."""
    source_id = str((message or {}).get("source_id") or "").strip()
    if source_id and not (message or {}).get("source_id_is_index"):
        return f"id:{source_id}"
    media_urls = []
    for group in (message.get("image_url_candidates") or []):
        if isinstance(group, list) and group:
            media_urls.append(str(group[0] or ""))
    if not media_urls:
        media_urls.extend(str(url) for url in (message.get("images") or []) if url)
    for item in (message.get("documents") or []) + (message.get("attachments") or []):
        if isinstance(item, dict) and item.get("url"):
            media_urls.append(str(item["url"]))
    if media_urls:
        metadata = _delivery_row_metadata(message)
        value = metadata + "|" + normalize_for_hash(message.get("text") or "") + "|" + "|".join(sorted(set(media_urls)))
        return "row-media:" + hashlib.sha256(value.encode()).hexdigest()
    return f"sig:{_get_post_text_signature(message or {})}"


def _build_message_baseline(messages: list[dict], initial_candidates: list[dict]) -> dict:
    initial_ids = {_message_baseline_identity(message) for message in initial_candidates}
    older_messages = [
        message for message in messages
        if _message_baseline_identity(message) not in initial_ids
    ]
    numeric_ids = []
    for message in messages:
        source_id = str(message.get("source_id") or "").strip()
        if source_id and not message.get("source_id_is_index") and re.fullmatch(r"-?\d+", source_id):
            numeric_ids.append(int(source_id))
    newest_datetime = _message_datetime(messages[-1]) if messages else None
    return {
        "initialized": True,
        "high_water_id": max(numeric_ids) if numeric_ids else None,
        "initial_keys": sorted(initial_ids),
        "older_keys": sorted({_message_baseline_identity(message) for message in older_messages}),
        "boundary_datetime": newest_datetime.isoformat(timespec="minutes") if newest_datetime else "",
    }


def _select_initial_max_messages(messages: list[dict], chat_id: int):
    """Select bounded recent history without replaying previously delivered rows."""
    recent, baseline = [], []
    known = 0
    for candidate in messages:
        if _is_forced_reparse_message(candidate, chat_id):
            recent.append(candidate)
        elif not _is_yesterday_or_today(candidate):
            baseline.append(candidate)
        elif (
            _message_can_be_prefiltered(candidate, chat_id)
            and not is_new_message(_message_cache_stub(candidate), chat_id=chat_id)
        ):
            known += 1
            baseline.append(candidate)
        else:
            recent.append(candidate)
    forced = [item for item in recent if _is_forced_reparse_message(item, chat_id)]
    ordinary = [item for item in recent if not _is_forced_reparse_message(item, chat_id)]
    slots = max(0, MAX_INITIAL_MESSAGES_TO_DELIVER - len(forced))
    kept_ids = {id(item) for item in [*(ordinary[-slots:] if slots else []), *forced]}
    selected = [item for item in messages if id(item) in kept_ids]
    baseline.extend(item for item in recent if id(item) not in kept_ids)
    return selected, baseline, known


def _baseline_for_connection_generation(baseline: dict, generation: str):
    """Reset only when a known connection generation has actually changed."""
    state = dict(baseline or {})
    generation = str(generation or "").strip()
    if not generation or not state.get("initialized"):
        return state, False
    stored_generation = str(state.get("connection_generation") or "").strip()
    if stored_generation and stored_generation != generation:
        return {}, True
    if not stored_generation:
        state["connection_generation"] = generation
    return state, False


def _message_is_before_initial_boundary(message: dict, baseline: dict, chat_id=None) -> bool:
    """Suppress pre-connection history while allowing the recent initial batch and later posts."""
    if _is_forced_reparse_message(message, chat_id):
        return False
    identity = _message_baseline_identity(message)
    initial_keys = set(baseline.get("initial_keys") or [])
    has_index_identity = bool(message.get("source_id_is_index"))
    # An attachment-only row has no unique text signature. Its position can
    # also be reused when MAX virtualizes the list.
    usable_identity = (
        not has_index_identity or _has_media_independent_content(message)
        or identity.startswith("row-media:")
    )
    if usable_identity and identity in initial_keys:
        return False
    if usable_identity and identity in set(baseline.get("older_keys") or []):
        return True

    source_id = str(message.get("source_id") or "").strip()
    high_water_id = baseline.get("high_water_id")
    boundary_text = str(baseline.get("boundary_datetime") or "").strip()
    if boundary_text:
        try:
            boundary_datetime = datetime.fromisoformat(boundary_text)
            message_datetime = _message_datetime(message)
            if message_datetime is not None:
                if message_datetime < boundary_datetime:
                    return True
                if message_datetime > boundary_datetime:
                    return False
                # MAX timestamps have minute precision. A newly arrived row in
                # the boundary minute must reach the duplicate cache check.
                return False
        except (TypeError, ValueError):
            pass

    if source_id and not message.get("source_id_is_index") and high_water_id is not None:
        try:
            return int(source_id) <= int(high_water_id)
        except (TypeError, ValueError):
            pass
    return False


def _collapse_duplicate_index_rows(messages: list[dict]) -> list[dict]:
    """Collapse near-identical long cards when MAX provides only recycled DOM indexes."""
    output = []

    def quality(message):
        text = str(message.get("text") or "")
        media_count = sum(
            len(message.get(key) or [])
            for key in ("images", "documents", "attachments", "emoji_image_urls")
        )
        return len(text), media_count

    for message in messages or []:
        text = normalize_for_hash(message.get("text") or "")
        has_message_timestamp = bool(
            str(message.get("date") or "").strip()
            and str(message.get("time") or "").strip()
        )
        if message.get("source_id_is_index") and has_message_timestamp and len(text) >= 120:
            duplicate_index = None
            for index in range(max(0, len(output) - 30), len(output)):
                previous = output[index]
                if not previous.get("source_id_is_index") or not str(previous.get("time") or "").strip():
                    continue
                if (
                    normalize_for_hash(previous.get("name") or "").casefold()
                    != normalize_for_hash(message.get("name") or "").casefold()
                    or str(previous.get("date") or "") != str(message.get("date") or "")
                    or str(previous.get("time") or "") != str(message.get("time") or "")
                ):
                    continue
                previous_text = normalize_for_hash(previous.get("text") or "")
                if len(previous_text) < 120:
                    continue
                previous_folded, current_folded = previous_text.casefold(), text.casefold()
                truncated = any(value.endswith(("…", "...")) for value in (previous_folded, current_folded))
                if (previous_folded == current_folded or
                        (truncated and SequenceMatcher(None, previous_folded, current_folded).ratio() >= 0.92)):
                    duplicate_index = index
                    break
            if duplicate_index is not None:
                previous = output[duplicate_index]
                if quality(message) > quality(previous):
                    output[duplicate_index] = message
                debug_logger.warning(
                    "MAX_DUPLICATE_INDEX_ROW_COLLAPSED source_id=%s duplicate_source_id=%s similarity=high",
                    previous.get("source_id") or "?", message.get("source_id") or "?",
                )
                continue
        output.append(message)
    return output


def _order_max_messages(messages: list[dict]) -> list[dict]:
    """Order by parsed message timestamp; IDs are a fallback when dates are missing."""
    ordered = list(messages or [])
    if len(ordered) < 2:
        return ordered

    message_datetimes = [_message_datetime(message) for message in ordered]
    if all(value is not None for value in message_datetimes):
        dom_order_descending = bool(ordered[0].get("dom_order_descending"))
        return sorted(
            ordered,
            key=lambda message: (
                _message_datetime(message),
                -int(message.get("idx") or 0) if dom_order_descending else int(message.get("idx") or 0),
            ),
        )

    stable_ids = []
    for message in ordered:
        source_id = str(message.get("source_id") or "").strip()
        if message.get("source_id_is_index") or not re.fullmatch(r"-?\d+", source_id):
            stable_ids = []
            break
        stable_ids.append(int(source_id))
    if len(stable_ids) == len(ordered) and len(set(stable_ids)) == len(stable_ids):
        return [message for _, message in sorted(zip(stable_ids, ordered), key=lambda pair: pair[0])]

    if bool(ordered[0].get("dom_order_descending")):
        ordered.reverse()
    return ordered

#! ==========================================
#! 1. QR-АВТОРИЗАЦИЯ
#! ==========================================

def _needs_device_password_setup(page) -> bool:
    """MAX can reject a new device until a sign-in password is set on a trusted device."""
    try:
        body_text = page.locator("body").inner_text(timeout=500).casefold()
    except Exception:
        return False
    markers = (
        "set a password on the device",
        "you've signed in to max on",
        "then you'll be able to sign in here",
        "set sign-in password",
        "set a sign-in password",
        "установите пароль на устройстве",
        "задайте пароль на устройстве",
        "задать пароль на устройстве",
        "сначала установите пароль",
        "затем вы сможете войти здесь",
        "пароль для входа на устройстве",
    )
    return any(marker in body_text for marker in markers)


def _is_logged_in(page) -> bool:
    try:
        page_content = page.content()
        if len(page_content) < 1000:
            return False
        current_url = page.url.lower()
        current_path = urlparse(current_url).path.lower()
        if re.search(r"/(?:auth|login|signin|sign-in)(?:/|$)", current_path):
            return False

        # MAX may accept the one-time code but still block this browser until
        # the account owner sets a sign-in password on a trusted device.
        if _needs_device_password_setup(page):
            return False

        # Never treat an unfinished challenge as a successful login. MAX may
        # remove the phone form briefly while switching to its code/CAPTCHA step.
        if _get_password_input(page) or _get_login_code_input(page) or _get_phone_input(page):
            return False

        try:
            body_text = page.locator("body").inner_text(timeout=1000).casefold()
        except Exception:
            body_text = ""
        login_text_markers = (
            "sign in to max via qr code",
            "scan the qr code to sign in",
            "sign in with phone number",
            "enter your phone number",
            "enter the verification code",
            "enter code",
            "code was sent",
            "code has been sent",
            "we sent a code",
            "we've sent a code",
            "enter the code we sent",
            "check your phone",
            "text message",
            "sms code",
            "verify your phone",
            "войти по номеру телефона",
            "введите номер телефона",
            "введите код",
            "код подтверждения",
            "код отправлен",
            "мы отправили код",
            "выслали код",
            "проверьте телефон",
            "смс",
            "подтвердите номер",
        )
        if any(marker in body_text for marker in login_text_markers):
            return False

        login_indicators = (
            "input[type='password']",
            "input[type='tel']",
            "input[autocomplete='one-time-code']",
            "input[name*='otp' i]",
            "input[name*='code' i]",
            "div[class*='qr' i]",
            "canvas[class*='qr' i]",
            "img[class*='qr' i]",
            "button:has-text('Sign in')",
            "button:has-text('Войти')",
            "text=Sign in with phone number",
        )
        for selector in login_indicators:
            try:
                if page.locator(selector).first.is_visible(timeout=150):
                    return False
            except Exception:
                continue
        return True
    except Exception as e:
        print(f"️ Ошибка проверки авторизации: {e}")
        return False

def _goto_max_with_retry(page, url: str, chat_id: int, stage: str, timeout: int = 60000, max_attempts: int = 4):
    """Navigate on the initial response, then retry transient MAX network/timeouts."""
    global _MAX_HOME_FAILURE_UNTIL, _MAX_HOME_FAILURE_COUNT
    retryable_errors = (
        "err_connection_closed",
        "err_connection_reset",
        "err_connection_aborted",
        "err_connection_refused",
        "err_timed_out",
        "err_network_changed",
        "err_name_not_resolved",
        "err_tunnel_connection_failed",
        "err_internet_disconnected",
        "err_ssl_protocol_error",
    )
    parsed_url = urlparse(str(url or ""))
    is_home = (parsed_url.hostname or "").casefold() == "web.max.ru" and parsed_url.path in {"", "/"}
    lock_context = _MAX_HOME_NAVIGATION_LOCK if is_home else nullcontext()
    # Parallel chats used to hit the same MAX homepage at once. Serialize only
    # this shared navigation and pause sibling parsers briefly after an outage.
    with lock_context:
        now = time.monotonic()
        if is_home and now < _MAX_HOME_FAILURE_UNTIL:
            remaining = max(1, int(_MAX_HOME_FAILURE_UNTIL - now))
            debug_logger.info(
                "MAX_HOME_CIRCUIT_OPEN chat_id=%s retry_in_seconds=%s failures=%s",
                chat_id, remaining, _MAX_HOME_FAILURE_COUNT,
            )
            raise RuntimeError(
                "MAX_WEB_UNAVAILABLE: MAX Web временно недоступен; автоматическая повторная проверка запланирована"
            )

        # Waiting for the first response lets the SPA load its UI afterwards.
        # MAX Web can take longer than a short 15-second window to accept the
        # connection, so give the initial response up to 30 seconds. Keep one
        # bounded retry for transient network failures.
        effective_timeout = min(max(1000, int(timeout)), 30000)
        attempt_limit = min(max(1, int(max_attempts)), 2)
        for attempt in range(1, attempt_limit + 1):
            try:
                response = page.goto(url, timeout=effective_timeout, wait_until="commit")
                if is_home:
                    _MAX_HOME_FAILURE_UNTIL = 0.0
                    _MAX_HOME_FAILURE_COUNT = 0
                return response
            except Exception as exc:
                error_text = str(exc).lower()
                network_error = next(
                    (marker.upper() for marker in retryable_errors if marker in error_text),
                    type(exc).__name__,
                )
                is_timeout = "timeout" in error_text or "timed out" in error_text
                is_retryable = is_timeout or any(
                    marker in error_text for marker in retryable_errors
                )
                if attempt >= attempt_limit or not is_retryable:
                    debug_logger.error(
                        "MAX_NAVIGATION_FAILED chat_id=%s stage=%s attempts=%s error=%s",
                        chat_id, stage, attempt, network_error,
                    )
                    if is_home and is_retryable:
                        _MAX_HOME_FAILURE_COUNT = min(_MAX_HOME_FAILURE_COUNT + 1, 4)
                        cooldown_seconds = min(60 * (2 ** (_MAX_HOME_FAILURE_COUNT - 1)), 300)
                        _MAX_HOME_FAILURE_UNTIL = time.monotonic() + cooldown_seconds
                        debug_logger.warning(
                            "MAX_HOME_CIRCUIT_OPENED chat_id=%s retry_in_seconds=%s failures=%s",
                            chat_id, cooldown_seconds, _MAX_HOME_FAILURE_COUNT,
                        )
                        raise RuntimeError(
                            f"MAX_WEB_UNAVAILABLE: {type(exc).__name__}: {log_preview(exc, 240)}"
                        ) from exc
                    raise
                delay_seconds = 2
                debug_logger.warning(
                    "MAX_NAVIGATION_RETRY chat_id=%s stage=%s attempt=%s/%s delay_seconds=%s error=%s",
                    chat_id, stage, attempt + 1, attempt_limit, delay_seconds, network_error,
                )
                print(
                    f"[{chat_id}] ⚠️ Сетевой сбой при этапе «{stage}». "
                    f"Повтор {attempt + 1}/{attempt_limit} через {delay_seconds} сек."
                )
                time.sleep(delay_seconds)


def _is_max_host(host):
    host = str(host or "").lower().rstrip(".")
    return host == "max.ru" or host.endswith(".max.ru")


def _max_chat_route_is_open(requested_url, current_url):
    """Accept MAX's canonical chat routes while rejecting home/login redirects."""
    requested_url = str(requested_url or "").strip()
    current_url = str(current_url or "").strip()
    requested = urlparse(requested_url)
    current = urlparse(current_url)
    path = current.path.rstrip("/").lower()
    blocked_paths = {"", "/", "/auth", "/login", "/signin", "/sign-in"}
    return bool(
        _is_max_host(requested.hostname)
        and _is_max_host(current.hostname)
        and path not in blocked_paths
    )

def _get_password_input(page):
    password_selectors = [
        "input[type='password']",
        "input[name='password']",
        "input[name='passwd']",
        "input[placeholder*='пароль' i]",
        "input[placeholder*='password' i]",
        "input[placeholder*='Password' i]",
        "input[autocomplete='current-password']",
        "input[autocomplete='current-password' i]"
    ]
    for sel in password_selectors:
        try:
            el = page.locator(sel).first
            if el.is_visible(timeout=150):
                return el
        except:
            continue
    return None

def _get_phone_input(page):
    selectors = [
        "input[type='tel']",
        "input[autocomplete='tel']",
        "input[autocomplete='tel-national']",
        "input[inputmode='tel']",
        "input[name*='phone' i]",
        "input[placeholder*='телефон' i]",
        "input[placeholder*='phone' i]",
        "input[aria-label*='телефон' i]",
        "input[aria-label*='phone' i]",
    ]
    for selector in selectors:
        try:
            element = page.locator(selector).first
            if element.is_visible(timeout=250):
                return element
        except Exception:
            continue
    return None


def _wait_for_phone_input(page, timeout_seconds: float = 15.0):
    deadline = time.monotonic() + timeout_seconds
    while True:
        phone_input = _get_phone_input(page)
        if phone_input:
            return phone_input
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        page.wait_for_timeout(min(250, max(1, int(remaining * 1000))))


def _get_login_code_input(page):
    try:
        body_text = page.locator("body").inner_text(timeout=500).casefold()
    except Exception:
        body_text = ""
    code_prompt_markers = (
        "verification code",
        "enter code",
        "enter the code",
        "code was sent",
        "code has been sent",
        "we sent a code",
        "we've sent a code",
        "enter the code we sent",
        "check your phone",
        "text message",
        "check your messages",
        "sms code",
        "код подтверждения",
        "введите код",
        "код отправлен",
        "мы отправили код",
        "код отправлен на",
        "проверьте телефон",
        "смс",
        "проверьте сообщения",
    )
    code_prompt_visible = any(marker in body_text for marker in code_prompt_markers)
    explicit_code_selectors = [
        "input[autocomplete='one-time-code']",
        "input[name*='otp' i]",
        "input[name*='verification' i]",
        "input[name*='code' i]",
        "input[placeholder*='код' i]",
        "input[placeholder*='code' i]",
        "input[aria-label*='код' i]",
        "input[aria-label*='code' i]",
    ]
    # A semantic OTP field is strong evidence that MAX advanced, even if the
    # UI keeps the phone number visible beside it during a transition.
    for selector in explicit_code_selectors:
        try:
            element = page.locator(selector).first
            if not element.is_visible(timeout=150):
                continue
            hints = " ".join(
                str(element.get_attribute(attribute) or "")
                for attribute in ("name", "placeholder", "aria-label", "autocomplete")
            )
            if re.search(r"phone|телефон|номер", hints, re.I):
                continue
            return element
        except Exception:
            continue

    phone_input = _get_phone_input(page)
    # MAX sometimes renders the OTP control as a lone one-character input and
    # does not show any recognizable prompt text. Once the phone field is gone,
    # that control is still the code input and must receive the whole code path.
    if code_prompt_visible or not phone_input:
        try:
            candidates = page.locator("input")
            for index in range(candidates.count()):
                element = candidates.nth(index)
                if not element.is_visible(timeout=150):
                    continue
                if element.evaluate("el => el.maxLength === 1", timeout=200) is not True:
                    continue
                hints = " ".join(
                    str(element.get_attribute(attribute) or "")
                    for attribute in (
                        "type", "name", "placeholder", "aria-label",
                        "autocomplete", "inputmode", "data-testid",
                    )
                )
                if not re.search(r"phone|телефон|номер|\btel\b|search|поиск", hints, re.I):
                    return element
        except Exception:
            pass
    if not code_prompt_visible:
        return None
    # Some MAX screens keep the phone field in the DOM after switching to the
    # SMS step. Search the explicit code-step inputs anyway, while excluding
    # the phone/search controls themselves.
    selectors = [
        "input[inputmode='numeric']",
        "input[maxlength='1']",
        "input[type='text']",
        "[role='textbox']",
        "[contenteditable='true']",
    ]
    for selector in selectors:
        try:
            element = page.locator(selector).first
            if not element.is_visible(timeout=150):
                continue
            hints = " ".join(
                str(element.get_attribute(attribute) or "")
                for attribute in (
                    "type", "name", "placeholder", "aria-label",
                    "autocomplete", "inputmode", "data-testid",
                )
            )
            if re.search(r"phone|телефон|номер|\btel\b|tel-national", hints, re.I):
                continue
            if re.search(r"search|поиск", hints, re.I) and not re.search(
                r"otp|verification|code|код|one-time", hints, re.I
            ):
                continue
            return element
        except Exception:
            continue
    return None


def _get_unlabeled_otp_input(page, value: str):
    """Find a code cell when MAX omits code-related labels and prompt text."""
    if not re.fullmatch(r"\d{4,8}", value or "") or _get_password_input(page):
        return None
    for selector in (
        "input[autocomplete='one-time-code']",
        "input[name*='otp' i]",
        "input[maxlength='1']",
        "input[inputmode='numeric']",
        "input[type='number']",
        "input[type='text']",
        "[role='textbox']",
        "[contenteditable='true']",
    ):
        try:
            candidates = page.locator(selector)
            for index in range(candidates.count()):
                element = candidates.nth(index)
                if not element.is_visible(timeout=150):
                    continue
                hints = " ".join(
                    str(element.get_attribute(attribute) or "")
                    for attribute in (
                        "type", "name", "placeholder", "aria-label",
                        "autocomplete", "inputmode", "data-testid",
                    )
                )
                if element.get_attribute("type") == "tel":
                    continue
                if re.search(r"phone|телефон|номер|\btel\b|tel-national|search|поиск|password|пароль", hints, re.I):
                    continue
                return element
        except Exception:
            continue
    return None


def _visible_otp_cells(page, reference_input=None, deduplicate=True):
    """Return OTP cells, including MAX's six numeric inputs without maxlength."""
    try:
        reference_box = reference_input.bounding_box() if reference_input else None
    except Exception:
        reference_box = None

    # MAX's current code screen is a row of six numeric inputs. Only the first
    # advertises autocomplete=one-time-code; none has maxlength=1. Find their
    # nearest shared row by layout and numeric inputmode instead of treating
    # the first input as the entire OTP field.
    if reference_input:
        try:
            reference_input.evaluate("""reference => {
                const visible = el => {
                    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
                    return r.width > 0 && r.height > 0 && s.display !== 'none' &&
                        s.visibility !== 'hidden' && !el.disabled && !el.readOnly;
                };
                let parent = reference.parentElement;
                for (let depth = 0; parent && depth < 7; depth++, parent = parent.parentElement) {
                    const inputs = [...parent.querySelectorAll('input')].filter(el =>
                        visible(el) && el.inputMode === 'numeric' && el.type !== 'password');
                    if (inputs.length < 4 || inputs.length > 8 || !inputs.includes(reference)) continue;
                    const ordered = inputs.map(el => ({el, rect: el.getBoundingClientRect()}))
                        .sort((a,b) => a.rect.left - b.rect.left);
                    const first = ordered[0].rect;
                    const sameRow = ordered.every(item =>
                        Math.abs(item.rect.top - first.top) <= Math.max(12, first.height * 0.3));
                    const similarSize = ordered.every(item =>
                        item.rect.width >= 18 && item.rect.width <= 100 &&
                        Math.abs(item.rect.height - first.height) <= Math.max(8, first.height * 0.25));
                    if (!sameRow || !similarSize) continue;
                    ordered.forEach((item, index) => item.el.setAttribute('data-maxparser-otp-cell', String(index)));
                    return ordered.length;
                }
                return 0;
            }""", timeout=500)
        except Exception:
            pass

    marked = page.locator("input[data-maxparser-otp-cell]")
    try:
        marked_count = marked.count()
    except Exception:
        marked_count = 0
    candidates = marked if marked_count >= 4 else page.locator("input")
    fields = []
    for index in range(candidates.count()):
        field = candidates.nth(index)
        try:
            if not field.is_visible(timeout=150):
                continue
            if marked_count < 4 and field.evaluate("el => el.maxLength === 1", timeout=200) is not True:
                continue
            box = field.bounding_box()
            if not box:
                continue
            y, x = float(box.get("y", 0)), float(box.get("x", index))
            if reference_box:
                # Avoid unrelated one-character controls elsewhere in the MAX
                # page; segmented verification cells share the same visual row.
                row_tolerance = max(18.0, float(reference_box.get("height", 0)) * 1.5)
                if abs(y - float(reference_box.get("y", y))) > row_tolerance:
                    continue
            fields.append((y, x, field))
        except Exception:
            continue
    fields.sort(key=lambda item: (item[0], item[1]))
    if not deduplicate:
        return [item[2] for item in fields]
    # Some MAX layouts expose several inputs over the same visual box. Treat
    # those as one native field and use paste/typing instead of clicking the
    # same spot repeatedly (which would overwrite the first cell).
    unique_fields = []
    seen_positions = []
    for y, x, field in fields:
        if any(abs(y - seen_y) < 3 and abs(x - seen_x) < 3 for seen_y, seen_x in seen_positions):
            continue
        seen_positions.append((y, x))
        unique_fields.append(field)
    return unique_fields


def _auth_control_has_focus(control) -> bool:
    """Check focus correctly for controls inside an open Shadow DOM root."""
    try:
        return bool(control.evaluate("""el => {
            const root = el.getRootNode();
            return el.matches(':focus') || document.activeElement === el ||
                (root && root.activeElement === el);
        }""", timeout=300))
    except Exception:
        return False


def _auth_control_is_single_cell(control) -> bool:
    try:
        return bool(control.evaluate("el => el.maxLength === 1", timeout=200))
    except Exception:
        return False


def _focus_auth_control(control, caret="end") -> bool:
    """Focus an auth control in the document or an open Shadow DOM root."""
    try:
        return bool(control.evaluate("""(el, caret) => {
            el.focus({preventScroll: true});
            if (typeof el.setSelectionRange === 'function') {
                const point = caret === 'start' ? 0 : el.value.length;
                el.setSelectionRange(point, point);
            }
            const root = el.getRootNode();
            return el.matches(':focus') || document.activeElement === el ||
                (root && root.activeElement === el);
        }""", caret, timeout=500))
    except Exception:
        return False


def _clear_single_otp_control(page, target, repeats=8) -> bool:
    """Clear OTP state with keyboard events, including MAX's custom OTP widgets."""
    if not target:
        return False
    if not _focus_auth_control(target):
        # Avoid repeated physical clicks: MAX may reset its OTP widget on click.
        try:
            target.click(timeout=800, force=True)
        except Exception:
            pass
        _focus_auth_control(target)
    try:
        page.keyboard.press("Meta+A" if sys.platform == "darwin" else "Control+A")
        page.keyboard.press("Backspace")
        for _ in range(repeats):
            _focus_auth_control(target)
            page.keyboard.press("Backspace")
            page.wait_for_timeout(20)
        if not re.sub(r"\D", "", _read_auth_input_text(target)):
            return True
    except Exception:
        pass
    try:
        target.fill("", timeout=700)
        return not re.sub(r"\D", "", _read_auth_input_text(target))
    except Exception:
        return False


def _focus_max_auth_input(page) -> bool:
    """Focus the visible MAX auth field without a chain of slow locator waits."""
    try:
        return bool(page.evaluate("""() => {
            const deepActive = () => {
                let active = document.activeElement;
                while (active && active.shadowRoot && active.shadowRoot.activeElement) {
                    active = active.shadowRoot.activeElement;
                }
                return active;
            };
            const collectFields = root => {
                const found = [...root.querySelectorAll('input, textarea, [contenteditable="true"], [role="textbox"]')];
                for (const host of root.querySelectorAll('*')) {
                    if (host.shadowRoot) found.push(...collectFields(host.shadowRoot));
                }
                return found;
            };
            const visible = el => {
                const r = el.getBoundingClientRect();
                const s = getComputedStyle(el);
                return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
            };
            const fields = collectFields(document)
                .filter(el => visible(el) && !el.disabled && !el.readOnly);
            if (!fields.length) return false;
            const info = el => [el.type, el.name, el.id, el.placeholder,
                el.getAttribute('aria-label'), el.getAttribute('autocomplete'),
                el.getAttribute('inputmode'), el.getAttribute('data-testid')].join(' ').toLowerCase();
            const pageText = (document.body?.innerText || '').toLowerCase();
            if (/set a password on the device|you've signed in to max on|задать пароль на устройстве|установите пароль на устройстве/.test(pageText)) return false;
            if (/captcha|i'm not a robot|i am not a robot|verify you are human|я не робот|подтвердите, что вы человек|проверка безопасности/.test(pageText)) return false;
            const codePrompt = /verification code|enter code|code was sent|we sent a code|sms code|код подтверждения|введите код|код отправлен|проверьте телефон|смс/.test(pageText);
            const semanticCode = fields.find(el => /one-time-code|otp|verification|verify|sms|(?:^|[ _-])code(?:$|[ _-])|код подтверждения|код проверки/.test(info(el)) && !/phone|телефон|номер/.test(info(el)));
            const phone = fields.find(el => el.type === 'tel' || /autocomplete=["']?tel|phone|телефон|номер/.test(info(el)));
            const password = fields.find(el => el.type === 'password' || /current-password|password|пароль/.test(info(el)));
            const segmentedCode = fields
                .filter(el => el.maxLength === 1 && !/phone|телефон|номер|search|поиск/.test(info(el)))
                .sort((a, b) => {
                    const ar = a.getBoundingClientRect(), br = b.getBoundingClientRect();
                    return Math.abs(ar.top - br.top) > 2 ? ar.top - br.top : ar.left - br.left;
                })[0];
            const numericCode = codePrompt && fields.find(el => /numeric|one-time-code/.test(info(el)) && !/phone|телефон|номер/.test(info(el)));
            const target = semanticCode || (codePrompt || !phone ? segmentedCode : null) || phone || password || numericCode;
            if (!target) return false;
            target.focus({preventScroll: true});
            return target.matches(':focus') || deepActive() === target;
        }"""))
    except Exception:
        return False


def _clear_max_auth_input(page) -> bool:
    """Clear the current auth field, including MAX's segmented code boxes."""
    code_input = _get_login_code_input(page)
    if code_input:
        try:
            otp_cells = _visible_otp_cells(page, code_input)
            if len(otp_cells) >= 4:
                for cell in otp_cells:
                    cell.fill("", timeout=700)
                _focus_max_auth_input(page)
                return True
            if _auth_control_is_single_cell(code_input):
                if otp_cells:
                    for field in otp_cells:
                        _clear_single_otp_control(page, field, repeats=2)
                    _focus_max_auth_input(page)
                    return True
            if not _clear_single_otp_control(page, code_input):
                return False
            _focus_max_auth_input(page)
            return True
        except Exception:
            return False
    target = _get_password_input(page) or _get_phone_input(page)
    if not target:
        return False
    try:
        target.fill("", timeout=1000)
        _focus_max_auth_input(page)
        return True
    except Exception:
        return False


def _backspace_max_auth_input(page) -> bool:
    """Delete one character from MAX's active phone, code, or password field."""
    code_input = _get_login_code_input(page)
    try:
        if code_input:
            otp_cells = _visible_otp_cells(page, code_input)
            if len(otp_cells) >= 4:
                target = next(
                    (field for field in reversed(otp_cells) if field.input_value(timeout=200)),
                    otp_cells[-1],
                )
                if not _focus_auth_control(target):
                    target.click(timeout=500, force=True)
                    _focus_auth_control(target)
                page.keyboard.press("Backspace")
                return True
        if code_input and _auth_control_is_single_cell(code_input):
            visible_fields = _visible_otp_cells(page, code_input)
            if visible_fields:
                target = next(
                    (field for field in reversed(visible_fields) if field.input_value(timeout=200)),
                    visible_fields[-1],
                )
                if not _focus_auth_control(target):
                    target.click(timeout=500, force=True)
                    _focus_auth_control(target)
                page.keyboard.press("Backspace")
                return True
        target = code_input or _get_password_input(page) or _get_phone_input(page)
        if not target:
            return False
        if code_input:
            if not _focus_auth_control(target):
                target.click(timeout=800, force=True)
                _focus_auth_control(target)
            page.keyboard.press("Backspace")
        else:
            target.evaluate("""el => {
                el.focus({preventScroll: true});
                if (typeof el.setSelectionRange === 'function') {
                    const end = el.value.length;
                    el.setSelectionRange(end, end);
                }
            }""", timeout=300)
            target.press("Backspace", timeout=300)
        return True
    except Exception:
        return False


def _fill_login_code(page, code_input, digits: str) -> bool:
    try:
        if not re.fullmatch(r"\d{4,8}", digits or ""):
            return False

        # Keep a safe trace of which input mechanisms MAX accepted. Never
        # record the code itself; this is used only in an error returned to
        # the login page if every method fails.
        page._max_login_code_attempts = []

        def record_attempt(method):
            value = re.sub(r"\D", "", _read_auth_input_text(code_input))
            focused = _auth_control_has_focus(code_input)
            page._max_login_code_attempts.append(f"{method}={len(value)}/{len(digits)}@focus:{int(focused)}")
            return value

        max_length = "1" if _auth_control_is_single_cell(code_input) else str(code_input.get_attribute("maxlength") or "")

        # Handle genuinely separate cells first. Click and send one real key
        # event per visible cell, left-to-right; never send a whole code to the
        # first one-character box.
        cells = _visible_otp_cells(page, code_input)
        if len(cells) >= len(digits):
            cells = cells[:len(digits)]
            for cell in cells:
                cell.fill("", timeout=700)
            page.wait_for_timeout(80)
            for cell, digit in zip(cells, digits):
                cell.click(timeout=1000)
                page.keyboard.press(digit)
                page.wait_for_timeout(45)
                if re.sub(r"\D", "", cell.input_value(timeout=300)) != digit:
                    break
            if _login_code_value_accepted(page, code_input, digits):
                return True
            if _max_login_advanced_after_code(page, code_input):
                return True

        # The single MAX control explicitly advertises autocomplete=one-time-code.
        # Treat the six digits as one browser OTP autofill replacement event,
        # rather than six ordinary character events (which MAX currently
        # reduces to the first digit in this UI).
        autocomplete = str(code_input.get_attribute("autocomplete") or "").casefold()
        if max_length != "1" and "one-time-code" in autocomplete:
            _clear_otp_fields(page, code_input)
            try:
                code_input.evaluate("""(el, code) => {
                    el.focus({preventScroll: true});
                    const proto = el.tagName === 'TEXTAREA'
                        ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
                    const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
                    if (setter) setter.call(el, code); else el.value = code;
                    el.dispatchEvent(new InputEvent('input', {
                        bubbles: true, inputType: 'insertReplacementText', data: code
                    }));
                    el.dispatchEvent(new Event('change', {bubbles: true}));
                }""", digits, timeout=1000)
                page.wait_for_timeout(120)
                record_attempt("otp-autofill")
                if _login_code_value_accepted(page, code_input, digits):
                    return True
                if _max_login_advanced_after_code(page, code_input):
                    return True
            except Exception:
                pass

        # Some controlled OTP widgets discard a bulk replacement and only
        # update their state when receiving one insertText event at a time.
        # Set the cumulative prefix before each event so the component always
        # sees the full value reached so far, even if it rerenders the input.
        if max_length != "1" and "one-time-code" in autocomplete:
            _clear_otp_fields(page, code_input)
            stepwise_ok = True
            for index, digit in enumerate(digits, start=1):
                current_input = _get_login_code_input(page) or code_input
                try:
                    current_input.evaluate("""(el, payload) => {
                        const {prefix, digit} = payload;
                        el.focus({preventScroll: true});
                        const proto = el.tagName === 'TEXTAREA'
                            ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
                        const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
                        if (setter) setter.call(el, prefix); else el.value = prefix;
                        el.dispatchEvent(new InputEvent('input', {
                            bubbles: true, inputType: 'insertText', data: digit
                        }));
                    }""", {"prefix": digits[:index], "digit": digit}, timeout=1000)
                except Exception:
                    stepwise_ok = False
                    break
                page.wait_for_timeout(60)
                record_attempt(f"otp-digit-{index}")
                if _max_login_advanced_after_code(page, current_input):
                    return True
            if stepwise_ok:
                current_input = _get_login_code_input(page) or code_input
                try:
                    current_input.evaluate("el => el.dispatchEvent(new Event('change', {bubbles:true}))", timeout=500)
                except Exception:
                    pass
                page.wait_for_timeout(120)
                if _login_code_value_accepted(page, current_input, digits):
                    return True
                if _max_login_advanced_after_code(page, current_input):
                    return True

        # MAX can blur/remount its single one-time-code input after every
        # character. Reacquire and focus the input before EACH digit, then put
        # the caret at the end so the next key appends instead of replacing
        # the first one. A single `press_sequentially` call only focuses once,
        # which is insufficient for that UI behavior.
        if max_length != "1":
            _clear_otp_fields(page, code_input)
            for index, digit in enumerate(digits, start=1):
                current_input = _get_login_code_input(page) or code_input
                if _max_login_advanced_after_code(page, current_input):
                    return True
                try:
                    current_value = re.sub(r"\D", "", _read_auth_input_text(current_input))
                except Exception:
                    current_value = ""
                expected_prefix = digits[:index]
                if current_value == expected_prefix:
                    continue
                try:
                    focused = current_input.evaluate("""el => {
                        el.focus({preventScroll: true});
                        if (typeof el.setSelectionRange === 'function') {
                            const end = el.value.length;
                            el.setSelectionRange(end, end);
                        }
                        const root = el.getRootNode();
                        return el.matches(':focus') || document.activeElement === el ||
                            (root && root.activeElement === el);
                    }""", timeout=500)
                except Exception:
                    focused = False
                if not focused:
                    try:
                        current_input.click(timeout=1000, force=True)
                        current_input.evaluate("el => el.focus({preventScroll: true})", timeout=300)
                    except Exception:
                        pass
                # Use the page keyboard after explicit focus. Locator.press()
                # can refocus by clicking; MAX's code widget may clear its
                # one-time-code state in response to an extra click.
                page.keyboard.press(digit)
                page.wait_for_timeout(80)
                record_attempt(f"refocus-{index}")
            page.wait_for_timeout(120)
            if _login_code_value_accepted(page, _get_login_code_input(page) or code_input, digits):
                return True
            if _max_login_advanced_after_code(page, _get_login_code_input(page) or code_input):
                return True

        # Prefer a real, ordered keystroke sequence for MAX's native
        # one-time-code input. Several MAX builds advertise
        # autocomplete=one-time-code but silently clear values set through
        # fill()/paste; key events are handled by the login widget itself.
        if max_length != "1":
            _clear_otp_fields(page, code_input)
            try:
                code_input.click(timeout=1200, force=True)
            except Exception:
                try:
                    code_input.focus(timeout=1000)
                except Exception:
                    pass
            try:
                code_input.press_sequentially(digits, delay=85, timeout=4000)
            except Exception:
                # Older Playwright versions may not provide
                # press_sequentially; type one trusted key at a time.
                _clear_otp_fields(page, code_input)
                try:
                    code_input.click(timeout=1000, force=True)
                except Exception:
                    try:
                        code_input.focus(timeout=700)
                    except Exception:
                        pass
                for digit in digits:
                    page.keyboard.press(digit)
                    page.wait_for_timeout(75)
            page.wait_for_timeout(150)
            record_attempt("keyboard-first")
            if _login_code_value_accepted(page, code_input, digits):
                return True
            if _max_login_advanced_after_code(page, code_input):
                return True
            # MAX may validate immediately and rerender the same challenge.
            # Give the transition a short window before trying a different
            # input mechanism, to avoid typing into a stale locator.
            transition_deadline = time.monotonic() + 1.0
            while time.monotonic() < transition_deadline:
                if _max_login_advanced_after_code(page, code_input):
                    return True
                page.wait_for_timeout(100)

        # A regular input or contenteditable should accept the complete value
        # directly. This is the primary path when there are no separate cells.
        if max_length != "1":
            _clear_otp_fields(page, code_input)
            try:
                code_input.click(timeout=1000)
            except Exception:
                try:
                    code_input.focus(timeout=700)
                except Exception:
                    pass
            try:
                code_input.fill(digits, timeout=1500)
                page.wait_for_timeout(100)
                record_attempt("fill")
                if _login_code_value_accepted(page, code_input, digits):
                    return True
                if _max_login_advanced_after_code(page, code_input):
                    return True
            except Exception:
                pass

        # A native paste is how MAX's one-control OTP widgets normally
        # distribute a full code across their visual cells.
        _clear_otp_fields(page, code_input)
        if _paste_full_otp_code(page, code_input, digits):
            page.wait_for_timeout(120)
            record_attempt("paste")
            if _login_code_value_accepted(page, code_input, digits):
                return True
            if _max_login_advanced_after_code(page, code_input):
                return True

        # Some MAX builds consume the paste event in their own handler but do
        # not expose clipboard access in the headless browser. Dispatch the
        # same bubbling event to the detected OTP control as a fallback.
        _clear_otp_fields(page, code_input)
        try:
            code_input.evaluate("""(el, code) => {
                el.focus({preventScroll: true});
                const data = new DataTransfer();
                data.setData('text/plain', code);
                data.setData('text', code);
                el.dispatchEvent(new ClipboardEvent('paste', {
                    bubbles: true, cancelable: true, clipboardData: data
                }));
            }""", digits, timeout=1200)
            page.wait_for_timeout(120)
            record_attempt("paste-event")
            if _login_code_value_accepted(page, code_input, digits):
                return True
            if _max_login_advanced_after_code(page, code_input):
                return True
        except Exception:
            pass

        # Insert the string as one ordered text-input event. This works with
        # controlled inputs and contenteditable controls when fill/paste is
        # intercepted by MAX's frontend.
        _clear_otp_fields(page, code_input)
        try:
            code_input.click(timeout=1000)
        except Exception:
            code_input.focus(timeout=1000)
        page.keyboard.insert_text(digits)
        page.wait_for_timeout(100)
        record_attempt("insert-text")
        if _login_code_value_accepted(page, code_input, digits):
            return True
        if _max_login_advanced_after_code(page, code_input):
            return True

        # Send actual, ordered keyboard events to MAX's one-time-code input.
        # Some builds ignore programmatic fill/paste but accept normal typing.
        _clear_otp_fields(page, code_input)
        try:
            code_input.click(timeout=1200, force=True)
        except Exception:
            try:
                code_input.focus(timeout=1000)
            except Exception:
                pass
        try:
            # Playwright's sequential locator typing sends keydown/keypress/
            # input per digit in order, unlike setting one bulk value.
            code_input.press_sequentially(digits, delay=65, timeout=3000)
        except Exception:
            # Keep a per-key fallback for older Playwright versions.
            for digit in digits:
                page.keyboard.press(digit)
                page.wait_for_timeout(55)
        page.wait_for_timeout(120)
        record_attempt("keyboard")
        if _login_code_value_accepted(page, code_input, digits):
            return True
        if _max_login_advanced_after_code(page, code_input):
            return True

        # A native setter plus bubbling input/change events is the final
        # fallback for React-style controlled inputs that reject Playwright's
        # fill implementation. Leave the resulting value visible if MAX still
        # rejects it so diagnostics and manual correction remain possible.
        _clear_otp_fields(page, code_input)
        try:
            code_input.evaluate("""(el, code) => {
                el.focus({preventScroll: true});
                const proto = el.tagName === 'TEXTAREA'
                    ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
                const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
                if (setter) setter.call(el, code); else el.value = code;
                el.dispatchEvent(new InputEvent('input', {
                    bubbles: true, inputType: 'insertText', data: code
                }));
                el.dispatchEvent(new Event('change', {bubbles: true}));
            }""", digits, timeout=1000)
            page.wait_for_timeout(120)
            record_attempt("native-input")
            if _login_code_value_accepted(page, code_input, digits):
                return True
            if _max_login_advanced_after_code(page, code_input):
                return True
        except Exception:
            pass
        return False
    except Exception:
        return False


def _clear_otp_fields(page, code_input) -> None:
    cells = _visible_otp_cells(page, code_input, deduplicate=False)
    if cells:
        for cell in cells:
            try:
                cell.fill("", timeout=500)
            except Exception:
                _clear_single_otp_control(page, cell, repeats=2)
        return
    _clear_single_otp_control(page, code_input)


def _paste_full_otp_code(page, code_input, digits: str) -> bool:
    """Paste the entire OTP as one trusted browser paste action."""
    origin = urlparse(page.url)
    permission_origin = f"{origin.scheme}://{origin.netloc}" if origin.scheme and origin.netloc else None
    try:
        permissions = ["clipboard-write"]
        if permission_origin:
            page.context.grant_permissions(permissions, origin=permission_origin)
        else:
            page.context.grant_permissions(permissions)
        page.evaluate("text => navigator.clipboard.writeText(text)", digits)
        code_input.fill("", timeout=700)
        code_input.focus(timeout=700)
        page.keyboard.press("Meta+V" if sys.platform == "darwin" else "Control+V")
        page.wait_for_timeout(80)
        return True
    except Exception:
        return False
    finally:
        try:
            page.evaluate("navigator.clipboard.writeText('')")
        except Exception:
            pass


def _login_code_value_accepted(page, code_input, digits: str) -> bool:
    """Confirm all code digits reached the input, or MAX advanced from it."""
    try:
        cells = _visible_otp_cells(page, code_input, deduplicate=False)
        values = [re.sub(r"\D", "", cell.input_value(timeout=200)) for cell in cells]
        if len(values) >= len(digits) and "".join(values[:len(digits)]) == digits:
            return True
    except Exception:
        pass
    value = _read_auth_input_text(code_input)
    if re.sub(r"\D", "", value) == digits:
        return True
    return _max_login_advanced_after_code(page, code_input)


def _read_auth_input_text(control) -> str:
    """Read OTP value from input, textarea, or MAX's contenteditable textbox."""
    try:
        return str(control.input_value(timeout=300) or "")
    except Exception:
        pass
    try:
        return str(control.evaluate("""el => {
            if ('value' in el && typeof el.value === 'string') return el.value;
            return el.innerText || el.textContent || '';
        }""", timeout=300) or "")
    except Exception:
        return ""


def _login_code_control_summary(page, control) -> str:
    """Return structural diagnostics without exposing any code characters."""
    try:
        details = control.evaluate("""el => ({
            tag: el.tagName,
            type: el.getAttribute('type') || '',
            role: el.getAttribute('role') || '',
            name: el.getAttribute('name') || '',
            placeholder: el.getAttribute('placeholder') || '',
            autocomplete: el.getAttribute('autocomplete') || '',
            inputmode: el.getAttribute('inputmode') || '',
            maxLength: el.getAttribute('maxlength') || '',
            maxLengthProperty: typeof el.maxLength === 'number' ? el.maxLength : null,
            disabled: !!el.disabled,
            readOnly: !!el.readOnly,
            focused: el.matches(':focus') || document.activeElement === el ||
                (el.getRootNode() && el.getRootNode().activeElement === el),
            rootType: el.getRootNode()?.constructor?.name || '',
            selectionStart: typeof el.selectionStart === 'number' ? el.selectionStart : null,
            selectionEnd: typeof el.selectionEnd === 'number' ? el.selectionEnd : null,
            editable: !!el.isContentEditable,
            textLength: (('value' in el && typeof el.value === 'string') ? el.value : (el.innerText || el.textContent || '')).length,
            peers: (() => {
                const collect = root => {
                    const found = [...root.querySelectorAll('input, textarea, [role="textbox"], [contenteditable="true"]')];
                    for (const host of root.querySelectorAll('*')) if (host.shadowRoot) found.push(...collect(host.shadowRoot));
                    return found;
                };
                const visible = collect(document).filter(field => {
                    const rect = field.getBoundingClientRect(), style = getComputedStyle(field);
                    return rect.width > 0 && rect.height > 0 && style.display !== 'none' && style.visibility !== 'hidden';
                });
                return visible.slice(0, 8).map(field => {
                    const rect = field.getBoundingClientRect();
                    const value = ('value' in field && typeof field.value === 'string') ? field.value : (field.innerText || field.textContent || '');
                    return [field.tagName.toLowerCase(), field.getAttribute('type') || field.getAttribute('role') || '',
                        field.getAttribute('autocomplete') || '', field.getAttribute('inputmode') || '',
                        `len:${value.length}`, `max:${field.maxLength ?? ''}`, `box:${Math.round(rect.width)}x${Math.round(rect.height)}`,
                        field.className?.baseVal || field.className || ''].join('/').slice(0, 100);
                });
            })(),
            containers: (() => {
                const chain = [];
                let node = el;
                for (let depth = 0; node && depth < 6; depth++) {
                    const rect = node.getBoundingClientRect();
                    const text = node.innerText || node.textContent || '';
                    chain.push([node.tagName?.toLowerCase() || node.constructor?.name || '',
                        node.className?.baseVal || node.className || '',
                        `children:${node.childElementCount || 0}`, `textlen:${text.length}`,
                        `digits:${(text.match(/\\d/g) || []).length}`,
                        `box:${Math.round(rect.width)}x${Math.round(rect.height)}`].join('/').slice(0, 90));
                    if (node.parentElement) node = node.parentElement;
                    else node = node.getRootNode()?.host || null;
                }
                return chain;
            })()
        })""", timeout=300)
    except Exception:
        details = {"tag": "unknown", "type": "", "role": "", "name": "", "placeholder": "", "autocomplete": "", "inputmode": "", "maxLength": "", "maxLengthProperty": None, "disabled": False, "readOnly": False, "focused": False, "rootType": "", "selectionStart": None, "selectionEnd": None, "editable": False, "textLength": 0, "peers": [], "containers": []}
    cell_count = len(_visible_otp_cells(page, control, deduplicate=False))
    hints = ", ".join(
        f"{key}={str(details[key])[:40]}" for key in ("autocomplete", "inputmode", "placeholder") if details[key]
    ) or "без подсказок"
    return (
        f"поле={details['tag']}/{details['type'] or details['role'] or 'без типа'}, "
        f"maxlength={details['maxLength'] or 'не задан'}, "
        f"maxLength.prop={details['maxLengthProperty']}, root={details['rootType']}, "
        f"disabled={details['disabled']}, readonly={details['readOnly']}, "
        f"focus={details['focused']}, {hints}, "
        f"символов в поле={details['textLength']}, ячеек={cell_count}, "
        f"selection={details['selectionStart']}:{details['selectionEnd']}, "
        f"видимые поля={';'.join(details.get('peers', []))[:400]}, "
        f"контейнеры={';'.join(details.get('containers', []))[:450]}"
    )


def _max_login_advanced_after_code(page, code_input) -> bool:
    """Accept a detached code input only after MAX actually moved to the next step."""
    try:
        if code_input.is_visible(timeout=100):
            return False
    except Exception:
        pass
    if _get_login_code_input(page):
        return False
    if _get_password_input(page) or _needs_device_password_setup(page) or _has_auth_captcha(page):
        return True
    return _is_logged_in(page)


def _click_phone_login_option(page):
    selectors = [
        "button:has-text('Войти по номеру телефона')",
        "button:has-text('Войти по телефону')",
        "button:has-text('Вход по номеру телефона')",
        "button:has-text('Вход по телефону')",
        "text=Войти по номеру телефона",
        "text=Вход по номеру телефона",
        "text=Sign in with phone number",
        "text=Log in with phone number",
        "[aria-label*='phone number' i]",
        "[aria-label*='номер телефона' i]",
    ]
    for selector in selectors:
        try:
            element = page.locator(selector).first
            if element.is_visible(timeout=250) and element.is_enabled(timeout=250):
                try:
                    element.click(timeout=1500)
                except Exception:
                    # The click may already have been dispatched before a slow transition.
                    return True
                return True
        except Exception:
            continue
    return False


def _click_submit_button(page):
    submit_selectors = [
        "button[type='submit']",
        "button:has-text('Войти')",
        "button:has-text('Подтвердить')",
        "button:has-text('Продолжить')",
        "button:has-text('Sign in')",
        "button:has-text('Submit')",
        "button:has-text('Continue')",
        "button:has-text('Login')",
        "[data-testid='submit-button']",
        "input[type='submit']"
    ]
    for sel in submit_selectors:
        try:
            el = page.locator(sel).first
            if el.is_visible(timeout=250) and el.is_enabled(timeout=250):
                try:
                    el.click(timeout=1500)
                except Exception:
                    # The click may have been dispatched before navigation or
                    # a re-render timed out; do not submit the same form twice.
                    return True
                return True
        except:
            continue
    try:
        page.keyboard.press("Enter")
        return True
    except:
        return False


def _submit_phone_number(phone_input) -> bool:
    """Submit the phone field using its own form, never a page-wide button."""
    try:
        form = phone_input.locator("xpath=ancestor::form[1]")
        if form.count():
            for selector in (
                "button[type='submit']",
                "input[type='submit']",
                "[data-testid='submit-button']",
                "button:has-text('Continue')",
                "button:has-text('Next')",
                "button:has-text('Send code')",
                "button:has-text('Sign in')",
                "button:has-text('Продолжить')",
                "button:has-text('Далее')",
                "button:has-text('Отправить код')",
                "button:has-text('Войти')",
            ):
                try:
                    button = form.locator(selector).first
                    if not button.is_visible(timeout=200) or not button.is_enabled(timeout=200):
                        continue
                    try:
                        button.click(timeout=3000)
                    except Exception:
                        # A slow page transition can time out after the click
                        # has already reached MAX. Do not submit a second time.
                        return True
                    return True
                except Exception:
                    continue
            # Some MAX builds use a custom div[role=button]. Click it only
            # when it is the sole visible enabled action in the phone form.
            try:
                role_buttons = form.locator("[role='button']")
                visible_buttons = []
                for index in range(role_buttons.count()):
                    button = role_buttons.nth(index)
                    if button.is_visible(timeout=200) and button.is_enabled(timeout=200):
                        visible_buttons.append(button)
                if len(visible_buttons) == 1:
                    try:
                        visible_buttons[0].click(timeout=3000)
                    except Exception:
                        return True
                    return True
            except Exception:
                pass
    except Exception:
        pass

    # If the form uses a custom submit control, submit from the focused phone
    # field. This avoids accidentally clicking another visible page button.
    try:
        phone_input.press("Enter", timeout=3000)
        return True
    except Exception:
        return False

class QRLoginSession:
    def __init__(self, chat_id):
        self.chat_id = chat_id
        session_key = str(chat_id)
        if not re.fullmatch(r"-?\d+|project_account", session_key):
            raise ValueError("Некорректный идентификатор сессии MAX")
        self.session_file = os.path.join(SESSIONS_DIR, f"{session_key}.json")
        self.command_queue = queue.Queue()
        self.remote_command_queue = queue.Queue()
        self.result_queue = queue.Queue()
        self.thread = None
        self.browser = None
        self.context = None
        self.page = None
        self.pw = None
        self.screenshot_bytes = None
        self.status = "init"
        self._logged_in_confirmation_count = 0

    def start(self):
        self.thread = threading.Thread(target=self._worker, daemon=True)
        self.thread.start()
        self.command_queue.put(("init", None))
        try:
            result = self.result_queue.get(timeout=30)
            return result
        except queue.Empty:
            return ("error", "Таймаут инициализации браузера")

    def _worker(self):
        try:
            while True:
                try:
                    remote_action, remote_args, response_queue = self.remote_command_queue.get_nowait()
                except queue.Empty:
                    remote_action = None
                if remote_action is not None:
                    try:
                        response_queue.put(self._do_remote_action(remote_action, remote_args))
                    except Exception as error:
                        response_queue.put(error)
                    continue
                try:
                    cmd, args = self.command_queue.get(timeout=0.1)
                except queue.Empty:
                    continue
                if cmd == "init":
                    self._do_init()
                elif cmd == "refresh":
                    self._do_refresh()
                elif cmd == "check":
                    self._do_check()
                elif cmd == "password":
                    self._do_enter_password(args)
                elif cmd == "phone_login":
                    self._do_start_phone_login()
                elif cmd == "phone":
                    self._do_enter_phone(args)
                elif cmd == "code":
                    self._do_enter_code(args)
                elif cmd == "close":
                    self._do_close()
                    break
        except Exception as e:
            print(f" Ошибка в рабочем потоке QR: {e}")
            try:
                self.result_queue.put(("error", str(e)))
            except:
                pass

    def _do_remote_action(self, action, args):
        if not self.page or self.status == "closed":
            raise RuntimeError("Браузер авторизации уже закрыт")
        args = args if isinstance(args, dict) else {}
        if action == "screenshot":
            return self.page.screenshot(
                full_page=False, type="jpeg", quality=55, animations="disabled"
            )
        if action == "click":
            x, y = int(args.get("x", -1)), int(args.get("y", -1))
            if not (0 <= x < 1280 and 0 <= y < 800):
                raise ValueError("Координаты клика вне окна")
            # Playwright Mouse.click does not accept a timeout keyword.
            # Passing one raises TypeError, which made every remote click fail.
            self.page.mouse.click(x, y)
            # MAX often renders the phone/code input just after the user
            # presses its button. Focus it immediately so no extra tap is needed.
            for _ in range(2):
                if _focus_max_auth_input(self.page):
                    break
                self.page.wait_for_timeout(60)
            return True
        if action == "key":
            key = str(args.get("key", ""))
            allowed = {
                "Enter", "Tab", "Backspace", "Delete", "Escape", "ArrowUp",
                "ArrowDown", "ArrowLeft", "ArrowRight", "Home", "End",
                "PageUp", "PageDown", "Space",
            }
            if key not in allowed:
                raise ValueError("Клавиша не разрешена")
            self.page.keyboard.press(key)
            return True
        if action == "backspace":
            if not _backspace_max_auth_input(self.page):
                raise ValueError("Поле телефона, кода или пароля MAX не найдено")
            return True
        if action == "clear":
            if not _clear_max_auth_input(self.page):
                raise ValueError("Активное поле телефона, кода или пароля MAX не найдено")
            return True
        if action == "text":
            value = args.get("text")
            if not isinstance(value, str) or not value or len(value) > 256 or "\x00" in value:
                raise ValueError("Недопустимый текст ввода")
            # OTP codes have their own verified entry path below; phone numbers
            # and passwords continue to use their regular controls.
            code_input = _get_login_code_input(self.page)
            if not code_input:
                code_input = _get_unlabeled_otp_input(self.page, value)
            if code_input:
                digits = re.sub(r"\D", "", value)
                if re.fullmatch(r"\d{4,8}", digits or ""):
                    if not _fill_login_code(self.page, code_input, digits):
                        state = _login_code_control_summary(self.page, code_input)
                        attempts = " → ".join(getattr(self.page, "_max_login_code_attempts", []))
                        attempt_state = f"; способы ввода: {attempts}" if attempts else ""
                        raise ValueError(f"MAX не подтвердил полный код ({state}{attempt_state})")
                else:
                    code_input.fill(value, timeout=1500)
                _focus_max_auth_input(self.page)
                return True
            password_input = _get_password_input(self.page)
            if password_input:
                password_input.fill(value, timeout=1500)
                _focus_max_auth_input(self.page)
                return True
            if re.fullmatch(r"\d{4,8}", value):
                raise ValueError(
                    "Не нашёл поле для полного кода MAX и не стал вводить только первую цифру. "
                    "Убедитесь, что на экране MAX открыта форма кода, затем попробуйте ещё раз."
                )
            phone_input = _get_phone_input(self.page)
            if phone_input:
                digits = re.sub(r"\D", "", value)
                if len(digits) == 11 and digits[0] in {"7", "8"}:
                    value = digits[1:]
                elif len(digits) == 10 and digits[0] == "9":
                    value = digits
                phone_input.fill(value, timeout=1500)
                _focus_max_auth_input(self.page)
                return True
            focused = self.page.evaluate("""() => {
                const isVisible = el => {
                    const rect = el.getBoundingClientRect();
                    const style = getComputedStyle(el);
                    return rect.width > 0 && rect.height > 0 &&
                        style.display !== 'none' &&
                        style.visibility !== 'hidden' &&
                        style.visibility !== 'collapse';
                };
                const isEditable = el => {
                    if (!(el instanceof HTMLElement) || !isVisible(el)) return false;
                    if (el.tagName === 'INPUT') {
                        return !el.disabled && !el.readOnly &&
                            !['hidden', 'button', 'submit', 'reset', 'checkbox', 'radio', 'file', 'image', 'search'].includes(el.type);
                    }
                    return el.tagName === 'TEXTAREA'
                        ? !el.disabled && !el.readOnly
                        : el.isContentEditable || el.getAttribute('role') === 'textbox';
                };
                const score = el => {
                    if (!isEditable(el)) return -1000;
                    const details = [el.type, el.name, el.id, el.placeholder,
                        el.getAttribute('aria-label'), el.getAttribute('autocomplete'),
                        el.getAttribute('inputmode'), el.getAttribute('data-testid')].join(' ').toLowerCase();
                    if (/search|поиск/.test(details) && !/code|otp|код|phone|телефон|номер/.test(details)) return -1000;
                    let value = el.tagName === 'INPUT' ? 10 : 0;
                    if (/one-time-code|otp|verification|verify|sms|код|подтверж/.test(details)) value += 100;
                    if (/phone|телефон|номер/.test(details)) value += 80;
                    if (el.type === 'tel') value += 35;
                    if (/numeric|decimal|tel/.test(el.getAttribute('inputmode') || '')) value += 30;
                    if (el.type === 'password') value += 25;
                    if (el.type === 'text') value += 10;
                    return value;
                };
                const candidates = [...document.querySelectorAll('input, textarea, [contenteditable="true"], [role="textbox"]')];
                if (!candidates.length) return false;
                const active = document.activeElement;
                const activeScore = candidates.includes(active) ? score(active) : -1000;
                let best = null, bestScore = -1000;
                for (const candidate of candidates) {
                    const candidateScore = score(candidate);
                    if (candidateScore > bestScore) {
                        best = candidate;
                        bestScore = candidateScore;
                    }
                }
                if (activeScore >= bestScore && activeScore >= 0) return true;
                if (!best || bestScore < 0) return false;
                best.focus({preventScroll: true});
                return document.activeElement === best;
            }""")
            if not focused:
                raise ValueError("Поле ввода MAX не найдено; откройте форму телефона или кода")
            # Fallback for an auth field whose selector changed in MAX Web.
            self.page.keyboard.insert_text(value)
            return True
        if action == "scroll":
            delta_y = int(args.get("deltaY", 0))
            if not -900 <= delta_y <= 900:
                raise ValueError("Недопустимое значение прокрутки")
            self.page.mouse.wheel(0, delta_y)
            return True
        if action == "refresh":
            self.page.reload(wait_until="domcontentloaded", timeout=12000)
            self.page.wait_for_timeout(1500)
            _focus_max_auth_input(self.page)
            return True
        raise ValueError("Неизвестное действие")

    def remote_action(self, action, args=None, timeout=8):
        response_queue = queue.Queue(maxsize=1)
        self.remote_command_queue.put((action, args or {}, response_queue))
        try:
            result = response_queue.get(timeout=timeout)
        except queue.Empty as error:
            raise TimeoutError("Таймаут управления удалённым браузером") from error
        if isinstance(result, Exception):
            raise result
        return result

    def _do_init(self):
        print(f"🔐 [Поток {self.chat_id}] Инициализация браузера...")
        self.pw = sync_playwright().start()
        self.auth_browser_headless = True
        print(f"🔐 [Поток {self.chat_id}] Браузер авторизации: headless")
        self.browser = self.pw.chromium.launch(
            headless=self.auth_browser_headless,
            args=['--no-sandbox', '--disable-blink-features=AutomationControlled']
        )
        self.context = self.browser.new_context(
            viewport={'width': 1280, 'height': 800},
            timezone_id=MAX_TIMEZONE_ID,
            locale="ru-RU",
            extra_http_headers={
                "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7"
            },
        )
        self.page = self.context.new_page()
        self.page.goto("https://web.max.ru", timeout=30000)
        self.page.wait_for_timeout(5000)
        if not _has_auth_captcha(self.page) and _is_logged_in(self.page):
            self.context.storage_state(path=self.session_file)
            self._do_close()
            self.result_queue.put(("already_logged_in", self.session_file))
            return
        self.screenshot_bytes = self.page.screenshot(full_page=True)
        self.status = "waiting"
        self.result_queue.put(("waiting", self.screenshot_bytes))

    def _do_start_phone_login(self):
        if self.status not in ("waiting", "awaiting_phone"):
            self.result_queue.put(("error", "Сессия входа не активна"))
            return
        if _wait_for_phone_input(self.page, timeout_seconds=1.0):
            self.status = "awaiting_phone"
            self.result_queue.put(("awaiting_phone", None))
            return
        if not _click_phone_login_option(self.page):
            self.result_queue.put(("error", "Кнопка входа по номеру телефона не найдена"))
            return
        if not _wait_for_phone_input(self.page):
            self.result_queue.put(("error", "MAX не показал поле номера телефона"))
            return
        self.status = "awaiting_phone"
        self.result_queue.put(("awaiting_phone", None))

    def _do_enter_phone(self, phone: str):
        if self.status not in ("waiting", "awaiting_phone"):
            self.result_queue.put(("error", "Сейчас номер телефона не запрашивается"))
            return
        try:
            if not _has_auth_captcha(self.page) and _is_logged_in(self.page):
                self.context.storage_state(path=self.session_file)
                self._do_close()
                self.result_queue.put(("success", self.session_file))
                return
            digits = re.sub(r"\D", "", str(phone or ""))
            if not 7 <= len(digits) <= 15:
                self.result_queue.put(("error", "Проверьте формат номера телефона"))
                return
            phone_input = _get_phone_input(self.page)
            if not phone_input:
                # MAX can finish rendering the phone form after the bot has
                # already prompted the user. Re-open it before reporting failure.
                _click_phone_login_option(self.page)
                phone_input = _wait_for_phone_input(self.page, timeout_seconds=12.0)
            if not phone_input:
                self.result_queue.put(("error", "Поле номера телефона не найдено"))
                return
            phone_input.fill("+" + digits, timeout=5000)
            if not _submit_phone_number(phone_input):
                self.result_queue.put(("error", "Не удалось отправить номер в форме MAX"))
                return
            deadline = time.monotonic() + 25
            while True:
                if _has_auth_captcha(self.page):
                    self.status = "awaiting_human"
                    self.result_queue.put(("awaiting_human", "captcha"))
                    return
                if _needs_device_password_setup(self.page):
                    self.status = "awaiting_human"
                    self.result_queue.put(("awaiting_human", "device_password_setup"))
                    return
                if _get_password_input(self.page):
                    self.status = "awaiting_password"
                    self.result_queue.put(("awaiting_password", None))
                    return
                if _get_login_code_input(self.page):
                    self.status = "awaiting_code"
                    self.result_queue.put(("awaiting_code", None))
                    return
                if _get_phone_input(self.page):
                    self.status = "awaiting_phone"
                    self.result_queue.put(("awaiting_phone", None))
                    return
                if _is_logged_in(self.page):
                    self.context.storage_state(path=self.session_file)
                    self._do_close()
                    self.result_queue.put(("success", self.session_file))
                    return
                if time.monotonic() >= deadline:
                    break
                self.page.wait_for_timeout(500)
            # Do not loop the user back to re-enter the number. A challenge,
            # rate limit, or changed MAX screen needs inspection first.
            self.status = "awaiting_human"
            self.result_queue.put(("awaiting_human", "transition_timeout"))
        except Exception as e:
            self.result_queue.put(("error", f"Не удалось отправить номер в MAX: {str(e)[:200]}"))

    def _do_enter_code(self, code: str):
        if self.status != "awaiting_code":
            self.result_queue.put(("error", "Сейчас код подтверждения не запрашивается"))
            return
        try:
            digits = re.sub(r"\D", "", str(code or ""))
            if not 4 <= len(digits) <= 8:
                self.result_queue.put(("error", "Код должен содержать от 4 до 8 цифр"))
                return
            code_input = _get_login_code_input(self.page)
            if not code_input:
                deadline = time.monotonic() + 10
                while not code_input and time.monotonic() < deadline:
                    self.page.wait_for_timeout(300)
                    code_input = _get_login_code_input(self.page)
                if not code_input:
                    self.result_queue.put(("error", "Поле кода подтверждения не найдено"))
                    return
            if not _fill_login_code(self.page, code_input, digits):
                state = _login_code_control_summary(self.page, code_input)
                attempts = " → ".join(getattr(self.page, "_max_login_code_attempts", []))
                attempt_state = f"; способы ввода: {attempts}" if attempts else ""
                self.result_queue.put(("error", f"MAX не подтвердил полный код ({state}{attempt_state})"))
                return
            if not _click_submit_button(self.page):
                self.page.keyboard.press("Enter")
            deadline = time.monotonic() + 20
            while True:
                if _has_auth_captcha(self.page):
                    self.status = "awaiting_human"
                    self.result_queue.put(("awaiting_human", "captcha"))
                    return
                if _needs_device_password_setup(self.page):
                    self.status = "awaiting_human"
                    self.result_queue.put(("awaiting_human", "device_password_setup"))
                    return
                if _get_password_input(self.page):
                    self.status = "awaiting_password"
                    self.screenshot_bytes = self.page.screenshot(full_page=True)
                    self.result_queue.put(("awaiting_password", self.screenshot_bytes))
                    return
                if not _get_login_code_input(self.page) and not _get_phone_input(self.page) and _is_logged_in(self.page):
                    self.context.storage_state(path=self.session_file)
                    self._do_close()
                    self.result_queue.put(("success", self.session_file))
                    return
                if time.monotonic() >= deadline:
                    break
                self.page.wait_for_timeout(500)
            if _get_login_code_input(self.page):
                self.status = "awaiting_code"
                self.screenshot_bytes = self.page.screenshot(full_page=True)
                self.result_queue.put(("wrong_code", self.screenshot_bytes))
                return
            if _get_phone_input(self.page):
                self.status = "awaiting_phone"
                self.result_queue.put(("awaiting_phone", None))
                return
            self.status = "waiting"
            self.screenshot_bytes = self.page.screenshot(full_page=True)
            self.result_queue.put(("waiting", self.screenshot_bytes))
        except Exception as e:
            self.result_queue.put(("error", f"Не удалось подтвердить код в MAX: {str(e)[:200]}"))

    def _do_refresh(self):
        if self.status not in ("waiting", "awaiting_password", "awaiting_phone", "awaiting_code", "awaiting_human"):
            self.result_queue.put(("error", "Сессия не активна"))
            return
        self.page.reload()
        self.page.wait_for_timeout(4000)
        if _needs_device_password_setup(self.page):
            self.status = "awaiting_human"
            self.screenshot_bytes = self.page.screenshot(full_page=True)
            self.result_queue.put(("awaiting_human", "device_password_setup"))
            return
        if not _has_auth_captcha(self.page) and _is_logged_in(self.page):
            self.context.storage_state(path=self.session_file)
            self._do_close()
            self.result_queue.put(("success", self.session_file))
            return
        self.screenshot_bytes = self.page.screenshot(full_page=True)
        self.status = "waiting"
        self.result_queue.put(("waiting", self.screenshot_bytes))

    def _do_check(self):
        if self.status not in ("waiting", "awaiting_password", "awaiting_phone", "awaiting_code", "awaiting_human"):
            self.result_queue.put(("error", "Сессия не активна"))
            return
        if _has_auth_captcha(self.page):
            self._logged_in_confirmation_count = 0
            self.status = "awaiting_human"
            self.result_queue.put(("awaiting_human", "captcha"))
            return
        if _needs_device_password_setup(self.page):
            self._logged_in_confirmation_count = 0
            self.status = "awaiting_human"
            self.screenshot_bytes = self.page.screenshot(full_page=True)
            self.result_queue.put(("awaiting_human", "device_password_setup"))
            return
        password_input = _get_password_input(self.page)
        if password_input:
            self._logged_in_confirmation_count = 0
            self.status = "awaiting_password"
            self.screenshot_bytes = self.page.screenshot(full_page=True)
            self.result_queue.put(("awaiting_password", self.screenshot_bytes))
            return
        if _get_login_code_input(self.page):
            self._logged_in_confirmation_count = 0
            self.status = "awaiting_code"
            self.screenshot_bytes = self.page.screenshot(full_page=True)
            self.result_queue.put(("awaiting_code", self.screenshot_bytes))
            return
        if _get_phone_input(self.page):
            self._logged_in_confirmation_count = 0
            self.status = "awaiting_phone"
            self.screenshot_bytes = self.page.screenshot(full_page=True)
            self.result_queue.put(("awaiting_phone", self.screenshot_bytes))
            return
        if _is_logged_in(self.page):
            self._logged_in_confirmation_count += 1
            if self._logged_in_confirmation_count >= 3:
                self.context.storage_state(path=self.session_file)
                self._do_close()
                self.result_queue.put(("success", self.session_file))
                return
            self.result_queue.put(("waiting", None))
            return
        self._logged_in_confirmation_count = 0
        if self.status == "awaiting_human":
            self.result_queue.put(("awaiting_human", "transition_timeout"))
        else:
            self.result_queue.put(("waiting", None))

    def _do_enter_password(self, password: str):
        """Вводит пароль в поле и нажимает кнопку подтверждения"""
        if self.status != "awaiting_password":
            self.result_queue.put(("error", "Сейчас не требуется ввод пароля"))
            return
        try:
            password_input = _get_password_input(self.page)
            if not password_input:
                self.result_queue.put(("error", "Поле для ввода пароля не найдено"))
                return
            password_input.click()
            password_input.fill(password)
            self.page.wait_for_timeout(300)
            submit_clicked = _click_submit_button(self.page)
            if not submit_clicked:
                self.page.keyboard.press("Enter")
            deadline = time.monotonic() + 20
            while True:
                if _has_auth_captcha(self.page):
                    self.status = "awaiting_human"
                    self.result_queue.put(("awaiting_human", "captcha"))
                    return
                if _needs_device_password_setup(self.page):
                    self.status = "awaiting_human"
                    self.result_queue.put(("awaiting_human", "device_password_setup"))
                    return
                if _get_login_code_input(self.page):
                    self.status = "awaiting_code"
                    self.result_queue.put(("awaiting_code", None))
                    return
                if not _get_password_input(self.page) and not _get_phone_input(self.page) and _is_logged_in(self.page):
                    self.context.storage_state(path=self.session_file)
                    self._do_close()
                    self.result_queue.put(("success", self.session_file))
                    return
                if time.monotonic() >= deadline:
                    break
                self.page.wait_for_timeout(500)
            if _get_password_input(self.page):
                self.screenshot_bytes = self.page.screenshot(full_page=True)
                self.status = "awaiting_password"
                self.result_queue.put(("wrong_password", self.screenshot_bytes))
                return
            if _get_phone_input(self.page):
                self.status = "awaiting_phone"
                self.result_queue.put(("awaiting_phone", None))
                return
            self.screenshot_bytes = self.page.screenshot(full_page=True)
            self.status = "waiting"
            self.result_queue.put(("waiting", self.screenshot_bytes))
        except Exception as e:
            print(f"❌ [Поток {self.chat_id}] Ошибка ввода пароля: {e}")
            self.result_queue.put(("error", str(e)))

    def _do_close(self):
        try:
            if self.browser:
                self.browser.close()
            if self.pw:
                self.pw.stop()
        except Exception as e:
            print(f"️ Ошибка при закрытии браузера: {e}")
        finally:
            self.browser = None
            self.context = None
            self.page = None
            self.pw = None
            self.screenshot_bytes = None
            self.status = "closed"

    def refresh(self):
        self.command_queue.put(("refresh", None))
        try:
            return self.result_queue.get(timeout=30)
        except queue.Empty:
            return ("error", "Таймаут обновления")

    def check(self):
        self.command_queue.put(("check", None))
        try:
            return self.result_queue.get(timeout=15)
        except queue.Empty:
            return ("error", "Таймаут проверки")

    def enter_password(self, password: str):
        self.command_queue.put(("password", password))
        try:
            return self.result_queue.get(timeout=20)
        except queue.Empty:
            return ("error", "Таймаут ввода пароля")

    def start_phone_login(self):
        self.command_queue.put(("phone_login", None))
        try:
            return self.result_queue.get(timeout=30)
        except queue.Empty:
            return ("error", "Таймаут переключения на вход по номеру")

    def enter_phone(self, phone: str):
        self.command_queue.put(("phone", phone))
        try:
            return self.result_queue.get(timeout=60)
        except queue.Empty:
            return ("error", "Таймаут ввода номера телефона")

    def enter_code(self, code: str):
        self.command_queue.put(("code", code))
        try:
            return self.result_queue.get(timeout=20)
        except queue.Empty:
            return ("error", "Таймаут подтверждения кода")

    def close(self):
        self.command_queue.put(("close", None))
        try:
            self.result_queue.get(timeout=5)
        except:
            pass

def cancel_qr_login(login_session):
    try:
        if hasattr(login_session, 'close'):
            login_session.close()
    except:
        pass

#! ==========================================
#! 2. КЭШИ СООБЩЕНИЙ И МЕДИА (по чатам)
#! ==========================================

def load_message_cache():
    global message_cache_by_chat, message_signatures_by_chat, message_baseline_by_chat
    global forced_reparse_message_ids_by_chat
    global ambiguous_forced_reparse_signatures_by_chat
    message_cache_by_chat.clear()
    message_signatures_by_chat.clear()
    message_baseline_by_chat.clear()
    outbound_posts_by_chat.clear()
    forced_reparse_message_ids_by_chat.clear()
    ambiguous_forced_reparse_signatures_by_chat.clear()
    if os.path.exists(SEEN_MESSAGES_FILE):
        try:
            with open(SEEN_MESSAGES_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                for chat_id_str, hashes in data.get('by_chat', {}).items():
                    message_cache_by_chat[int(chat_id_str)] = set(hashes)
                message_cache_by_chat[0] = set(data.get('message_hashes', []))
                for chat_id_str, signatures in data.get('signatures_by_chat', {}).items():
                    message_signatures_by_chat[int(chat_id_str)] = set(signatures)
                for chat_id_str, baseline in data.get('baseline_by_chat', {}).items():
                    if isinstance(baseline, dict) and baseline.get("initialized"):
                        message_baseline_by_chat[int(chat_id_str)] = baseline
                for chat_id_str, markers in data.get('outbound_posts_by_chat', {}).items():
                    if isinstance(markers, list):
                        outbound_posts_by_chat[int(chat_id_str)] = markers
                for chat_id_str, source_ids in data.get('forced_reparse_by_chat', {}).items():
                    forced_reparse_message_ids_by_chat[int(chat_id_str)] = {
                        str(source_id) for source_id in source_ids
                        if str(source_id).startswith("reparse-v1:")
                    }
        except Exception:
            message_cache_by_chat = {}
            message_baseline_by_chat = {}

def save_message_cache():
    temp_path = None
    try:
        with MESSAGE_CACHE_LOCK:
            payload = {
                'by_chat': {str(k): list(v) for k, v in message_cache_by_chat.items()},
                'signatures_by_chat': {str(k): list(v) for k, v in message_signatures_by_chat.items()},
                'baseline_by_chat': {str(k): v for k, v in message_baseline_by_chat.items()},
                'outbound_posts_by_chat': {str(k): v for k, v in outbound_posts_by_chat.items() if v},
                'forced_reparse_by_chat': {
                    str(k): sorted(v) for k, v in forced_reparse_message_ids_by_chat.items() if v
                },
            }
            cache_directory = os.path.dirname(os.path.abspath(SEEN_MESSAGES_FILE))
            descriptor, temp_path = tempfile.mkstemp(
                prefix=".seen_messages_", suffix=".tmp", dir=cache_directory
            )
            with os.fdopen(descriptor, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            os.replace(temp_path, SEEN_MESSAGES_FILE)
            temp_path = None
    except Exception as error:
        debug_logger.warning(
            "MESSAGE_CACHE_SAVE_FAILED error_type=%s",
            type(error).__name__,
        )
    finally:
        if temp_path:
            try:
                os.remove(temp_path)
            except OSError:
                pass

def load_photo_cache():
    with MESSAGE_CACHE_LOCK:
        photo_cache_by_chat.clear()
        if not os.path.exists(PHOTO_CACHE_FILE):
            return
        try:
            with open(PHOTO_CACHE_FILE, "r", encoding="utf-8") as source:
                data = json.load(source)
            for chat_id, hashes in data.get("by_chat", {}).items():
                photo_cache_by_chat[int(chat_id)] = set(hashes)
            if data.get("photo_hashes"):
                photo_cache_by_chat.setdefault(0, set()).update(data["photo_hashes"])
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            debug_logger.warning("PHOTO_CACHE_LOAD_FAILED error_type=%s", type(exc).__name__)


def save_photo_cache():
    temp_path = None
    try:
        with MESSAGE_CACHE_LOCK:
            payload = {"by_chat": {str(k): sorted(v) for k, v in photo_cache_by_chat.items()}}
            directory = os.path.dirname(os.path.abspath(PHOTO_CACHE_FILE))
            fd, temp_path = tempfile.mkstemp(prefix=".seen_images_", suffix=".tmp", dir=directory)
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                json.dump(payload, output)
            os.replace(temp_path, PHOTO_CACHE_FILE)
            temp_path = None
    except (OSError, TypeError, ValueError) as exc:
        debug_logger.warning("PHOTO_CACHE_SAVE_FAILED error_type=%s", type(exc).__name__)
    finally:
        if temp_path:
            try:
                os.remove(temp_path)
            except OSError:
                pass

def normalize_for_hash(text: str) -> str:
    if not text:
        return ""
    text = text.replace("👤", "").strip()
    return " ".join(text.split())

def _get_post_text_signature(post: dict) -> str:
    """Signature for message identity that stays stable when MAX loads its media later."""
    name = normalize_for_hash(post.get("name", ""))
    text = normalize_for_hash(post.get("text", ""))
    msg_time = normalize_for_hash(post.get("time", ""))
    special = dict(post.get("special")) if isinstance(post.get("special"), dict) else {}
    for key in ("location", "poll", "contact"):
        if key not in special and post.get(key):
            special[key] = post.get(key)
    try:
        special_key = json.dumps(special, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except Exception:
        special_key = str(special)
    return "|".join([
        name, text, msg_time, normalize_for_hash(post.get("date", "")),
        normalize_for_hash(special_key),
    ])


def _has_media_independent_content(post: dict) -> bool:
    if normalize_for_hash(post.get("text", "")):
        return True
    special = post.get("special") if isinstance(post.get("special"), dict) else {}
    return any(post.get(key) or special.get(key) for key in ("location", "poll", "contact"))


def _get_post_content_signature(post: dict) -> str:
    """Signature that also records media, retained for compatibility with existing caches."""
    media_keys = sorted(
        str(item.get("dedupe_hash") or item.get("hash") or item.get("content_hash") or item.get("url") or "")
        for item in (post.get("media_files") or [])
        if isinstance(item, dict) and (item.get("dedupe_hash") or item.get("hash") or item.get("content_hash") or item.get("url"))
    )
    return _get_post_text_signature(post) + "|" + "|".join(media_keys)


def _get_authorless_post_signature(post: dict) -> str:
    """Content identity used when MAX intermittently omits a message author."""
    anonymous_post = dict(post or {})
    anonymous_post["name"] = ""
    return "authorless:" + _get_post_content_signature(anonymous_post)


def _get_authorless_text_signature(post: dict) -> str:
    anonymous_post = dict(post or {})
    anonymous_post["name"] = ""
    return "authorless-text:" + _get_post_text_signature(anonymous_post)


def _delivery_row_metadata(post: dict) -> str:
    """Normalize the parts of a MAX row that survive DOM reindexing."""
    date = str(post.get("date") or "").strip()
    time_text = str(post.get("time") or "").strip().upper().replace(".", "")
    for fmt in ("%I:%M %p", "%I:%M%p", "%H:%M"):
        try:
            time_text = datetime.strptime(time_text, fmt).strftime("%H:%M")
            break
        except ValueError:
            pass
    name = normalize_for_hash(post.get("name") or "").casefold()
    return "|".join((name, date, time_text))


def _cached_row_url_key(post: dict) -> str:
    """Use a media URL only together with the row's timestamp and content."""
    if not post.get("source_id_is_index") or not post.get("date") or not post.get("time") or post.get("poll"):
        return ""
    identity = str(post.get("row_identity") or "") or _message_baseline_identity(post)
    if not identity.startswith("row-media:"):
        return ""
    return "delivery-v2:" + identity


def _delivery_row_keys(post: dict) -> set[str]:
    """Content keys for rows whose MAX IDs are absent or recycled."""
    if not str(post.get("date") or "").strip() or not str(post.get("time") or "").strip():
        return set()
    metadata = _delivery_row_metadata(post)
    row_key = _cached_row_url_key(post)
    keys = {row_key} if row_key else set()
    text = normalize_for_hash(post.get("text") or "")
    # Poll results can change after delivery and have their own update logic.
    media_files = [item for item in (post.get("media_files") or []) if isinstance(item, dict)]
    if text and not media_files and not post.get("poll"):
        value = f"{metadata}|{unicodedata.normalize('NFKC', text)}"
        keys.add("delivery-v2:text:" + hashlib.sha256(value.encode()).hexdigest())
    media_keys = []
    visual_keys = []
    color_keys = []
    for media in media_files:
        visual = media.get("visual_hash")
        if not visual:
            data = media.get("bytes")
            if isinstance(data, (bytes, bytearray)) and media.get("type") == "image":
                value = _image_visual_hash(bytes(data))
                visual = _visual_cache_key(value) if value else ""
        parsed_visual = _parse_visual_cache_key(visual)
        if parsed_visual:
            visual_keys.append(parsed_visual)
            color = str(media.get("visual_color") or "")
            if not color and isinstance(media.get("bytes"), (bytes, bytearray)):
                color = _image_color_key(bytes(media["bytes"]))
            color_keys.append(color)
        media_hash = str(media.get("dedupe_hash") or media.get("hash") or "").strip()
        if media_hash:
            media_keys.append(media_hash)
    # A multi-photo post must match as a whole. A shared attachment alone is
    # insufficient evidence that two different posts are duplicates.
    if media_files and len(media_keys) == len(media_files):
        value = f"{metadata}|{text}|" + "|".join(sorted(media_keys))
        keys.add("delivery-v2:media:" + hashlib.sha256(value.encode()).hexdigest())
    if len(media_files) == 1 and len(visual_keys) == 1 and color_keys and color_keys[0]:
        meta_hash = hashlib.sha256(f"{metadata}|{text}".encode()).hexdigest()[:24]
        aspect, bits = visual_keys[0]
        keys.add(f"delivery-v3:visual:{meta_hash}:{aspect:.4f}:{bits:016x}:{color_keys[0]}")
    return keys


def _matches_delivery_row(post: dict, known: set) -> bool:
    keys = _delivery_row_keys(post)
    if keys.intersection(known):
        return True
    for key in keys:
        if not key.startswith("delivery-v3:visual:"):
            continue
        try:
            _, _, metadata, aspect, bits, color = key.split(":")
            current = (float(aspect), int(bits, 16))
        except (ValueError, TypeError):
            continue
        prefix = f"delivery-v3:visual:{metadata}:"
        for old in known:
            if not isinstance(old, str) or not old.startswith(prefix):
                continue
            try:
                old_aspect, old_bits, old_color = old[len(prefix):].split(":")
                if (_same_visual_image(current, (float(old_aspect), int(old_bits, 16)))
                        and _similar_image_colors(color, old_color)):
                    return True
            except (TypeError, ValueError):
                continue
    return False


def _outbound_text_key(text: str) -> str:
    normalized = " ".join(unicodedata.normalize("NFKC", str(text or "")).split()).casefold()
    return hashlib.sha256(normalized.encode()).hexdigest() if normalized else ""


def _stable_content_binding(post: dict) -> str:
    source_id = str(post.get("source_id") or "").strip()
    if not source_id or post.get("source_id_is_index") or post.get("poll"):
        return ""
    digest = hashlib.sha256(_get_post_text_signature(post).encode()).hexdigest()[:24]
    return f"delivery-v3:binding:{digest}:{source_id}"


def max_outbound_photo_fingerprints(media) -> list[str]:
    """Fingerprint uploaded photos so MAX's recompressed echo can be recognized."""
    items = media if isinstance(media, (list, tuple)) else [media]
    result = []
    for item in items:
        if not isinstance(item, dict) or item.get("kind") != "photo":
            continue
        data = item.get("bytes")
        if isinstance(data, (bytes, bytearray)):
            visual = _image_visual_hash(bytes(data))
            if visual:
                result.append(_visual_cache_key(visual))
    return result


def remember_max_outbound_post(chat_id: int, text: str, source_id=None, visuals=None) -> None:
    """Remember Telegram-to-MAX sends for button placement."""
    key = _outbound_text_key(text)
    source_id = str(source_id or "").strip()
    visuals = list(visuals or [])
    if not key and not source_id and not visuals:
        return
    now = time.time()
    with MESSAGE_CACHE_LOCK:
        entries = outbound_posts_by_chat.setdefault(int(chat_id), [])
        entries[:] = [entry for entry in entries if now - float(entry.get("at") or 0) < 172800]
        existing = next((entry for entry in reversed(entries)
                         if entry.get("text") == key and entry.get("id") == source_id
                         and entry.get("visuals", []) == visuals), None)
        if existing:
            existing["at"] = now
        else:
            entries.append({"text": key, "id": source_id, "visuals": visuals, "at": now})
        del entries[:-500]
    save_message_cache()


def is_max_outbound_post(post: dict, chat_id: int) -> bool:
    """Identify a sent echo without treating unrelated incoming messages as ours."""
    source_id = str(post.get("source_id") or "").strip()
    text = str(post.get("text") or "").strip()
    name = str(post.get("name") or "").strip()
    text_keys = {_outbound_text_key(text)}
    if name and text:
        text_keys.add(_outbound_text_key(f"{name} пишет:\n\n{text}"))
        text_keys.add(_outbound_text_key(f"{name}\n\n{text}"))
    text_keys.discard("")
    visuals = [
        _parse_visual_cache_key(item.get("visual_hash"))
        for item in post.get("media_files") or [] if isinstance(item, dict) and item.get("type") == "image"
    ]
    visuals.extend(_parse_visual_cache_key(value) for value in post.get("media_visual_hashes") or [])
    outgoing = bool(post.get("is_outgoing"))
    now = time.time()
    message_time = _message_datetime(post)
    try:
        message_timestamp = message_time.replace(tzinfo=ZoneInfo(MAX_TIMEZONE_ID)).timestamp() if message_time else None
    except (ValueError, OverflowError, OSError):
        message_timestamp = None
    with MESSAGE_CACHE_LOCK:
        entries = outbound_posts_by_chat.get(int(chat_id), [])
        for entry in entries:
            age = now - float(entry.get("at") or 0)
            if age < 0 or age >= 172800:
                continue
            same_id = bool(source_id and not post.get("source_id_is_index") and entry.get("id") == source_id)
            same_text = bool(entry.get("text") and entry.get("text") in text_keys)
            same_photo = bool(visuals and entry.get("visuals")) and any(
                _similar_visual_image(current, _parse_visual_cache_key(old))
                for current in visuals for old in entry.get("visuals") or []
            )
            # MAX may render the echo after a long queue. Match the timestamp
            # as well as the content when direction is unavailable.
            same_time = bool(message_timestamp and abs(message_timestamp - float(entry.get("at") or 0)) <= 180)
            if same_id or ((same_text or same_photo) and (outgoing or same_time or age < 120)):
                return True
    return False

def get_message_hash(post: dict) -> str:
    """Primary duplicate key: message content, never data-index/date-of-today."""
    name = normalize_for_hash(post.get("name", ""))
    text = normalize_for_hash(post.get("text", ""))
    msg_time = normalize_for_hash(post.get("time", ""))
    media = post.get("media_files", []) or []
    media_hashes = []
    for item in media:
        value = item.get("dedupe_hash") or item.get("hash") or item.get("content_hash") or item.get("url") or ""
        if value:
            media_hashes.append(str(value))
    content = "|".join([name, text, msg_time, normalize_for_hash(post.get("date", "")), "|".join(sorted(media_hashes))])
    if not any([name, text, msg_time, media_hashes]):
        source_id = str(post.get("source_id") or "").strip()
        content = f"max-empty:{source_id}"
    return hashlib.md5(content.encode("utf-8")).hexdigest()

def get_text_message_hash(post: dict) -> str:
    if not _has_media_independent_content(post):
        return ""
    signature = _get_post_text_signature(post)
    if not signature:
        return ""
    return hashlib.md5(f"max-text-message:{signature}".encode("utf-8")).hexdigest()

def get_legacy_message_hash(post: dict) -> str:
    source_id = str(post.get("source_id") or "").strip()
    # MAX data-index/fallback positions can be reused after loading older history.
    # They are not safe duplicate keys; content hashes above remain authoritative.
    if not source_id or post.get("source_id_is_index"):
        return ""
    return hashlib.md5(f"max-message:{source_id}".encode("utf-8")).hexdigest()


def _is_near_max_midnight(now=None) -> bool:
    """Use MAX's configured timezone when guarding against its relative-date rollover."""
    try:
        from zoneinfo import ZoneInfo
        max_timezone = ZoneInfo(MAX_TIMEZONE_ID)
        current = now or datetime.now(max_timezone)
        if current.tzinfo is None:
            current = current.replace(tzinfo=max_timezone)
        else:
            current = current.astimezone(max_timezone)
    except Exception:
        current = now or datetime.now()
    return (current.hour == 23 and current.minute >= 30) or (
        current.hour == 0 and current.minute < 30
    )


def _message_with_shifted_date(post: dict, days: int) -> dict | None:
    date_text = str((post or {}).get("date") or "").strip()
    for date_format in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            shifted_date = datetime.strptime(date_text, date_format) + timedelta(days=days)
            shifted_post = dict(post)
            shifted_post["date"] = shifted_date.strftime(date_format)
            return shifted_post
        except (TypeError, ValueError):
            continue
    return None


def _matches_cached_message_across_midnight(post: dict, cache: set, known_signatures: set) -> bool:
    """Match fallback-index messages when MAX changes only their date at midnight."""
    source_id = str(post.get("source_id") or "").strip()
    if not _is_near_max_midnight() or (source_id and not post.get("source_id_is_index")):
        return False
    has_text_content = _has_media_independent_content(post)
    media_keys = {
        str(item.get("hash") or item.get("content_hash") or item.get("url") or "").strip()
        for item in (post.get("media_files") or [])
        if isinstance(item, dict)
    }
    media_keys.discard("")
    if not has_text_content and not media_keys:
        return False

    for day_shift in (-1, 1):
        shifted_post = _message_with_shifted_date(post, day_shift)
        if not shifted_post:
            continue
        shifted_content_signature = _get_post_content_signature(shifted_post)
        if shifted_content_signature in known_signatures:
            return True
        if has_text_content:
            shifted_text_signature = _get_post_text_signature(shifted_post)
            if (
                shifted_text_signature in known_signatures
                or any(
                    isinstance(signature, str) and signature.startswith(shifted_text_signature + "|")
                    for signature in known_signatures
                )
            ):
                return True
        shifted_message_hash = get_message_hash(shifted_post)
        shifted_text_hash = get_text_message_hash(shifted_post) if has_text_content else ""
        if shifted_message_hash in cache or (shifted_text_hash and shifted_text_hash in cache):
            return True
    return False


def _message_cache_stub(msg: dict) -> dict:
    """Build the stable, attachment-free part of a MAX row for cache checks."""
    special = {
        key: msg.get(key)
        for key in ("location", "poll", "contact")
        if msg.get(key)
    }
    return {
        "source_id": msg.get("source_id", ""),
        "source_id_is_index": bool(msg.get("source_id_is_index")),
        "row_identity": msg.get("row_identity") or (
            _message_baseline_identity(msg) if msg.get("source_id_is_index") else ""
        ),
        "idx": msg.get("idx"),
        "name": msg.get("name", "Аноним"),
        "text": msg.get("text", ""),
        "time": msg.get("time", ""),
        "date": msg.get("date", ""),
        "location": msg.get("location"),
        "poll": msg.get("poll"),
        "contact": msg.get("contact"),
        "special": special,
        "media_files": [],
    }


def _message_can_be_prefiltered(msg: dict, chat_id: int = 0) -> bool:
    """Do not fetch attachments for rows whose identity is already reliable."""
    if any(
        msg.get(key) for key in (
            "images", "image_url_candidates", "documents", "attachments", "photo_visual_hint",
            "voice_hint", "video_note_hint", "sticker_hint", "animated_emoji_hint",
        )
    ):
        # A previously delivered row can be recognized by its URL identity plus
        # author, caption and timestamp, without downloading the photo again.
        if msg.get("source_id_is_index"):
            try:
                key = _cached_row_url_key(msg)
                if key and key in message_cache_by_chat.get(chat_id, set()):
                    return True
            except (TypeError, ValueError):
                pass
        elif not msg.get("poll"):
            try:
                key = get_legacy_message_hash(msg)
                if key and key in message_cache_by_chat.get(chat_id, set()):
                    return True
            except (TypeError, ValueError):
                pass
        return False
    if _has_media_independent_content(_message_cache_stub(msg)):
        return True
    source_id = str(msg.get("source_id") or "").strip()
    return bool(source_id and not msg.get("source_id_is_index"))


def _spool_media_payload(media: dict, chat_id: int, source_id: str) -> str:
    """Move one completed attachment from RAM to a temporary file."""
    data = media.get("bytes")
    if not isinstance(data, (bytes, bytearray)) or not data:
        return ""
    suffix = os.path.splitext(str(media.get("filename") or ""))[1][:12]
    path = ""
    try:
        fd, path = tempfile.mkstemp(prefix=f"max-{int(chat_id)}-", suffix=suffix, dir=MEDIA_SPOOL_DIR)
        with os.fdopen(fd, "wb") as output:
            output.write(data)
        media["size_bytes"] = len(data)
        media["temp_path"] = path
        media.pop("bytes", None)
        return path
    except OSError as exc:
        if path:
            try:
                os.remove(path)
            except OSError:
                pass
        media["spool_failed"] = True
        media.pop("bytes", None)
        debug_logger.warning(
            "MEDIA_SPOOL_FAILED chat_id=%s source_id=%s bytes=%s error=%s",
            chat_id, source_id or "?", len(data), log_preview(exc, 180),
        )
        return ""

def get_media_hash(data=None, url=None) -> str:
    if isinstance(data, (bytes, bytearray)):
        return hashlib.md5(bytes(data)).hexdigest()
    if isinstance(data, str):
        return hashlib.md5(data.encode("utf-8")).hexdigest()
    if url is not None:
        return hashlib.md5(str(url).encode("utf-8")).hexdigest()
    return hashlib.md5(str(data).encode("utf-8")).hexdigest()


def _image_visual_hash(data: bytes):
    """Small perceptual hash used only to drop screenshot fallbacks of an image already fetched."""
    try:
        from PIL import Image, ImageOps
        with Image.open(io.BytesIO(data)) as source:
            image = ImageOps.exif_transpose(source).convert("L")
            aspect = image.width / max(1, image.height)
            image = image.resize((9, 8))
            pixels = list(image.getdata())
        bits = 0
        for y in range(8):
            for x in range(8):
                bits = (bits << 1) | int(pixels[y * 9 + x] > pixels[y * 9 + x + 1])
        return aspect, bits
    except Exception:
        return None


def _photo_content_fingerprint(data: bytes) -> str:
    """Small comparison signature; never modifies the uploaded image."""
    try:
        from PIL import Image, ImageOps
        with Image.open(io.BytesIO(data)) as source:
            image = ImageOps.exif_transpose(source).convert("RGB")
            aspect = image.width / max(1, image.height)
            sample = image.resize((24, 24), Image.Resampling.LANCZOS)
            return f"photo-v1:{aspect:.4f}:{sample.tobytes().hex()}"
    except Exception:
        return ""


def _same_photo_content_fingerprint(first: str, second: str) -> bool:
    try:
        version_a, aspect_a, pixels_a = str(first).split(":", 2)
        version_b, aspect_b, pixels_b = str(second).split(":", 2)
        if version_a != "photo-v1" or version_b != "photo-v1":
            return False
        a, b = float(aspect_a), float(aspect_b)
        if min(a, b) <= 0 or abs(a - b) / max(a, b) > 0.02:
            return False
        left, right = bytes.fromhex(pixels_a), bytes.fromhex(pixels_b)
        if len(left) != 1728 or len(right) != 1728:
            return False
        differences = [abs(x - y) for x, y in zip(left, right)]
        return sum(differences) / len(differences) <= 4 and sum(d > 40 for d in differences) <= 17
    except (TypeError, ValueError):
        return False


def _photo_caption_key(text: str) -> str:
    normalized = normalize_for_hash(text)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest() if normalized else ""


def _photo_media_fingerprint(media: dict) -> str:
    if media.get("type") != "image":
        return ""
    fingerprint = str(media.get("photo_fingerprint") or "")
    if fingerprint.startswith("photo-v1:"):
        return fingerprint
    data = media.get("bytes")
    if isinstance(data, (bytes, bytearray)) and data:
        return _photo_content_fingerprint(bytes(data))
    path = str(media.get("temp_path") or "")
    if path:
        try:
            with open(path, "rb") as source:
                return _photo_content_fingerprint(source.read(MAX_MEDIA_DOWNLOAD_BYTES + 1))
        except OSError:
            pass
    return ""


def _photo_delivery_match(media: dict, chat_id: int, caption: str = "") -> tuple[bool, bool]:
    """Return whether the photo and its caption were already delivered to this chat."""
    fingerprint = _photo_media_fingerprint(media)
    exact_hash = str(media.get("dedupe_hash") or media.get("hash") or "")
    caption_key = _photo_caption_key(caption)
    with MESSAGE_CACHE_LOCK:
        known = set(photo_cache_by_chat.get(chat_id, ()))
    matched = bool(exact_hash and exact_hash in known)
    caption_matched = False
    for entry in known:
        if not isinstance(entry, str):
            continue
        if entry.startswith("photo-v1:") and fingerprint and _same_photo_content_fingerprint(fingerprint, entry):
            matched = True
        elif entry.startswith("photo-caption-v1:"):
            try:
                _, saved_caption, saved_photo = entry.split(":", 2)
            except ValueError:
                continue
            if caption_key and saved_caption == caption_key and fingerprint and _same_photo_content_fingerprint(fingerprint, saved_photo):
                matched = True
                caption_matched = True
    return matched, caption_matched


def mark_photo_delivery_seen(media: dict, chat_id: int, caption: str = "") -> None:
    fingerprint = _photo_media_fingerprint(media)
    if not fingerprint:
        return
    caption_key = _photo_caption_key(caption)
    with MESSAGE_CACHE_LOCK:
        cache = photo_cache_by_chat.setdefault(chat_id, set())
        cache.add(fingerprint)
        if caption_key:
            cache.add(f"photo-caption-v1:{caption_key}:{fingerprint}")


def filter_delivered_photos(post: dict, chat_id: int):
    """Remove previously delivered photos; retain genuinely new captions and other media."""
    media_files = list(post.get("media_files") or [])
    caption = str(post.get("text") or "")
    kept, removed, all_captions_seen = [], 0, True
    for media in media_files:
        if not isinstance(media, dict) or media.get("type") != "image":
            kept.append(media)
            continue
        seen, caption_seen = _photo_delivery_match(media, chat_id, caption)
        if seen:
            removed += 1
            all_captions_seen = all_captions_seen and (not caption.strip() or caption_seen)
        else:
            kept.append(media)
    if not removed:
        return post, 0, False
    filtered = dict(post)
    filtered["media_files"] = kept
    only_duplicate = not kept and all_captions_seen and not any(
        post.get(key) for key in ("poll", "contact", "location")
    )
    return filtered, removed, only_duplicate


def _image_color_key(data: bytes) -> str:
    """Keep a small color signature alongside the grayscale image hash."""
    try:
        from PIL import Image, ImageOps
        with Image.open(io.BytesIO(data)) as source:
            sample = ImageOps.exif_transpose(source).convert("RGB").resize((4, 4), Image.Resampling.LANCZOS)
            return bytes(sample.tobytes()).hex()
    except Exception:
        return ""


def _similar_image_colors(first: str, second: str) -> bool:
    try:
        left, right = bytes.fromhex(first), bytes.fromhex(second)
        if len(left) != 48 or len(right) != 48:
            return False
        differences = [abs(a - b) for a, b in zip(left, right)]
        return sum(differences) / len(differences) <= 12 and max(differences) <= 48
    except (TypeError, ValueError):
        return False


def _same_visual_image(first, second) -> bool:
    if not first or not second or abs(first[0] - second[0]) > 0.06:
        return False
    return (first[1] ^ second[1]).bit_count() <= 1

def _similar_visual_image(first, second) -> bool:
    if not first or not second or abs(first[0] - second[0]) > 0.06:
        return False
    return (first[1] ^ second[1]).bit_count() <= 4


def _same_photo_rendition(first: bytes, second: bytes) -> bool:
    """Compare resized renditions without relying on JPEG/WebP byte hashes."""
    try:
        from PIL import Image, ImageChops, ImageOps, ImageStat

        def load(data):
            with Image.open(io.BytesIO(data)) as source:
                image = ImageOps.exif_transpose(source).convert("RGB")
                image.thumbnail((512, 512), Image.Resampling.LANCZOS)
                return image

        first_image, second_image = load(first), load(second)
        first_aspect = first_image.width / max(1, first_image.height)
        second_aspect = second_image.width / max(1, second_image.height)
        pairs = [(first_image, second_image)]
        if abs(first_aspect - second_aspect) > max(first_aspect, second_aspect) * 0.02:
            # MAX may crop the in-chat thumbnail to fit its tile. Compare the
            # centered crop as well, while retaining the full original to send.
            def center_crop(image, aspect):
                width, height = image.size
                crop_width = min(width, round(height * aspect))
                crop_height = min(height, round(width / aspect))
                left, top = (width - crop_width) // 2, (height - crop_height) // 2
                return image.crop((left, top, left + crop_width, top + crop_height))

            if max(first_aspect, second_aspect) / min(first_aspect, second_aspect) > 2.5:
                return False
            pairs.append((center_crop(first_image, second_aspect), second_image))
            pairs.append((first_image, center_crop(second_image, first_aspect)))
        for left, right in pairs:
            difference = ImageChops.difference(
                left.resize((48, 48), Image.Resampling.LANCZOS),
                right.resize((48, 48), Image.Resampling.LANCZOS),
            )
            means = ImageStat.Stat(difference).mean
            histogram = difference.histogram()
            large = sum(sum(histogram[channel * 256 + 48:(channel + 1) * 256]) for channel in range(3))
            if sum(means) / 3 <= 12 and large / (48 * 48 * 3) <= 0.06:
                return True
        return False
    except Exception:
        return False


def _visual_cache_key(visual) -> str:
    return f"visual:{visual[0]:.4f}:{visual[1]:016x}"

def _parse_visual_cache_key(value):
    try:
        prefix, aspect, bits = str(value).split(":", 2)
        if prefix != "visual":
            return None
        return float(aspect), int(bits, 16)
    except (TypeError, ValueError):
        return None

def is_new_message(post: dict, chat_id: int = 0) -> bool:
    if not isinstance(chat_id, int):
        print(f"⚠️ Некорректный chat_id в is_new_message: {chat_id}")
        return False
    if _is_forced_reparse_message(post, chat_id):
        return True
    cache = message_cache_by_chat.get(chat_id, set())
    source_id = str(post.get("source_id") or "").strip()
    index_with_media = bool(post.get("source_id_is_index") and post.get("media_files"))
    if post.get("source_id_is_index"):
        # Virtualized row positions and image URLs can change between scans.
        # Compare the message's content and timestamp before using legacy keys.
        row_key = _cached_row_url_key(post)
        if (row_key and row_key in cache) or _matches_delivery_row(post, cache):
            return False
    if source_id and not post.get("source_id_is_index"):
        # Prefer a previously cached stable id, but do not treat an unfamiliar
        # id as proof that a post is new. MAX can expose a different DOM id after
        # reloading a card that an older parser version cached by content (or
        # when an index-based id was replaced by a stable id). Fall through to
        # the content signatures below so that such cached history is suppressed.
        stable_id_hash = get_legacy_message_hash(post)
        if stable_id_hash and stable_id_hash in cache:
            binding = _stable_content_binding(post)
            if binding and binding not in cache:
                cache.add(binding)
                save_message_cache()
            return False
        binding = _stable_content_binding(post)
        if binding:
            prefix = binding.rsplit(":", 1)[0] + ":"
            # Two real MAX IDs can carry identical text in the same minute.
            if any(key.startswith(prefix) and key != binding for key in cache):
                return True
    signature = _get_post_content_signature(post)
    known_signatures = message_signatures_by_chat.get(chat_id, set())
    if signature and signature in known_signatures:
        # Upgrade an old exact match while its original bytes are available.
        # Future scans can then recognize another rendition of the same photo.
        if post.get("source_id_is_index") and not _delivery_row_keys(post).issubset(cache):
            mark_message_seen(post, chat_id=chat_id)
            save_message_cache()
        return False
    # Some older caches stored visual hashes separately. Require both the
    # message signature and a matching photo before upgrading those entries.
    media = post.get("media_files") or []
    if index_with_media and len(media) == 1 and media[0].get("type") == "image" and not post.get("poll"):
        visual = _parse_visual_cache_key(media[0].get("visual_hash"))
        prefix = _get_post_text_signature(post) + "|"
        if (visual and post.get("date") and post.get("time")
                and any(isinstance(sig, str) and sig.startswith(prefix) and len(sig) > len(prefix)
                        for sig in known_signatures)
                and any(_same_visual_image(visual, _parse_visual_cache_key(old))
                        for old in photo_cache_by_chat.get(chat_id, ()))):
            mark_message_seen(post, chat_id=chat_id)
            save_message_cache()
            return False
    if normalize_for_hash(post.get("name", "")).casefold() in {"", "аноним"}:
        authorless_signature = _get_authorless_post_signature(post)
        authorless_text_signature = _get_authorless_text_signature(post)
        if (
            authorless_signature in known_signatures
            or (
                _has_media_independent_content(post)
                and authorless_text_signature in known_signatures
            )
        ):
            return False
    text_signature = _get_post_text_signature(post)
    if not index_with_media and _has_media_independent_content(post) and text_signature and text_signature in known_signatures:
        mark_message_seen(post, chat_id=chat_id)
        return False
    # Старые версии добавляли к подписи фотографии/видео. Ищем историческую
    # подпись с той же текстовой частью, чтобы обновившиеся вложения не создавали
    # новое сообщение. После совпадения записываем новый стабильный ключ.
    if not index_with_media and _has_media_independent_content(post) and text_signature and any(
        cached_signature.startswith(text_signature + "|")
        for cached_signature in known_signatures
        if isinstance(cached_signature, str)
    ):
        mark_message_seen(post, chat_id=chat_id)
        return False
    special = post.get("special") if isinstance(post.get("special"), dict) else {}
    poll = post.get("poll") or special.get("poll") or {}
    msg_hash = get_message_hash(post)
    if msg_hash in cache:
        if poll and signature and signature not in known_signatures:
            return True
        if post.get("source_id_is_index") and not _delivery_row_keys(post).issubset(cache):
            mark_message_seen(post, chat_id=chat_id)
            save_message_cache()
        return False
    text_hash = get_text_message_hash(post)
    if not index_with_media and text_hash and text_hash in cache:
        if poll and signature and signature not in known_signatures:
            return True
        return False
    legacy_hash = get_legacy_message_hash(post)
    if legacy_hash and legacy_hash in cache:
        if poll and signature and signature not in known_signatures:
            return True
        # Старый кэш мог быть создан по data-index. Мигрируем его
        # на стабильный контентный ключ, чтобы дальнейшая переиндексация
        # после системных событий MAX не привела к повторной отправке.
        cache.add(msg_hash)
        if text_hash:
            cache.add(text_hash)
        if signature:
            message_signatures_by_chat.setdefault(chat_id, set()).add(signature)
        return False
    if _matches_cached_message_across_midnight(post, cache, known_signatures):
        # Persist the new date form so the same old card remains suppressed after
        # the midnight guard window and across a bot restart.
        mark_message_seen(post, chat_id=chat_id)
        save_message_cache()
        return False
    return True


def _is_max_invite_url(source_url: str) -> bool:
    """Recognize MAX invitation routes separately from direct chat routes."""
    try:
        parsed = urlparse(str(source_url or ""))
        host = (parsed.hostname or "").lower().rstrip(".")
        return (
            (host == "max.ru" or host.endswith(".max.ru"))
            and bool(re.match(r"^/(?:join|invite|invitation)(?:/|$)", parsed.path, re.I))
        )
    except (TypeError, ValueError):
        return False


def _accept_max_invite_if_available(page, source_url: str, chat_id: int):
    """Never join MAX sources automatically; require a manually joined account."""
    source_parts = urlparse(source_url)
    source_host = (source_parts.hostname or "").lower().rstrip(".")
    if source_host != "max.ru" and not source_host.endswith(".max.ru"):
        return False
    is_invite_link = _is_max_invite_url(source_url)

    invite_actions = re.compile(
        r"^(?:вступить(?: в (?:чат|группу|канал))?|"
        r"присоединиться(?: к (?:чату|группе|каналу))?|"
        r"подписаться(?: на канал)?|"
        r"принять(?: приглашение)?|отправить заявку|запросить вступление|"
        r"join(?: chat| group| channel)?|subscribe|request to join)$",
        re.I,
    )
    if is_invite_link:
        raise Exception("MAX_INVITE_MANUAL_REQUIRED")

    # A direct chat URL can still show a preview with a Join/Subscribe action.
    # Never click it here; the account owner/admin must join it manually first.
    try:
        labels = page.locator("button, [role='button']").evaluate_all("""buttons => buttons
            .filter(button => {
                const rect=button.getBoundingClientRect(), style=getComputedStyle(button);
                return rect.width>0&&rect.height>0&&style.display!=='none'&&
                    style.visibility!=='hidden'&&Number(style.opacity||1)>0;
            })
            .map(button => String(button.innerText||button.textContent||
                button.getAttribute('aria-label')||button.title||'').replace(/\\s+/g,' ').trim())
        """)
    except Exception as error:
        # A transient/detached button must not abort sending an ordinary message.
        debug_logger.debug(
            "MAX_INVITE_ACTION_SCAN_SKIPPED chat_id=%s error_type=%s",
            chat_id, type(error).__name__,
        )
        return False
    if any(invite_actions.fullmatch(label) for label in labels if label):
        raise Exception("MAX_INVITE_MANUAL_REQUIRED")
    return False

def mark_message_seen(post: dict, chat_id: int = 0) -> None:
    with MESSAGE_CACHE_LOCK:
        if chat_id not in message_cache_by_chat:
            message_cache_by_chat[chat_id] = set()
        message_cache_by_chat[chat_id].update(_delivery_row_keys(post))
        binding = _stable_content_binding(post)
        if binding:
            message_cache_by_chat[chat_id].add(binding)
        if chat_id not in message_signatures_by_chat:
            message_signatures_by_chat[chat_id] = set()
        signature = _get_post_content_signature(post)
        if signature:
            message_signatures_by_chat[chat_id].add(signature)
        message_signatures_by_chat[chat_id].add(_get_authorless_post_signature(post))
        if _has_media_independent_content(post):
            message_signatures_by_chat[chat_id].add(_get_authorless_text_signature(post))
        text_signature = _get_post_text_signature(post)
        if _has_media_independent_content(post) and text_signature:
            message_signatures_by_chat[chat_id].add(text_signature)
        msg_hash = get_message_hash(post)
        if msg_hash:
            message_cache_by_chat[chat_id].add(msg_hash)
        text_hash = get_text_message_hash(post)
        if text_hash:
            message_cache_by_chat[chat_id].add(text_hash)
        legacy_hash = get_legacy_message_hash(post)
        if legacy_hash:
            message_cache_by_chat[chat_id].add(legacy_hash)
        source_id = str(post.get("source_id") or "").strip()
        if source_id:
            for token in _forced_reparse_tokens(post):
                forced_reparse_message_ids_by_chat.get(chat_id, set()).discard(token)
            # The initial boundary must stay fixed. Advancing it after a later
            # successful delivery would discard an earlier failed message.


def remove_message_cache_entry_for_reparse(chat_id: int, record: dict) -> bool:
    """Forget only one sent MAX post and arm a one-shot replay for the next poll."""
    try:
        chat_id = int(chat_id)
    except (TypeError, ValueError):
        return False
    record = record if isinstance(record, dict) else {}
    source_id = str(record.get("source_id") or "").strip()
    if not source_id:
        return False
    media_hashes = [str(value).strip() for value in record.get("media_hashes") or [] if str(value).strip()]
    stub = {
        "source_id": source_id,
        "source_id_is_index": bool(record.get("source_id_is_index")),
        "idx": source_id,
        "name": str(record.get("name") or "Аноним"),
        "text": str(record.get("full_text") or ""),
        "date": str(record.get("date") or ""),
        "time": str(record.get("time") or ""),
        "location": record.get("location"),
        "poll": record.get("poll"),
        "contact": None,
        "special": {key: record.get(key) for key in ("location", "poll") if record.get(key)},
        "media_files": [{"hash": value} for value in media_hashes],
    }
    stable_key = get_legacy_message_hash(stub)
    target_key = stable_key or get_message_hash(stub)
    forced_tokens = {
        str(value).strip()
        for value in (record.get("reparse_tokens") or [])
        if str(value).strip().startswith("reparse-v1:")
    }
    old_token = str(record.get("reparse_token") or "").strip()
    if old_token.startswith("reparse-v1:"):
        forced_tokens.add(old_token)
    # Also add the signature alias. Older sent-record files may have only a
    # numeric source ID, while the next MAX scan can expose that row as an
    # index (or vice versa).
    forced_tokens.update(_forced_reparse_tokens(stub))
    if not forced_tokens:
        return False
    with MESSAGE_CACHE_LOCK:
        message_cache_by_chat.setdefault(chat_id, set()).discard(target_key)
        forced_reparse_message_ids_by_chat.setdefault(chat_id, set()).update(forced_tokens)
        photo_cache_by_chat.setdefault(chat_id, set()).difference_update(media_hashes)
    save_message_cache()
    save_photo_cache()
    debug_logger.info(
        "MAX_MESSAGE_CACHE_RESET chat_id=%s source_id=%s replay_tokens=%s removed_keys=%s removed_media=%s",
        chat_id, source_id, len(forced_tokens), int(bool(target_key)), len(media_hashes),
    )
    return True


def cancel_message_reparse_request(chat_id: int, record: dict) -> int:
    """Cancel any queued source reparse for a record before an exact resend."""
    try:
        chat_id = int(chat_id)
    except (TypeError, ValueError):
        return 0
    record = record if isinstance(record, dict) else {}
    source_id = str(record.get("source_id") or "").strip()
    if not source_id:
        return 0
    media_hashes = [str(value).strip() for value in record.get("media_hashes") or [] if str(value).strip()]
    stub = {
        "source_id": source_id,
        "source_id_is_index": bool(record.get("source_id_is_index")),
        "idx": source_id,
        "name": str(record.get("name") or "Аноним"),
        "text": str(record.get("full_text") or ""),
        "date": str(record.get("date") or ""),
        "time": str(record.get("time") or ""),
        "location": record.get("location"),
        "poll": record.get("poll"),
        "contact": None,
        "special": {key: record.get(key) for key in ("location", "poll") if record.get(key)},
        "media_files": [{"hash": value} for value in media_hashes],
    }
    tokens = set(_forced_reparse_tokens(stub))
    tokens.update(
        str(value).strip()
        for value in (record.get("reparse_tokens") or [])
        if str(value).strip().startswith("reparse-v1:")
    )
    old_token = str(record.get("reparse_token") or "").strip()
    if old_token.startswith("reparse-v1:"):
        tokens.add(old_token)
    if not tokens:
        return 0
    with MESSAGE_CACHE_LOCK:
        pending = forced_reparse_message_ids_by_chat.get(chat_id, set())
        removed = len(tokens.intersection(pending))
        pending.difference_update(tokens)
        if not pending:
            forced_reparse_message_ids_by_chat.pop(chat_id, None)
        ambiguous_forced_reparse_signatures_by_chat.pop(chat_id, None)
    if removed:
        save_message_cache()
    return removed

def is_new_media(data=None, chat_id: int = 0, url=None, media_hash=None) -> bool:
    if not isinstance(chat_id, int):
        print(f"⚠️ Некорректный chat_id в is_new_media: {chat_id}")
        return False
    if media_hash is None:
        media_hash = get_media_hash(data=data, url=url)
    cache = photo_cache_by_chat.get(chat_id, set())
    target_visual = _parse_visual_cache_key(media_hash)
    if target_visual:
        for cached_hash in cache:
            cached_visual = _parse_visual_cache_key(cached_hash)
            if _similar_visual_image(target_visual, cached_visual):
                return False
    return media_hash not in cache

def mark_media_seen(data=None, chat_id: int = 0, url=None, media_hash=None) -> None:
    if media_hash is None:
        media_hash = get_media_hash(data=data, url=url)
    if media_hash:
        with MESSAGE_CACHE_LOCK:
            photo_cache_by_chat.setdefault(chat_id, set()).add(media_hash)

def clear_chat_cache(chat_id: int):
    with MESSAGE_CACHE_LOCK:
        message_cache_by_chat.pop(chat_id, None)
        message_signatures_by_chat.pop(chat_id, None)
        message_baseline_by_chat.pop(chat_id, None)
        forced_reparse_message_ids_by_chat.pop(chat_id, None)
        ambiguous_forced_reparse_signatures_by_chat.pop(chat_id, None)
    photo_cache_by_chat.pop(chat_id, None)
    recent_post_hashes_by_chat.pop(chat_id, None)
    save_message_cache()
    save_photo_cache()

def clear_all_caches():
    global message_cache_by_chat, photo_cache_by_chat, message_signatures_by_chat, message_baseline_by_chat
    global forced_reparse_message_ids_by_chat
    global ambiguous_forced_reparse_signatures_by_chat
    with MESSAGE_CACHE_LOCK:
        message_cache_by_chat.clear()
        message_signatures_by_chat.clear()
        message_baseline_by_chat.clear()
        forced_reparse_message_ids_by_chat.clear()
        ambiguous_forced_reparse_signatures_by_chat.clear()
    photo_cache_by_chat.clear()
    for filename in [SEEN_MESSAGES_FILE, PHOTO_CACHE_FILE]:
        if os.path.exists(filename):
            os.remove(filename)

#! ==========================================
#! 3. ЗАГРУЗКА МЕДИА
#! ==========================================

def _browser_cookies_as_dict(context) -> dict:
    try:
        return {cookie["name"]: cookie["value"] for cookie in context.cookies()}
    except Exception:
        return {}

def _looks_like_image(data: bytes, content_type: str = "") -> bool:
    if not data:
        return False
    ct = (content_type or "").lower()
    if ct.startswith("image/"):
        return True
    data = data.lstrip()
    signatures = (
        b"\xff\xd8\xff",      # JPEG
        b"\x89PNG\r\n\x1a\n", # PNG
        b"GIF8",              # GIF
        b"BM",                # BMP
        b"<svg",
        b"<?xml",
    )
    return (
        any(data.startswith(signature) for signature in signatures)
        or (data.startswith(b"RIFF") and data[8:12] == b"WEBP")
    )


def _sniff_rich_media_type(data: bytes, content_type: str = "") -> str:
    """Identify audio/video returned for an image candidate so it is not retried as a photo."""
    content_type = (content_type or "").split(";", 1)[0].strip().lower()
    if content_type.startswith("video/"):
        return "video"
    if content_type.startswith("audio/"):
        return "audio"
    if len(data) > 12 and data[4:8] == b"ftyp":
        return "video"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return "video"
    if data.startswith(b"OggS") or data.startswith(b"ID3") or data.startswith(b"fLaC"):
        return "audio"
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        return "audio"
    return ""


def _media_size_limit_marker(
    chat_id: int, url: str, media_type: str, size_bytes: int, limit_bytes: int = None
) -> dict:
    size_bytes = max(0, int(size_bytes or 0))
    limit_bytes = int(limit_bytes or MAX_MEDIA_DOWNLOAD_BYTES)
    debug_logger.warning(
        "MAX_MEDIA_SKIPPED chat_id=%s type=%s bytes=%s limit=%s url=%s",
        chat_id, media_type, size_bytes, limit_bytes, log_preview(url, 180),
    )
    return {
        "url": url,
        "type": media_type,
        "oversized": True,
        "size_bytes": size_bytes,
    }


def _declared_media_size(headers) -> int:
    try:
        return max(0, int(headers.get("content-length") or headers.get("Content-Length") or 0))
    except (TypeError, ValueError, AttributeError):
        return 0

def get_media_bytes(
    url: str,
    media_type: str = "image",
    chat_id: int = 0,
    context=None,
    page=None,
) -> dict | None:
    if not isinstance(chat_id, int):
        print(f"⚠️ Некорректный chat_id в get_media_bytes: {chat_id}")
        return None
    if not url:
        return None
    for attempt in range(1, 4):
        try:
            if url.startswith("data:"):
                header, encoded = url.split(",", 1)
                if len(encoded) > (MAX_MEDIA_DOWNLOAD_BYTES * 4 // 3 + 8):
                    return _media_size_limit_marker(chat_id, url, media_type, len(encoded) * 3 // 4)
                data = base64.b64decode(encoded)
                content_type = header[5:].split(";", 1)[0] if header.startswith("data:") else ""
            elif url.startswith("blob:"):
                if page is None:
                    print(f"[{chat_id}] ⚠️ blob URL требует активную страницу MAX")
                    return None
                result = page.evaluate(
                    """
                    async ({url, maxBytes}) => {
                        const response = await fetch(url, {credentials: "include"});
                        if (!response.ok) throw new Error(`HTTP ${response.status}`);
                        const blob = await response.blob();
                        if (blob.size > maxBytes) return {oversizedSize: blob.size, contentType: blob.type || ""};
                        const dataUrl = await new Promise((resolve, reject) => {
                            const reader = new FileReader();
                            reader.onload = () => resolve(reader.result);
                            reader.onerror = () => reject(reader.error || new Error("FileReader failed"));
                            reader.readAsDataURL(blob);
                        });
                        return {
                            dataUrl,
                            contentType: blob.type || ""
                        };
                    }
                    """,
                    {"url": url, "maxBytes": MAX_MEDIA_DOWNLOAD_BYTES},
                )
                if result.get("oversizedSize"):
                    return _media_size_limit_marker(chat_id, url, media_type, result["oversizedSize"])
                encoded_data = str(result.get("dataUrl") or "")
                if "," not in encoded_data:
                    raise RuntimeError("blob вернул пустые данные")
                data = base64.b64decode(encoded_data.split(",", 1)[1])
                content_type = result.get("contentType", "")
            elif url.startswith(("http://", "https://")):
                headers = {
                    "Referer": "https://web.max.ru/",
                    "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8"
                    if media_type == "image" else "*/*",
                }
                response = None
                # Для картинок MAX часто требует cookies/контекст браузера.
                # requests() в таком случае возвращает HTML shell (~250 KB),
                # из-за чего caption сохранялся, а фото терялось.
                if context is not None:
                    try:
                        response = context.request.get(url, headers=headers, timeout=60_000, fail_on_status_code=False)
                    except Exception:
                        response = None
                if response is not None and response.ok:
                    declared_size = _declared_media_size(response.headers)
                    if declared_size > MAX_MEDIA_DOWNLOAD_BYTES:
                        try:
                            response.dispose()
                        except Exception:
                            pass
                        return _media_size_limit_marker(chat_id, url, media_type, declared_size)
                    content_type = response.headers.get("content-type", "")
                    data = response.body()
                    try:
                        response.dispose()
                    except Exception:
                        pass
                    if len(data) > MAX_MEDIA_DOWNLOAD_BYTES:
                        return _media_size_limit_marker(chat_id, url, media_type, len(data))
                else:
                    cookies = _browser_cookies_as_dict(context) if context is not None else {}
                    fallback_headers = {
                        "User-Agent": (
                            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/140.0 Safari/537.36"
                        ),
                        "Referer": "https://web.max.ru/",
                        "Accept": headers["Accept"],
                    }
                    with requests.get(
                        url, headers=fallback_headers, cookies=cookies,
                        timeout=(15, 60), stream=True,
                    ) as response2:
                        response2.raise_for_status()
                        declared_size = _declared_media_size(response2.headers)
                        if declared_size > MAX_MEDIA_DOWNLOAD_BYTES:
                            return _media_size_limit_marker(chat_id, url, media_type, declared_size)
                        chunks = bytearray()
                        for chunk in response2.iter_content(chunk_size=256 * 1024):
                            if not chunk:
                                continue
                            chunks.extend(chunk)
                            if len(chunks) > MAX_MEDIA_DOWNLOAD_BYTES:
                                return _media_size_limit_marker(chat_id, url, media_type, len(chunks))
                        data = bytes(chunks)
                        content_type = response2.headers.get("content-type", "")
                # Последний browser-only fallback полезен для CORS/proxy URLs.
                if media_type == "image" and (not data or not _looks_like_image(data, content_type)) and page is not None:
                    try:
                        fetched = page.evaluate(
                            """async ({url, maxBytes}) => {
                                const r = await fetch(url, {credentials:'include', headers:{'Accept':'image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8'}});
                                if (!r.ok) throw new Error(`HTTP ${r.status}`);
                                const b = await r.blob();
                                if (b.size > maxBytes) return {oversizedSize:b.size, contentType:b.type||''};
                                const dataUrl = await new Promise((resolve,reject)=>{
                                    const reader=new FileReader();
                                    reader.onload=()=>resolve(reader.result);
                                    reader.onerror=()=>reject(reader.error||new Error('FileReader failed'));
                                    reader.readAsDataURL(b);
                                });
                                return {dataUrl, contentType:b.type||''};
                            }""",
                            {"url": url, "maxBytes": MAX_MEDIA_DOWNLOAD_BYTES},
                        )
                        if fetched.get("oversizedSize"):
                            return _media_size_limit_marker(chat_id, url, media_type, fetched["oversizedSize"])
                        browser_data_url = str(fetched.get("dataUrl") or "")
                        browser_bytes = (
                            base64.b64decode(browser_data_url.split(",", 1)[1])
                            if "," in browser_data_url else b""
                        )
                        browser_type = fetched.get("contentType") or ""
                        if browser_bytes:
                            data = browser_bytes
                            content_type = browser_type or content_type
                    except Exception:
                        pass
            else:
                print(f"[{chat_id}] ⚠️ Неизвестный URL медиа: {url[:120]}")
                return None
            if not data:
                raise RuntimeError("MAX вернул пустой файл")
            if len(data) > MAX_MEDIA_DOWNLOAD_BYTES:
                return _media_size_limit_marker(chat_id, url, media_type, len(data))
            detected_type = _sniff_rich_media_type(data, content_type) if media_type == "image" else ""
            if detected_type:
                result = {
                    "url": url,
                    "bytes": data,
                    "type": detected_type,
                    "hash": get_media_hash(data=data),
                    "content_type": content_type,
                }
                result["filename"] = _media_filename(
                    "", url, content_type, data, detected_type
                )
                return result
            if media_type == "image":
                if len(data) < 500:
                    return None
                if not _looks_like_image(data, content_type):
                    # Если MAX вернул HTML shell вместо картинки, не повторяем
                    # бессмысленные запросы. Выходим в screenshot fallback ниже.
                    if str(content_type or "").lower().startswith("text/html") or data.lstrip().lower().startswith((b"<html", b"<!doctype")):
                        return None
                    raise RuntimeError(
                        f"ответ не похож на изображение: content-type={content_type!r}, size={len(data)}"
                    )
            media_hash = get_media_hash(data=data)
            return {
                "url": url,
                "bytes": data,
                "type": media_type,
                "hash": media_hash,
                "content_type": content_type,
            }
        except Exception as error:
            if attempt < 3:
                time.sleep(1.5)
    return None


def _image_quality_rank(media: dict) -> tuple[int, int, int, int]:
    """Rank MAX renditions by real pixel dimensions, then preserve the larger source."""
    data = (media or {}).get("bytes")
    if not isinstance(data, (bytes, bytearray)) or not data:
        return (0, 0, 0, 0)
    width = height = 0
    try:
        from PIL import Image
        with Image.open(io.BytesIO(bytes(data))) as image:
            width, height = image.size
    except Exception:
        pass
    return (int(width) * int(height), int(width), int(height), len(data))


def _photo_resolution_sufficient(media: dict, min_short_side: int | None = None) -> bool:
    """A small chat preview cannot establish that the original was fetched."""
    _, width, height, _ = _image_quality_rank(media)
    limit = MAX_MIN_PHOTO_SHORT_SIDE if min_short_side is None else max(0, min_short_side)
    return width > 0 and height > 0 and min(width, height) >= limit


def _photo_rendition_score(media: dict, source: str = "card") -> tuple:
    """Prefer actual pixels, then detail and bytes, over the source label."""
    area, width, height, size = _image_quality_rank(media)
    detail = _image_detail_score(bytes(media.get("bytes") or b"")) if area else 0
    return (area, detail, size, {"card": 0, "viewer": 1, "download": 2}.get(source, 0))


def _image_detail_score(data: bytes) -> float:
    """Estimate visible edge detail at a common display size for equal-size images."""
    try:
        from PIL import Image, ImageChops, ImageFilter, ImageOps, ImageStat
        with Image.open(io.BytesIO(data)) as source:
            image = ImageOps.exif_transpose(source).convert("L")
            image.thumbnail((256, 256), Image.Resampling.LANCZOS)
            image = image.filter(ImageFilter.GaussianBlur(0.65))
        if image.width < 3 or image.height < 3:
            return 0.0
        w, h = image.size
        origin = image.crop((0, 0, w - 1, h - 1))
        horizontal = ImageChops.difference(origin, image.crop((1, 0, w, h - 1)))
        vertical = ImageChops.difference(origin, image.crop((0, 1, w - 1, h)))
        return (ImageStat.Stat(horizontal).mean[0] + ImageStat.Stat(vertical).mean[0]) / 2
    except Exception:
        return 0.0

def is_human_message(msg: dict) -> bool:
    """Принимает любой реальный тип сообщения MAX, включая сообщения без текста."""
    text = (msg.get("text") or "").strip()
    has_media = bool(
        msg.get("images") or msg.get("documents") or msg.get("attachments")
        or msg.get("emoji_image_urls") or msg.get("voice_hint")
        or msg.get("video_note_hint") or msg.get("emoji_texts")
        or msg.get("sticker_hint") or msg.get("animated_emoji_hint")
    )
    has_special = bool(
        msg.get("location") or msg.get("poll") or msg.get("contact")
    )
    has_sticker = bool(msg.get("stickers"))
    # Emoji-only и короткие сообщения тоже являются полноценными сообщениями.
    if not text and not has_media and not has_special and not has_sticker:
        return False

    if any(phrase in text.casefold() for phrase in [
        "теперь в max", "now on max", "напишите что-нибудь", "write something",
        "сферум", "удалил", "удалила", "изменил", "изменила", "вошел", "вошла",
        "покинул", "покинула", "добавил", "добавила", "исключил", "исключила",
        "пригласил", "пригласила", "системное", "создал чат", "создала чат",
        "вернулся", "вернулась",
    ]):
        return False

    # Не ограничиваем длину медиа/спецсообщений: подпись может быть большой.
    return len(text) < 10000 if text else True

def get_parse_debug_screenshot(chat_id: int) -> str:
    debug_path = f"{SESSIONS_DIR}/parse_debug_{chat_id}.png"
    return debug_path if os.path.exists(debug_path) else None

def clear_parse_debug_screenshot(chat_id: int):
    debug_path = f"{SESSIONS_DIR}/parse_debug_{chat_id}.png"
    if os.path.exists(debug_path):
        try:
            os.remove(debug_path)
        except OSError:
            pass

def get_chat_cache_count(chat_id: int) -> int:
    return len(message_cache_by_chat.get(chat_id, set()))

def _filename_from_headers(headers: dict, fallback: str = "") -> str:
    """Extract a filename from Content-Disposition without writing anything to disk."""
    disposition = (headers or {}).get("content-disposition", "") or ""
    match = re.search(r"filename\*\s*=\s*(?:UTF-8''|utf-8'')?([^;]+)", disposition, re.I)
    if match:
        value = match.group(1).strip().strip('"')
        return unquote(value)
    match = re.search(r'filename\s*=\s*"([^"]+)"', disposition, re.I)
    if not match:
        match = re.search(r"filename\s*=\s*([^;]+)", disposition, re.I)
    if match:
        return unquote(match.group(1).strip().strip('"'))
    return fallback

def _normalize_document_filename(filename: str, url: str = "", content_type: str = "") -> str:
    filename = unquote((filename or "").strip())
    filename = filename.replace("\\\\", "_").replace("/", "_")
    filename = re.sub(r"[\r\n\t]+", " ", filename).strip(" .")
    if not filename or filename.lower() in {"document", "document.file", "document.blob"}:
        try:
            candidate = unquote(urlparse(url).path.rsplit("/", 1)[-1])
            if candidate and "." in candidate:
                filename = candidate
        except Exception:
            pass
    if not filename:
        ct = (content_type or "").lower()
        if "pdf" in ct:
            filename = "document.pdf"
        elif "word" in ct:
            filename = "document.docx"
        elif "spreadsheet" in ct or "excel" in ct:
            filename = "document.xlsx"
        else:
            filename = "document.bin"
    return filename[:240]


def _is_html_page_payload(content_type: str, data: bytes) -> bool:
    """Reject web pages returned for links that were mistaken for file attachments."""
    mime_type = (content_type or "").split(";", 1)[0].strip().lower()
    if mime_type in {"text/html", "application/xhtml+xml"}:
        return True
    sample = bytes(data[:1024]).lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    return bool(re.match(rb"(?:<!doctype\s+html\b|<html\b|<head\b|<body\b)", sample))


def _invalid_document_payload_reason(content_type: str, filename: str, data: bytes) -> str:
    """Reject login/error responses masquerading as downloadable MAX files."""
    mime_type = (content_type or "").split(";", 1)[0].strip().lower()
    suffix = os.path.splitext(str(filename or ""))[1].lower()
    sample = bytes(data[:8192]).lstrip(b"\xef\xbb\xbf \t\r\n")

    if _is_html_page_payload(mime_type, data):
        return "html-response"

    signature_by_suffix = {
        ".pdf": (b"%PDF-",),
        ".docx": (b"PK\x03\x04", b"PK\x05\x06"),
        ".xlsx": (b"PK\x03\x04", b"PK\x05\x06"),
        ".pptx": (b"PK\x03\x04", b"PK\x05\x06"),
        ".odt": (b"PK\x03\x04", b"PK\x05\x06"),
        ".ods": (b"PK\x03\x04", b"PK\x05\x06"),
        ".odp": (b"PK\x03\x04", b"PK\x05\x06"),
        ".zip": (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"),
        ".rar": (b"Rar!\x1a\x07",),
        ".doc": (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",),
        ".xls": (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",),
        ".ppt": (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",),
    }
    expected = signature_by_suffix.get(suffix)
    if expected and not any(bytes(data).startswith(signature) for signature in expected):
        return f"signature-mismatch:{suffix}"
    if suffix == ".pdf" and b"%%EOF" not in bytes(data[-2048:]):
        return "truncated-pdf"
    if suffix in {".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".zip"}:
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                archive.infolist()
        except (OSError, zipfile.BadZipFile, zipfile.LargeZipFile):
            return f"invalid-zip-container:{suffix}"

    mime_signatures = (
        ("application/pdf", (b"%PDF-",)),
        ("application/x-pdf", (b"%PDF-",)),
        ("application/zip", (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")),
        ("application/vnd.openxmlformats-officedocument.", (b"PK\x03\x04", b"PK\x05\x06")),
    )
    for mime_prefix, signatures in mime_signatures:
        if mime_type.startswith(mime_prefix) and not any(
            bytes(data).startswith(signature) for signature in signatures
        ):
            return f"mime-signature-mismatch:{mime_prefix.rstrip('.')}"

    if mime_type in {"application/json", "text/json"} or sample.startswith((b"{", b"[")):
        try:
            payload = json.loads(sample.decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = None
        if isinstance(payload, dict):
            error_keys = {"error", "errors", "exception", "detail"}
            has_error_key = bool(error_keys.intersection(str(key).lower() for key in payload))
            status = str(payload.get("status", "")).lower()
            success = payload.get("success")
            if has_error_key or status in {"error", "failed", "failure"} or success is False:
                return "json-error-response"
            if mime_type in {"application/json", "text/json"} and suffix != ".json":
                return "unexpected-json-response"
        elif mime_type in {"application/json", "text/json"} and suffix != ".json":
            return "unexpected-json-response"

    text_suffixes = {".txt", ".rtf", ".csv", ".json", ".xml"}
    text = sample.decode("utf-8", errors="ignore").strip().lower()
    error_text = re.search(
        r"\b(?:unauthorized|forbidden|access denied|not found|file not found|download failed|invalid token|ошибка|не найдено|доступ запрещ[её]н)\b",
        text,
    )
    if error_text and suffix not in text_suffixes:
        if mime_type.startswith("text/"):
            return "text-error-response"
        printable = sum(char.isprintable() or char.isspace() for char in text)
        if text and printable / len(text) > 0.9:
            return "text-error-response"

    return ""


def _media_filename(filename: str, url: str, content_type: str, data: bytes, media_type: str) -> str:
    """Keep downloaded voice/video files recognizable to Telegram's media endpoints."""
    name = _normalize_document_filename(filename, url, content_type)
    suffix = os.path.splitext(name)[1].lower()
    if media_type == "image":
        valid_image_suffixes = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".avif", ".svg"}
        if suffix not in valid_image_suffixes:
            mime_type = (content_type or "").split(";", 1)[0].strip().lower()
            path_suffix = os.path.splitext(urlparse(url).path)[1].lower()
            signature_suffix = ""
            if data.startswith(b"\xff\xd8\xff"):
                signature_suffix = ".jpg"
            elif data.startswith(b"\x89PNG\r\n\x1a\n"):
                signature_suffix = ".png"
            elif data.startswith((b"GIF87a", b"GIF89a")):
                signature_suffix = ".gif"
            elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
                signature_suffix = ".webp"
            elif data.startswith(b"BM"):
                signature_suffix = ".bmp"
            elif data.lstrip().startswith(b"<svg") or (
                data.lstrip().startswith(b"<?xml") and b"<svg" in data[:512].lower()
            ):
                signature_suffix = ".svg"
            elif len(data) >= 12 and data[4:8] == b"ftyp" and b"avif" in data[8:32]:
                signature_suffix = ".avif"
            suffix_by_type = {
                "image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png",
                "image/gif": ".gif", "image/webp": ".webp", "image/bmp": ".bmp",
                "image/avif": ".avif", "image/svg+xml": ".svg",
            }
            detected = signature_suffix or suffix_by_type.get(mime_type) or path_suffix
            if detected not in valid_image_suffixes:
                detected = ".jpg"
            stem = os.path.splitext(name)[0]
            if not stem or stem.casefold() in {"document", "file", "image", "photo"}:
                stem = "photo"
            name = stem + detected
        return name[:240]
    valid_suffixes = {
        "voice": {".ogg", ".oga", ".opus", ".mp3", ".m4a", ".wav"},
        "audio": {".ogg", ".oga", ".opus", ".mp3", ".m4a", ".wav"},
        "video": {".mp4", ".m4v", ".mov", ".webm", ".mkv", ".avi", ".mpeg", ".mpg", ".3gp", ".ts", ".m2ts", ".ogv", ".gif", ".webp"},
        "video_note": {".mp4", ".m4v", ".webm"},
        "animation": {".gif", ".mp4", ".m4v"},
    }
    if media_type not in valid_suffixes:
        return name
    stem = os.path.splitext(name)[0]
    if media_type in {"video", "video_note", "animation"} and re.fullmatch(r"\d+", stem):
        name = "video" + suffix
        stem = "video"
    if suffix not in valid_suffixes[media_type]:
        content_type = (content_type or "").lower()
        path_suffix = os.path.splitext(urlparse(url).path)[1].lower()
        signature_suffix = ""
        if data.startswith(b"OggS"):
            signature_suffix = ".ogg"
        elif data.startswith(b"ID3"):
            signature_suffix = ".mp3"
        elif len(data) > 12 and data[4:8] == b"ftyp":
            signature_suffix = ".mp4"
        elif data.startswith(b"\x1a\x45\xdf\xa3"):
            signature_suffix = ".webm"
        elif data.startswith((b"GIF87a", b"GIF89a")):
            signature_suffix = ".gif"
        elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            signature_suffix = ".webp"
        suffix_by_type = {
            "audio/ogg": ".ogg", "application/ogg": ".ogg", "audio/opus": ".opus",
            "audio/mpeg": ".mp3", "audio/mp3": ".mp3", "audio/mp4": ".m4a",
            "audio/wav": ".wav", "audio/x-wav": ".wav", "video/mp4": ".mp4",
            "video/webm": ".webm", "video/quicktime": ".mov", "video/x-matroska": ".mkv",
            "video/x-msvideo": ".avi", "video/mpeg": ".mpeg", "video/3gpp": ".3gp",
            "video/mp2t": ".ts", "video/ogg": ".ogv", "image/gif": ".gif",
            "image/webp": ".webp",
        }
        detected = signature_suffix or suffix_by_type.get(content_type) or path_suffix
        if detected not in valid_suffixes[media_type]:
            detected = (
                ".ogg" if media_type == "voice"
                else ".mp4" if media_type == "video_note"
                else ".bin" if media_type == "video"
                else ".gif"
            )
        name = os.path.splitext(name)[0] + detected
    return name[:240]


def _animated_image_kind(data: bytes) -> str:
    """Return the container name for animated GIF, APNG, or WebP payloads."""
    if data.startswith((b"GIF87a", b"GIF89a")) and data.count(b"\x21\xf9\x04") > 1:
        return "gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP" and b"ANIM" in data and b"ANMF" in data:
        return "webp"
    if data.startswith(b"\x89PNG\r\n\x1a\n") and b"acTL" in data:
        return "apng"
    return ""


def _is_emoji_only_message(text: str, emoji_texts) -> bool:
    """True only when the visible message is made of emoji glyphs and spacing."""
    value = str(text or "")
    emojis = [str(item) for item in (emoji_texts or []) if str(item)]
    if not emojis:
        return False
    for emoji in sorted(set(emojis), key=len, reverse=True):
        value = value.replace(emoji, "")
    value = re.sub(r"[\s\uFE0E\uFE0F\u200D\u20E3\u200B\u2060]", "", value)
    return not value


def _animated_frames_dedupe_hash(frames, media_kind: str) -> str:
    """Build a stable identity from rendered frames, independent of MP4 metadata."""
    signatures = set()
    for frame in frames or []:
        visual = _image_visual_hash(frame)
        if visual:
            signatures.add(f"{float(visual[0]):.3f}:{int(visual[1]):016x}")
    if not signatures:
        return ""
    canonical = "|".join(sorted(signatures))
    return hashlib.sha256(f"max-rendered-{media_kind}:{canonical}".encode("utf-8")).hexdigest()


def _animated_media_dedupe_hash(frames, msg: dict, chat_id: int, media_kind: str) -> str:
    """Build a stable message-level key for an animation across parser cycles."""
    source_id = str(msg.get("source_id") or "").strip()
    if source_id and not msg.get("source_id_is_index"):
        identity = f"post:{int(chat_id)}:{source_id}:{media_kind}"
    else:
        # The captured frame sequence changes with playback timing, so hashing
        # every frame made the same sticker look new on every polling cycle.
        # MAX often exposes a stable asset ID/URL even when its message ID is
        # only a DOM index; use it together with the visible message metadata.
        asset_identity = str(msg.get("_animated_media_identity") or "").strip()
        if not asset_identity:
            source_urls = [
                str(value or "").strip()
                for value in (msg.get("images") or [])
                if str(value or "").strip()
            ]
            if source_urls:
                try:
                    parts = urlparse(source_urls[0])
                    asset_identity = f"{parts.netloc}{parts.path}".casefold()
                except Exception:
                    asset_identity = source_urls[0].split("?", 1)[0].split("#", 1)[0]
        # If MAX gives neither a stable ID nor a source URL, keep the key based
        # on message metadata alone. A changing animation frame must never make
        # an already-forwarded sticker appear new on every cycle.
        identity = "|".join((
            f"chat:{int(chat_id)}",
            f"kind:{media_kind}",
            f"author:{normalize_for_hash(msg.get('name') or '')}",
            f"text:{normalize_for_hash(msg.get('text') or '')}",
            f"date:{normalize_for_hash(msg.get('date') or '')}",
            f"time:{normalize_for_hash(msg.get('time') or '')}",
            f"asset:{normalize_for_hash(asset_identity)}",
        ))
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _prepare_static_emoji_image(media: dict, chat_id: int = 0) -> dict:
    """Use the first rendered frame as a photo when MAX exposes no emoji Unicode."""
    data = media.get("bytes")
    if not isinstance(data, (bytes, bytearray)) or not data:
        return media
    try:
        from PIL import Image
        with Image.open(io.BytesIO(bytes(data))) as source:
            source.seek(0)
            frame = source.convert("RGBA")
            output = io.BytesIO()
            frame.save(output, format="PNG")
            media["bytes"] = output.getvalue()
            media["type"] = "image"
            media["filename"] = "emoji.png"
            media["content_type"] = "image/png"
            return media
    except Exception:
        pass

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg and _media_payload_kind(media) == "video":
        try:
            result = subprocess.run(
                [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-frames:v", "1",
                 "-f", "image2pipe", "-vcodec", "png", "pipe:1"],
                input=bytes(data), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20, check=False,
            )
            if result.returncode == 0 and result.stdout.startswith(b"\x89PNG\r\n\x1a\n"):
                media["bytes"] = result.stdout
                media["type"] = "image"
                media["filename"] = "emoji.png"
                media["content_type"] = "image/png"
                return media
        except Exception as exc:
            debug_logger.warning("MAX_EMOJI_PREVIEW_FAILED chat_id=%s error=%s", chat_id, log_preview(exc, 180))
    media["type"] = "image"
    return media


def _prepare_static_sticker_image(media: dict, chat_id: int = 0) -> dict:
    data = media.get("bytes")
    if not isinstance(data, (bytes, bytearray)) or not data:
        return media
    try:
        from PIL import Image
        original_hash = get_media_hash(data=data)
        with Image.open(io.BytesIO(bytes(data))) as source:
            source.seek(0)
            frame = source.convert("RGBA")
            output = io.BytesIO()
            frame.save(output, format="PNG")
        media["bytes"] = output.getvalue()
        media["type"] = "image"
        media["filename"] = "sticker.png"
        media["content_type"] = "image/png"
        media["hash"] = get_media_hash(data=media["bytes"])
        media["dedupe_hash"] = original_hash
    except Exception as exc:
        debug_logger.warning("MAX_STICKER_CONVERSION_FAILED chat_id=%s error=%s", chat_id, log_preview(exc, 180))
    return media


def _encode_animated_image_frames(data: bytes, ffmpeg: str, chat_id: int = 0) -> bytes | None:
    """Decode animated WebP/APNG frames and encode one cycle as MP4 raw video."""
    try:
        from PIL import Image, ImageSequence

        source = Image.open(io.BytesIO(data))
        if int(getattr(source, "n_frames", 1)) < 2:
            return None
        width, height = source.size
        out_width = max(2, width + width % 2)
        out_height = max(2, height + height % 2)
        fps = 24
        raw_frames = bytearray()
        for index, frame in enumerate(ImageSequence.Iterator(source)):
            if index >= 900:
                raise ValueError("в анимированном WebP больше 900 кадров")
            rgba = frame.convert("RGBA")
            if rgba.size != (width, height):
                rgba = rgba.resize((width, height), Image.Resampling.LANCZOS)
            rgb = Image.new("RGB", (out_width, out_height), (0, 0, 0))
            rgb.paste(rgba, (0, 0), rgba.getchannel("A"))
            duration_ms = max(10, int(frame.info.get("duration") or source.info.get("duration") or 100))
            repeats = max(1, round(duration_ms * fps / 1000))
            frame_bytes = rgb.tobytes()
            raw_frames.extend(frame_bytes * repeats)
        if not raw_frames:
            return None
        command = [
            ffmpeg, "-hide_banner", "-loglevel", "error",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{out_width}x{out_height}",
            "-r", str(fps), "-i", "pipe:0", "-map", "0:v:0", "-an",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-movflags", "frag_keyframe+empty_moov+default_base_moof",
            "-f", "mp4", "pipe:1",
        ]
        converted = subprocess.run(
            command, input=bytes(raw_frames), stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=45, check=False,
        )
        if converted.returncode == 0 and converted.stdout and b"ftyp" in converted.stdout[:64]:
            return converted.stdout
        detail = converted.stderr.decode("utf-8", "replace")[-300:]
        print(f"[{chat_id}] ⚠️ Не удалось собрать MP4 из кадров анимации: {detail}")
    except Exception as exc:
        print(f"[{chat_id}] ⚠️ Не удалось прочитать кадры анимации: {exc}")
    return None


def _media_payload_kind(media: dict) -> str:
    """Classify downloaded bytes by payload, independent of a stale DOM label."""
    data = media.get("bytes")
    if not isinstance(data, (bytes, bytearray)):
        return ""
    data = bytes(data)
    content_type = str(media.get("content_type") or "").lower().split(";", 1)[0].strip()
    if (content_type.startswith("video/") and not content_type.startswith("video/ogg")) or data[4:8] == b"ftyp" or data.startswith(b"\x1aE\xdf\xa3"):
        return "video"
    if content_type.startswith("audio/") or data.startswith((b"OggS", b"ID3", b"fLaC")):
        return "audio"
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        return "audio"
    return ""


def _media_satisfies_hint(media: dict, msg: dict) -> bool:
    """A voice/circle hint is valid only when the bytes match the expected stream."""
    if msg.get("video_note_hint"):
        return _media_payload_kind(media) == "video"
    if msg.get("voice_hint"):
        return _media_payload_kind(media) == "audio"
    return True


_MEDIA_DURATION_CACHE = {}


def _probe_media_duration(data: bytes) -> float | None:
    """Read a media duration from memory so adjacent lazy voice responses can be matched."""
    if not data:
        return None
    media_hash = get_media_hash(data=data)
    if media_hash in _MEDIA_DURATION_CACHE:
        return _MEDIA_DURATION_CACHE[media_hash]
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        try:
            import imageio_ffmpeg
            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            ffmpeg = None
    duration = None
    if data.startswith(b"OggS"):
        try:
            offset = 0
            last_granule = 0
            while True:
                page_start = data.find(b"OggS", offset)
                if page_start < 0 or page_start + 27 > len(data):
                    break
                segment_count = data[page_start + 26]
                lace_start = page_start + 27
                lace_end = lace_start + segment_count
                if lace_end > len(data):
                    break
                page_size = sum(data[lace_start:lace_end])
                granule = int.from_bytes(data[page_start + 6:page_start + 14], "little")
                if granule < 0xFFFFFFFFFFFFFFFF:
                    last_granule = max(last_granule, granule)
                offset = lace_end + page_size
                if offset <= page_start or offset >= len(data):
                    break
            opus_head = data.find(b"OpusHead")
            if last_granule and opus_head >= 0 and opus_head + 12 <= len(data):
                pre_skip = int.from_bytes(data[opus_head + 10:opus_head + 12], "little")
                duration = max(0.0, (last_granule - pre_skip) / 48000.0)
        except Exception:
            duration = None
    if ffmpeg:
        try:
            if duration is not None:
                _MEDIA_DURATION_CACHE[media_hash] = duration
                return duration
            result = subprocess.run(
                [ffmpeg, "-hide_banner", "-i", "pipe:0", "-f", "null", "-"],
                input=bytes(data), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=12, check=False,
            )
            text = result.stderr.decode("utf-8", "replace")
            match = re.search(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)", text)
            if match:
                duration = int(match.group(1))*3600 + int(match.group(2))*60 + float(match.group(3))
        except Exception:
            duration = None
    _MEDIA_DURATION_CACHE[media_hash] = duration
    return duration


def _install_max_media_response_cache(page, chat_id: int) -> None:
    """Capture audio/video responses during history warmup, before lazy cards are clicked."""
    page._max_media_response_cache = []
    page._max_media_claimed_responses = set()
    page._max_media_response_cache_bytes = 0

    def on_response(resp):
        try:
            content_type = str(resp.headers.get("content-type") or "").lower()
            if not any(kind in content_type for kind in ("audio/", "video/", "octet-stream", "binary")):
                return
            if _declared_media_size(resp.headers) > 25 * 1024 * 1024:
                return
            if page._max_media_response_cache_bytes >= 24 * 1024 * 1024:
                return
            url = str(resp.url or "")
            parsed_url = urlparse(url)
            path = (parsed_url.netloc + parsed_url.path)[:180]
            # Ignore MAX's bundled call/ringtone sounds; only message media belongs here.
            if "/_app/immutable/assets/" in parsed_url.path:
                return
            body = resp.body()
            if (
                not body or len(body) <= 300
                or len(body) > min(25 * 1024 * 1024, 24 * 1024 * 1024 - page._max_media_response_cache_bytes)
            ):
                return
            media_kind = _media_payload_kind({"bytes": body, "content_type": content_type})
            if media_kind not in ("audio", "video"):
                return
            entry = {
                "url": url,
                "path": path,
                "bytes": body,
                "type": media_kind,
                "content_type": content_type,
                "content_range": str(resp.headers.get("content-range") or ""),
                "response_order": len(page._max_media_response_cache),
                "hash": get_media_hash(data=body),
            }
            page._max_media_response_cache.append(entry)
            page._max_media_response_cache_bytes += len(body)
            debug_logger.info(
                "MAX_MEDIA_PRELOAD_CAPTURED chat_id=%s order=%s type=%s endpoint=%s content_type=%s bytes=%s content_range=%s",
                chat_id, entry["response_order"], media_kind, path, content_type,
                len(body), entry["content_range"] or "<none>"
            )
        except Exception:
            pass

    page._max_media_response_listener = on_response
    page.on("response", on_response)


def _take_preloaded_media(page, msg: dict, expected_type: str, chat_id: int) -> list[dict]:
    """Use a matching lazy-loaded MAX response when its card has no DOM URL."""
    wanted = "audio" if expected_type == "voice" else "video"
    claimed = getattr(page, "_max_media_claimed_responses", set())
    responses = getattr(page, "_max_media_response_cache", [])
    wanted_duration = float(msg.get("media_duration_seconds") or 0)
    candidates = []
    oversized_candidate = None
    for entry in responses:
        order = entry.get("response_order")
        if order in claimed or entry.get("type") != wanted:
            continue
        path = str(entry.get("path") or "").lower()
        if expected_type == "video_note":
            if not any(marker in path for marker in ("videomsg", "video-message", "video_note", "video-note")):
                continue
        elif expected_type == "voice":
            if "/audio" not in path and "audio" not in path:
                continue
        data = bytes(entry.get("bytes") or b"")
        content_range = str(entry.get("content_range") or "")
        range_match = re.search(r"bytes\s+\d+-\d+/(\d+)", content_range, re.I)
        if expected_type == "video_note" and range_match and int(range_match.group(1)) > len(data):
            expected_size = int(range_match.group(1))
            if expected_size > MAX_MEDIA_DOWNLOAD_BYTES:
                oversized_candidate = _media_size_limit_marker(
                    chat_id, entry.get("url", ""), expected_type, expected_size
                )
                continue
            try:
                full = page.context.request.get(
                    entry["url"], headers={"Referer": "https://web.max.ru/"},
                    timeout=60_000, fail_on_status_code=False,
                )
                declared_size = _declared_media_size(full.headers) if full.ok else 0
                if declared_size > MAX_MEDIA_DOWNLOAD_BYTES:
                    try:
                        full.dispose()
                    except Exception:
                        pass
                    oversized_candidate = _media_size_limit_marker(
                        chat_id, entry.get("url", ""), expected_type, declared_size
                    )
                    continue
                full_data = full.body() if full.ok else b""
                try:
                    full.dispose()
                except Exception:
                    pass
                if len(full_data) > MAX_MEDIA_DOWNLOAD_BYTES:
                    oversized_candidate = _media_size_limit_marker(
                        chat_id, entry.get("url", ""), expected_type, len(full_data)
                    )
                    continue
            except Exception as exc:
                debug_logger.warning(
                    "MAX_MEDIA_PRELOAD_RANGE_FAILED chat_id=%s source_id=%s response_order=%s error=%s",
                    chat_id, msg.get("source_id") or msg.get("idx"), order, log_preview(exc, 180),
                )
                continue
            if len(full_data) < expected_size:
                debug_logger.warning(
                    "MAX_MEDIA_PRELOAD_INCOMPLETE_RANGE chat_id=%s source_id=%s response_order=%s expected_bytes=%s actual_bytes=%s",
                    chat_id, msg.get("source_id") or msg.get("idx"), order,
                    expected_size, len(full_data),
                )
                continue
            data = full_data
            content_range = "full-response"
            debug_logger.info(
                "MAX_MEDIA_PRELOAD_RANGE_COMPLETED chat_id=%s source_id=%s response_order=%s bytes=%s",
                chat_id, msg.get("source_id") or msg.get("idx"), order, len(data),
            )
        actual_duration = _probe_media_duration(data) if wanted_duration else None
        difference = abs(actual_duration - wanted_duration) if actual_duration is not None else float("inf")
        candidates.append((difference, order, entry, data, actual_duration, content_range))

    if not candidates:
        return [oversized_candidate] if oversized_candidate else []
    # Nearby MAX cards may prefetch more than one audio stream at once. Match the
    # duration displayed on this exact card before falling back to response order.
    candidates.sort(key=lambda item: (item[0], item[1]))
    difference, order, entry, data, actual_duration, content_range = candidates[0]
    if difference != float("inf") and difference > max(1.25, wanted_duration * 0.75):
        debug_logger.warning(
            "MAX_MEDIA_PRELOAD_DURATION_MISMATCH chat_id=%s source_id=%s expected_type=%s wanted_seconds=%.2f candidate_seconds=%.2f",
            chat_id, msg.get("source_id") or msg.get("idx"), expected_type,
            wanted_duration, actual_duration,
        )
        return []
    range_match = re.search(r"bytes\s+\d+-\d+/(\d+)", content_range, re.I)
    if range_match and int(range_match.group(1)) > len(data):
        try:
            full = page.context.request.get(
                entry["url"], headers={"Referer": "https://web.max.ru/"},
                timeout=60_000, fail_on_status_code=False,
            )
            full_data = full.body() if full.ok else b""
            if len(full_data) >= int(range_match.group(1)):
                data = full_data
                content_range = "full-response"
        except Exception:
            pass
    if not _media_satisfies_hint({"bytes": data, "content_type": entry.get("content_type")}, msg):
        return []
    claimed.add(order)
    page._max_media_claimed_responses = claimed
    suffix = ".ogg" if wanted == "audio" and "ogg" in entry.get("content_type", "") else ".mp4" if wanted == "video" and "mp4" in entry.get("content_type", "") else ".bin"
    media = {
        "url": entry.get("url") or "",
        "bytes": data,
        "type": expected_type,
        "filename": ("voice" if wanted == "audio" else "video_note") + suffix,
        "content_type": entry.get("content_type") or "",
        "hash": get_media_hash(data=data),
    }
    debug_logger.info(
        "MAX_MEDIA_PRELOAD_USED chat_id=%s source_id=%s expected=%s response_order=%s bytes=%s content_type=%s duration_seconds=%s content_range=%s",
        chat_id, msg.get("source_id") or msg.get("idx"), expected_type,
        order, len(data), media["content_type"] or "<none>", actual_duration, content_range or "<none>"
    )
    return [media]


def _claim_preloaded_media(page, media_files: list[dict]) -> None:
    claimed = getattr(page, "_max_media_claimed_responses", set())
    hashes = {m.get("hash") or get_media_hash(data=m.get("bytes") or b"") for m in media_files}
    for entry in getattr(page, "_max_media_response_cache", []):
        if entry.get("hash") in hashes:
            claimed.add(entry.get("response_order"))
    page._max_media_claimed_responses = claimed


def _capture_video_canvas(page, msg: dict, chat_id: int = 0) -> list[dict]:
    """Record MAX's canvas-rendered circular video through visible browser frames."""
    try:
        card = _strict_message_card_locator(page, msg)
        if not card.count():
            return []
        canvas = card.locator("canvas.videoCanvas").first
        if not canvas.count():
            return []
        info = card.evaluate("""card=>{
            const c=card.querySelector('canvas.videoCanvas');
            const t=(card.querySelector('.videoMessage .time')?.textContent||'').trim();
            const m=t.match(/^(\\d{1,2}):(\\d{2})$/);
            return {width:c?.width||0,height:c?.height||0,durationMs:m?Math.max(500,(Number(m[1])*60+Number(m[2]))*1000):1000};
        }""")
        fps = 15
        wanted_duration = float(msg.get("media_duration_seconds") or 0)
        duration_ms = round(wanted_duration * 1000) if wanted_duration > 0 else int(info.get("durationMs") or 1000)
        duration_ms = max(1000, min(10000, duration_ms))
        frame_count = max(15, min(150, round((duration_ms / 1000) * fps)))
        frames = []
        for _ in range(frame_count):
            frames.append(canvas.screenshot(type="png", animations="allow", timeout=4000))
            page.wait_for_timeout(round(1000 / fps))

        distinct_visuals = []
        for frame in frames:
            visual = _image_visual_hash(frame)
            if visual and not any(_same_visual_image(visual, previous) for previous in distinct_visuals):
                distinct_visuals.append(visual)
        if len(distinct_visuals) < 2:
            debug_logger.warning(
                "MAX_CANVAS_VIDEO_CAPTURE_REJECTED chat_id=%s source_id=%s reason=static_frame frames=%s distinct=%s duration_ms=%s",
                chat_id, msg.get("source_id") or msg.get("idx"), len(frames), len(distinct_visuals), duration_ms
            )
            return []

        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            try:
                import imageio_ffmpeg
                ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
            except Exception:
                ffmpeg = None
        if not ffmpeg:
            raise RuntimeError("ffmpeg отсутствует; кадры MAX есть, но MP4 собрать нечем")
        command = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "image2pipe",
            "-vcodec", "png", "-framerate", str(fps), "-i", "pipe:0", "-an",
            "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-c:v", "libx264",
            "-pix_fmt", "yuv420p", "-movflags", "frag_keyframe+empty_moov+default_base_moof",
            "-f", "mp4", "pipe:1",
        ]
        converted = subprocess.run(
            command, input=b"".join(frames), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=60, check=False,
        )
        data = converted.stdout
        if converted.returncode == 0 and len(data) > 500 and b"ftyp" in data[:64]:
            media = {
                "url": "canvas-recording:max-video-note",
                "bytes": data,
                "type": "video_note",
                "filename": "video_note.mp4",
                "content_type": "video/mp4",
                "hash": get_media_hash(data=data),
            }
            debug_logger.info(
                "MAX_CANVAS_VIDEO_CAPTURED chat_id=%s source_id=%s bytes=%s duration_ms=%s frames=%s fps=%s size=%sx%s content_type=%s",
                chat_id, msg.get("source_id") or msg.get("idx"), len(data), duration_ms,
                len(frames), fps, info.get("width"), info.get("height"), media["content_type"]
            )
            return [media]
        detail = converted.stderr.decode("utf-8", "replace")[-300:]
        debug_logger.warning(
            "MAX_CANVAS_VIDEO_CAPTURE_EMPTY chat_id=%s source_id=%s detail=%s",
            chat_id, msg.get("source_id") or msg.get("idx"), log_preview(detail or f"bytes={len(data)}", 160)
        )
    except Exception as exc:
        debug_logger.warning(
            "MAX_CANVAS_VIDEO_CAPTURE_EMPTY chat_id=%s source_id=%s detail=%s",
            chat_id, msg.get("source_id") or msg.get("idx"), log_preview(exc, 160)
        )
    return []


def _capture_animated_sticker(page, msg: dict, chat_id: int = 0, media_kind: str = "sticker") -> list[dict]:
    """Record a rendered sticker/custom emoji when MAX hides its source animation."""
    try:
        card = _strict_message_card_locator(page, msg)
        if card.count() == 0:
            return []
        if media_kind == "emoji":
            selector = 'video,canvas,img,svg,[style*="background-image" i],[class*="emoji" i],[class*="animated" i],[data-animated-emoji],[data-custom-emoji],[data-emoji-id],[data-emoji-name]'
        else:
            selector = 'video,canvas,img,svg,[style*="background-image" i],[class*="sticker" i],[data-sticker],[data-testid*="sticker" i],[aria-label*="sticker" i],[aria-label*="стикер" i]'
        nodes = card.locator(selector)
        candidates = nodes.evaluate_all("""nodes => nodes.map((el,index) => {
            const r=el.getBoundingClientRect();
            const meta=[];
            for(let n=el,d=0;n&&d<5;n=n.parentElement,d++) {
                meta.push(n.className||'',n.getAttribute?.('data-testid')||'',n.getAttribute?.('data-sticker')||'',
                    n.getAttribute?.('aria-label')||'',n.getAttribute?.('alt')||'',n.getAttribute?.('data-type')||'',
                    n.hasAttribute?.('data-animated-emoji')?'data-animated-emoji':'',
                    n.hasAttribute?.('data-custom-emoji')?'data-custom-emoji':'',
                    n.hasAttribute?.('data-emoji-id')?'data-emoji-id':'',
                    n.hasAttribute?.('data-emoji-name')?'data-emoji-name':'');
            }
            const text=meta.join(' ').toLowerCase();
            const tag=String(el.tagName||'').toLowerCase();
            const sticker=/sticker|стикер/.test(text);
            const hasEmojiGlyph=value=>Array.from(String(value||'')).some(char=>{
                const cp=char.codePointAt(0);
                return (cp>=0x1F000&&cp<=0x1FAFF)||(cp>=0x2600&&cp<=0x27BF)||
                    (cp>=0x2194&&cp<=0x21FF)||(cp>=0x2300&&cp<=0x23FF)||
                    cp===0x00A9||cp===0x00AE||cp===0x203C||cp===0x2049||cp===0x2122||cp===0x2139||
                    cp===0x24C2||cp===0x3030||cp===0x303D||cp===0x3297||cp===0x3299;
            });
            const emoji=/(?:^|[ _:-])emoji(?:[ _:-]|$)|animated.?emoji|custom.?emoji|эмодзи|emoticon|smiley/.test(text) || hasEmojiGlyph(text);
            let duration=tag==='video' && Number.isFinite(el.duration) ? el.duration : 0;
            let animated=['video','canvas'].includes(tag) || /animated|lottie|data-custom-emoji|data-emoji-id/.test(text);
            try {
                const style=getComputedStyle(el);
                const cssDurations=String(style.animationDuration||'').split(',').map(value=>{
                    const n=parseFloat(value)||0;
                    return value.includes('ms') ? n/1000 : n;
                });
                const cssDuration=Math.max(0,...cssDurations);
                if(!duration) duration=cssDuration;
                if(cssDuration>0 && style.animationName!=='none') animated=true;
            } catch(e) {}
            const src=String(el.currentSrc||el.src||el.getAttribute?.('src')||'');
            if(/\\.(?:gif|webp)(?:[?#]|$)/i.test(src)) animated=true;
            if(emoji && (/^blob:/i.test(src) || /^data:image\/(?:gif|webp)/i.test(src))) animated=true;
            if(tag==='svg' && el.querySelector?.('animate,animateTransform,set')) animated=true;
            let stableId='';
            for(let n=el,d=0;n&&d<6&&!stableId;d++,n=n.parentElement) {
                stableId=n.getAttribute?.('data-sticker-id')||n.getAttribute?.('data-emoji-id')||
                    n.getAttribute?.('data-custom-emoji-id')||n.getAttribute?.('data-document-id')||
                    n.getAttribute?.('data-file-id')||'';
            }
            if(!stableId && src && !/^blob:/i.test(src)) {
                try { const u=new URL(src,location.href); stableId=`${u.host}${u.pathname}`; }
                catch(e) { stableId=src.split(/[?#]/)[0]; }
            }
            return {index,tag,meta:text,width:r.width||0,height:r.height||0,duration,animated,sticker,emoji,stableId};
        })""")
        valid = [
            item for item in (candidates or [])
            if (
                bool(item.get("emoji")) and not bool(item.get("sticker"))
                if media_kind == "emoji" else bool(item.get("sticker"))
            )
            and float(item.get("width") or 0) >= 20
            and float(item.get("height") or 0) >= 20
        ]
        valid = [item for item in valid if item.get("animated")]
        if not valid:
            return []
        valid.sort(key=lambda item: (
            0 if item.get("animated") else 1,
            -(float(item.get("width") or 0) * float(item.get("height") or 0)),
            0 if item.get("tag") in {"video", "canvas", "img", "svg"} else 1,
        ))
        chosen = valid[0]
        msg["_animated_media_identity"] = str(chosen.get("stableId") or "").strip()
        sticker = nodes.nth(int(chosen["index"]))
        try:
            sticker.scroll_into_view_if_needed(timeout=1500)
        except Exception:
            pass
        try:
            sticker.evaluate("""el => {
                if(String(el.tagName||'').toLowerCase()==='video') {
                    el.muted=true;
                    const p=el.play(); if(p && p.catch) p.catch(()=>{});
                }
            }""")
        except Exception:
            pass

        fps = 15
        duration = float(chosen.get("duration") or 0) or float(msg.get("media_duration_seconds") or 0) or 3.0
        duration = min(4.0, max(2.0, duration))
        frame_count = max(12, min(120, round(duration * fps)))
        frames = []
        distinct = []
        for index in range(frame_count):
            frame = sticker.screenshot(type="png", animations="allow", timeout=5000)
            if not frame:
                return []
            frames.append(frame)
            visual = _image_visual_hash(frame)
            if visual and not any(_same_visual_image(visual, previous) for previous in distinct):
                distinct.append(visual)
            elif visual is None and frame != (frames[-2] if len(frames) > 1 else None):
                distinct.append((index,))
            if index + 1 < frame_count:
                page.wait_for_timeout(round(1000 / fps))
        if len(distinct) < 2:
            return []

        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            try:
                import imageio_ffmpeg
                ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
            except Exception:
                ffmpeg = None
        if not ffmpeg:
            debug_logger.warning("MAX_ANIMATED_MEDIA_CAPTURE_FAILED chat_id=%s kind=%s reason=ffmpeg_missing", chat_id, media_kind)
            return []
        try:
            from PIL import Image
            with Image.open(io.BytesIO(frames[0])) as image:
                side = max(image.size)
        except Exception:
            side = max(int(chosen.get("width") or 0), int(chosen.get("height") or 0), 2)
        side = min(512, max(2, side + side % 2))
        command = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "image2pipe",
            "-vcodec", "png", "-framerate", str(fps), "-i", "pipe:0", "-an",
            "-vf", f"scale={side}:{side}:force_original_aspect_ratio=decrease,pad={side}:{side}:(ow-iw)/2:(oh-ih)/2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-movflags", "frag_keyframe+empty_moov+default_base_moof", "-f", "mp4", "pipe:1",
        ]
        converted = subprocess.run(
            command, input=b"".join(frames), stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=60, check=False,
        )
        data = converted.stdout
        if converted.returncode != 0 or len(data) <= 500 or b"ftyp" not in data[:64]:
            debug_logger.warning(
                "MAX_ANIMATED_MEDIA_CAPTURE_FAILED chat_id=%s kind=%s source_id=%s detail=%s",
                chat_id, media_kind, msg.get("source_id") or msg.get("idx"),
                log_preview(converted.stderr.decode("utf-8", "replace")[-240:], 160),
            )
            return []
        media = {
            "url": f"{media_kind}-recording:max-rendered",
            "bytes": data,
            "type": "video",
            "filename": f"animated_{media_kind}.mp4",
            "content_type": "video/mp4",
            "hash": get_media_hash(data=data),
            "dedupe_hash": _animated_media_dedupe_hash(frames, msg, chat_id, media_kind),
        }
        debug_logger.info(
            "MAX_ANIMATED_MEDIA_CAPTURED chat_id=%s kind=%s source_id=%s bytes=%s duration_seconds=%.2f frames=%s size=%sx%s",
            chat_id, media_kind, msg.get("source_id") or msg.get("idx"), len(data), duration,
            len(frames), side, side,
        )
        return [media]
    except Exception as exc:
        debug_logger.warning(
            "MAX_ANIMATED_MEDIA_CAPTURE_FAILED chat_id=%s kind=%s source_id=%s error=%s",
            chat_id, media_kind, msg.get("source_id") or msg.get("idx"), log_preview(exc, 180),
        )
        return []


def _record_animated_image_as_video(media: dict, chat_id: int = 0) -> dict:
    """Convert animated sticker image payloads into an MP4 Telegram can play as video."""
    if media.get("type") not in {"image", "sticker"}:
        return media
    data = media.get("bytes")
    if not isinstance(data, (bytes, bytearray)):
        return media
    kind = _animated_image_kind(bytes(data))
    if not kind:
        return media
    original_animation_hash = get_media_hash(data=data)

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        try:
            import imageio_ffmpeg
            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            ffmpeg = None
    if not ffmpeg:
        if kind == "gif":
            media["type"] = "animation"
            media["filename"] = "animated_sticker.gif"
        else:
            print(f"[{chat_id}] ⚠️ Для преобразования анимированного WebP в MP4 нужен ffmpeg")
        return media

    if kind in {"webp", "apng"}:
        output = _encode_animated_image_frames(bytes(data), ffmpeg, chat_id=chat_id)
        if output:
            media["bytes"] = output
            media["type"] = "video"
            media["filename"] = "animated_sticker.mp4"
            media["content_type"] = "video/mp4"
            media["hash"] = get_media_hash(data=output)
            media["dedupe_hash"] = original_animation_hash
        return media

    command = [ffmpeg, "-hide_banner", "-loglevel", "error"]
    if kind == "gif":
        command.extend(["-ignore_loop", "1"])
    command.extend([
        "-f", kind, "-i", "pipe:0", "-map", "0:v:0", "-an",
        "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-movflags", "frag_keyframe+empty_moov+default_base_moof",
        "-f", "mp4", "pipe:1",
    ])
    try:
        converted = subprocess.run(
            command,
            input=bytes(data),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=45,
            check=False,
        )
        output = converted.stdout
        if converted.returncode == 0 and output and b"ftyp" in output[:64]:
            media["bytes"] = output
            media["type"] = "video"
            media["filename"] = "animated_sticker.mp4"
            media["content_type"] = "video/mp4"
            media["hash"] = get_media_hash(data=output)
            media["dedupe_hash"] = original_animation_hash
        else:
            detail = converted.stderr.decode("utf-8", "replace")[-500:]
            print(f"[{chat_id}] ⚠️ Не удалось записать анимированный стикер в MP4: {detail}")
            if kind == "gif":
                media["type"] = "animation"
                media["filename"] = "animated_sticker.gif"
    except Exception as exc:
        print(f"[{chat_id}] ⚠️ Ошибка преобразования анимированного стикера: {exc}")
        if kind == "gif":
            media["type"] = "animation"
            media["filename"] = "animated_sticker.gif"
    return media


def _prepare_video_note_for_telegram(media: dict, chat_id: int = 0) -> dict:
    """Telegram video notes need a square MP4; normalize MAX's source accordingly."""
    if media.get("type") != "video_note":
        return media
    data = media.get("bytes")
    if not isinstance(data, (bytes, bytearray)):
        return media
    media.setdefault("dedupe_hash", get_media_hash(data=data))
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        try:
            import imageio_ffmpeg
            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            ffmpeg = None
    if not ffmpeg:
        if len(data) > 12 and data[4:8] == b"ftyp":
            media["filename"] = "video_note.mp4"
            media["content_type"] = "video/mp4"
            return media
        media["type"] = "video"
        media["filename"] = _media_filename("video_note.bin", media.get("url", ""), media.get("content_type", ""), bytes(data), "video")
        print(f"[{chat_id}] ⚠️ Для кружка MAX без MP4 нужен ffmpeg; отправляю исходное видео")
        return media
    command = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
        "-map", "0:v:0", "-map", "0:a?",
        "-vf", "scale=640:640:force_original_aspect_ratio=decrease,pad=640:640:(ow-iw)/2:(oh-ih)/2,setsar=1",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "frag_keyframe+empty_moov+default_base_moof",
        "-f", "mp4", "pipe:1",
    ]
    try:
        converted = subprocess.run(
            command, input=bytes(data), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=60, check=False,
        )
        output = converted.stdout
        if converted.returncode == 0 and output and b"ftyp" in output[:64]:
            media["bytes"] = output
            media["filename"] = "video_note.mp4"
            media["content_type"] = "video/mp4"
            media["hash"] = get_media_hash(data=output)
        else:
            media["type"] = "video"
            media["filename"] = _media_filename("video_note.bin", media.get("url", ""), media.get("content_type", ""), bytes(data), "video")
            detail = converted.stderr.decode("utf-8", "replace")[-500:]
            print(f"[{chat_id}] ⚠️ Не удалось подготовить MP4-кружок: {detail}")
    except Exception as exc:
        media["type"] = "video"
        media["filename"] = _media_filename("video_note.bin", media.get("url", ""), media.get("content_type", ""), bytes(data), "video")
        print(f"[{chat_id}] ⚠️ Ошибка подготовки MP4-кружка: {exc}")
    return media

def _strict_message_card_locator(page, msg: dict):
    """Return only the exact DOM card tagged while parsing this message.

    Media fallbacks must never guess a neighboring .item: MAX virtualizes the
    feed and content-based matching can resolve the wrong message.
    """
    dom_id = str(msg.get("dom_id") or "").strip()
    if dom_id:
        loc = page.locator(f'[data-max-parser-message-id="{dom_id}"]').first
        try:
            if loc.count() > 0:
                return loc
        except Exception:
            pass
    for key in ("data_message_id", "mid", "data_id"):
        value = str(msg.get(key) or "").strip()
        if not value:
            continue
        safe = value.replace("\\", "\\\\").replace('"', '\\"')
        loc = page.locator(
            f'.item[data-message-id="{safe}"],.item[data-mid="{safe}"],.item[data-id="{safe}"]'
        ).first
        try:
            if loc.count() > 0:
                return loc
        except Exception:
            pass
    # Never fall back to a positional index here. MAX virtualizes and recycles
    # message rows; after scrolling, the same index can refer to another post.
    # An unconfirmed card means we must skip its media, not guess.
    return page.locator('[data-max-parser-message-id="__max_parser_not_found__"]').first


def _message_card_locator(page, msg: dict):
    """Find a MAX .item for a parsed message, with stable fallbacks.

    MAX virtualizes the message list, so the custom parser attribute may disappear
    when the list is recycled.  Keep several local identifiers and fall back to
    data-index / original DOM index instead of giving up on the media.
    """
    candidates = []
    dom_id = str(msg.get("dom_id") or "").strip()
    if dom_id:
        candidates.append(page.locator(f'[data-max-parser-message-id="{dom_id}"]').first)

    # data-index is much more stable in MAX than our temporary parser attribute.
    source_id = str(msg.get("source_id") or "").strip()
    if source_id and bool(msg.get("source_id_is_index")):
        safe = source_id.replace("\\", "\\\\").replace('"', '\\"')
        candidates.append(page.locator(f'.item[data-index="{safe}"]').first)

    for key in ("data_message_id", "message_id", "mid", "data_id"):
        value = str(msg.get(key) or "").strip()
        if value:
            safe = value.replace("\\", "\\\\").replace('"', '\\"')
            candidates.append(page.locator(
                f'.item[data-message-id="{safe}"],.item[data-mid="{safe}"],.item[data-id="{safe}"]'
            ).first)

    for loc in candidates:
        try:
            if loc.count() > 0:
                return loc
        except Exception:
            continue

    # В виртуализированном списке data-index может меняться. Ищем карточку
    # по содержимому конкретного сообщения, чтобы media fallback не попал
    # в соседний .item.
    try:
        text_hint = " ".join(str(msg.get("text") or "").split()).strip().lower()
        name_hint = " ".join(str(msg.get("name") or "").split()).strip().lower()
        time_hint = " ".join(str(msg.get("time") or "").split()).strip().lower()
        items = page.locator(".item")
        matched = items.evaluate_all(
            r"""(els, q) => {
                const clean = s => String(s||'').replace(/\s+/g,' ').trim().toLowerCase();
                for (let i=0;i<els.length;i++) {
                    const row = els[i];
                    const all = clean(row.innerText);
                    const time = clean((row.querySelector('.meta .text,.meta time,time')||{}).textContent);
                    const name = clean((row.querySelector('.bubbleContent .header .name .text,.bubbleContent .header .name,.header .name')||{}).textContent);
                    const textOk = !q.text || all.includes(q.text);
                    const timeOk = !q.time || all.includes(q.time) || time===q.time;
                    const nameOk = !q.name || !name || name.includes(q.name) || all.includes(q.name);
                    if (textOk && timeOk && nameOk) return i;
                }
                return -1;
            }""",
            {"text": text_hint, "name": name_hint, "time": time_hint},
        )
        if isinstance(matched, int) and matched >= 0:
            return items.nth(matched)
    except Exception:
        pass

    # Никогда не возвращаем произвольную .item: это могло отправить медиа
    # соседнего сообщения.
    return page.locator('[data-max-parser-message-id="__max_parser_not_found__"]').first


def _download_document_to_memory(page, context, url: str, filename: str = "", chat_id: int = 0, media_type: str = "document") -> dict | None:
    """
    Downloads a MAX attachment directly into RAM.
    - blob: URLs are read inside the authenticated MAX page via fetch + FileReader.
    - http(s): URLs are fetched through browser_context.request, which shares the
      browser context's cookie storage with the logged-in MAX session.
    - No project/download file is created.
    """
    if not url:
        return None
    try:
        parsed_url = urlparse(url)
        parsed_host = (parsed_url.hostname or "").lower()
        if parsed_host.startswith("www."):
            parsed_host = parsed_host[4:]
        if (
            media_type == "document"
            and parsed_host == "cloud.mail.ru"
            and parsed_url.path.startswith("/public/")
        ):
            print(f"[{chat_id}] ℹ️ Ссылка на папку Облака Mail остаётся ссылкой, а не файлом")
            return None
        if url.startswith("data:"):
            header, encoded = url.split(",", 1)
            if len(encoded) > (MAX_MEDIA_DOWNLOAD_BYTES * 4 // 3 + 8):
                return _media_size_limit_marker(chat_id, url, media_type, len(encoded) * 3 // 4)
            file_bytes = base64.b64decode(encoded)
            content_type = header[5:].split(";", 1)[0] if header.startswith("data:") else ""
            final_name = _normalize_document_filename(filename, url, content_type)
        elif url.startswith("blob:"):
            data_url = page.evaluate(
                r"""
                async ({url, maxBytes}) => {
                    const response = await fetch(url, { credentials: 'include' });
                    if (!response.ok) {
                        throw new Error(`HTTP ${response.status}`);
                    }
                    const blob = await response.blob();
                    if (blob.size > maxBytes) return {oversizedSize: blob.size};
                    return await new Promise((resolve, reject) => {
                        const reader = new FileReader();
                        reader.onload = () => resolve(reader.result);
                        reader.onerror = () => reject(reader.error || new Error('FileReader failed'));
                        reader.readAsDataURL(blob);
                    });
                }
                """,
                {"url": url, "maxBytes": MAX_MEDIA_DOWNLOAD_BYTES},
            )
            if isinstance(data_url, dict) and data_url.get("oversizedSize"):
                return _media_size_limit_marker(chat_id, url, media_type, data_url["oversizedSize"])
            if not data_url or "," not in data_url:
                raise RuntimeError("blob вернул пустые данные")
            meta, encoded = data_url.split(",", 1)
            file_bytes = base64.b64decode(encoded)
            content_type = meta[5:].split(";", 1)[0] if meta.startswith("data:") else ""
            final_name = _normalize_document_filename(filename, url, content_type)
        elif url.startswith(("http://", "https://")):
            response = context.request.get(url, timeout=60_000, fail_on_status_code=False)
            if not response.ok:
                raise RuntimeError(f"HTTP {response.status}: {response.status_text}")
            headers = response.headers
            declared_size = _declared_media_size(headers)
            if declared_size > MAX_MEDIA_DOWNLOAD_BYTES:
                try:
                    response.dispose()
                except Exception:
                    pass
                return _media_size_limit_marker(chat_id, url, media_type, declared_size)
            content_type = headers.get("content-type", "")
            status = int(response.status)
            file_bytes = response.body()
            content_range = str(headers.get("content-range") or "")
            try:
                response.dispose()
            except Exception:
                pass
            if status == 206:
                range_match = re.fullmatch(r"bytes\s+(\d+)-(\d+)/(\d+)", content_range.strip(), re.I)
                if not range_match:
                    raise RuntimeError("MAX вернул частичный файл без корректного Content-Range")
                start, end, total = (int(value) for value in range_match.groups())
                if start != 0 or end < start or total <= end:
                    raise RuntimeError("MAX вернул неполный фрагмент документа")
                if total > MAX_MEDIA_DOWNLOAD_BYTES:
                    return _media_size_limit_marker(chat_id, url, media_type, total)
                if len(file_bytes) != end - start + 1:
                    raise RuntimeError("Размер фрагмента документа не совпал с Content-Range")
                assembled = bytearray(file_bytes)
                next_start = end + 1
                chunk_size = 4 * 1024 * 1024
                while next_start < total:
                    next_end = min(total - 1, next_start + chunk_size - 1)
                    ranged = context.request.get(
                        url,
                        headers={"Range": f"bytes={next_start}-{next_end}"},
                        timeout=60_000,
                        fail_on_status_code=False,
                    )
                    try:
                        ranged_bytes = ranged.body() if ranged.ok else b""
                        ranged_status = int(ranged.status)
                        ranged_headers = ranged.headers
                    finally:
                        try:
                            ranged.dispose()
                        except Exception:
                            pass
                    if ranged_status == 200 and len(ranged_bytes) == total:
                        assembled = bytearray(ranged_bytes)
                        next_start = total
                        break
                    ranged_match = re.fullmatch(
                        r"bytes\s+(\d+)-(\d+)/(\d+)",
                        str(ranged_headers.get("content-range") or "").strip(), re.I,
                    )
                    if ranged_status != 206 or not ranged_match:
                        raise RuntimeError("MAX не отдал оставшуюся часть документа")
                    ranged_start, ranged_end, ranged_total = (int(value) for value in ranged_match.groups())
                    if (
                        ranged_start != next_start or ranged_total != total
                        or ranged_end < ranged_start
                        or ranged_end > next_end
                        or len(ranged_bytes) != ranged_end - ranged_start + 1
                    ):
                        raise RuntimeError("Части документа пришли с пропуском или неверным размером")
                    assembled.extend(ranged_bytes)
                    next_start = ranged_end + 1
                if len(assembled) != total:
                    raise RuntimeError("Документ загружен не полностью")
                file_bytes = bytes(assembled)
            else:
                content_length = int(headers.get("content-length") or 0)
                if content_length and len(file_bytes) < content_length:
                    raise RuntimeError("Документ загружен не полностью: Content-Length не совпал")
            if len(file_bytes) > MAX_MEDIA_DOWNLOAD_BYTES:
                return _media_size_limit_marker(chat_id, url, media_type, len(file_bytes))
            header_name = _filename_from_headers(headers, filename)
            final_name = _normalize_document_filename(header_name, url, content_type)
        else:
            print(f"[{chat_id}] ⚠️ Неизвестный URL документа: {url[:120]}")
            return None
        if not file_bytes:
            raise RuntimeError("получен пустой файл")
        if len(file_bytes) > MAX_MEDIA_DOWNLOAD_BYTES:
            return _media_size_limit_marker(chat_id, url, media_type, len(file_bytes))
        if media_type == "document" and _is_html_page_payload(content_type, file_bytes):
            host = urlparse(url).hostname or "веб-страница"
            print(f"[{chat_id}] ℹ️ Пропускаю ссылку на веб-страницу вместо файла: {host}")
            return None
        if media_type == "document":
            invalid_reason = _invalid_document_payload_reason(
                content_type, final_name, file_bytes
            )
            if invalid_reason:
                debug_logger.warning(
                    "MAX_DOCUMENT_PAYLOAD_REJECTED chat_id=%s filename=%s bytes=%s mime=%s reason=%s",
                    chat_id, os.path.basename(final_name)[:120], len(file_bytes),
                    (content_type or "<none>")[:100], invalid_reason,
                )
                return None
        if media_type in {"voice", "audio", "video", "video_note", "animation"}:
            final_name = _media_filename(final_name, url, content_type, file_bytes, media_type)
        return {
            "url": url,
            "bytes": file_bytes,
            "type": media_type,
            "filename": final_name,
            "content_type": content_type,
        }
    except Exception as e:
        print(f"[{chat_id}] ❌ Не удалось получить документ в память: {e}")
        return None

def _download_document_from_message_card(page, context, msg: dict, chat_id: int = 0, media_type: str = "document") -> dict | None:
    """Find the visible MAX file card and obtain its attachment without saving it to disk."""
    dom_id = (msg.get("dom_id") or "").strip()
    if not dom_id:
        return None
    filename_hint = ""
    text = msg.get("text", "") or ""
    m = re.search(
        r'([^<>:"/\\|?*]{1,220}\.(?:pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|txt|rtf|odt|ods|odp))' ,
        text,
        re.I,
    )
    if m:
        filename_hint = m.group(1).strip()
        filename_hint = re.sub(
            r"^(?:PDF|DOCX?|XLSX?|PPTX?|ZIP|RAR|TXT|RTF|ODT|ODS|ODP)\s+",
            "",
            filename_hint,
            flags=re.I,
        ).strip()
    attempted_download_urls = set()

    def download_url_once(url, suggested_filename=""):
        url = str(url or "").strip()
        if not url or url in attempted_download_urls:
            return None
        attempted_download_urls.add(url)
        return _download_document_to_memory(
            page=page,
            context=context,
            url=url,
            filename=filename_hint or suggested_filename or msg.get("download_click_filename", ""),
            chat_id=chat_id,
            media_type=media_type,
        )

    try:
        click_id = (msg.get("download_click_id") or "").strip()
        specific_control_attempted = False
        if click_id:
            candidate = page.locator(f'[data-max-parser-download-id="{click_id}"]').first
            if candidate.count() > 0:
                specific_control_attempted = True
                control_meta = candidate.evaluate(
                    """el => ({
                        label: el.getAttribute('aria-label') || '',
                        title: el.getAttribute('title') || '',
                        text: el.innerText || el.textContent || '',
                        className: typeof el.className === 'string' ? el.className : ''
                    })"""
                )
                control_label = " ".join(str(value or "") for value in control_meta.values())
                if re.search(r"cancel|отменить|отмена|stop", control_label, re.I):
                    print(f"[{chat_id}] ℹ️ Пропускаю кнопку отмены загрузки вместо скачивания")
                else:
                    try:
                        # MAX may place a video/player overlay above the download
                        # control. This is the exact control found for this message,
                        # so force the click and keep the wait bounded.
                        with page.expect_download(timeout=3500) as download_info:
                            candidate.click(timeout=1200, force=True)
                        download = download_info.value
                        download_url = download.url
                        suggested = download.suggested_filename or filename_hint or "document.pdf"
                        if download_url:
                            media = download_url_once(download_url, suggested)
                            if media and media.get("oversized"):
                                return media
                            if media and media.get("bytes"):
                                return media
                    except Exception as e:
                        print(f"[{chat_id}] ℹ️ Не удалось получить download event от кнопки: {e}")
                try:
                    attrs = candidate.evaluate(
                        """el => ({
                            href: el.getAttribute('href') || '',
                            url: el.getAttribute('data-url') || el.getAttribute('data-href') ||
                                el.getAttribute('data-download-url') || el.getAttribute('data-file-url') ||
                                el.getAttribute('data-src') || el.getAttribute('data-link') || ''
                        })"""
                    )
                    for url in [attrs.get('href', ''), attrs.get('url', '')]:
                        if url:
                            media = download_url_once(url)
                            if media and media.get("oversized"):
                                return media
                            if media and media.get("bytes"):
                                return media
                except Exception:
                    pass
        card = _message_card_locator(page, msg)
        if card.count() == 0:
            return None
        is_rich_media = media_type in {"voice", "audio", "video", "video_note", "animation"}
        # If the message already exposed its own download control, don't scan
        # unrelated buttons in the card. A video surface can intercept those
        # clicks and turn one failed attachment into many long retries.
        if not specific_control_attempted and not is_rich_media:
            download_candidates = card.locator(
                'a[download], [data-testid*="download" i], '
                '[aria-label*="скачать" i], [aria-label*="download" i], '
                '[title*="скачать" i], [title*="download" i], '
                '[class*="download" i]'
            )
            candidate_count = min(download_candidates.count(), 3)
            for i in range(candidate_count - 1, -1, -1):
                candidate = download_candidates.nth(i)
                try:
                    if not candidate.is_visible(timeout=250):
                        continue
                    candidate_meta = candidate.evaluate(
                        """el => ({
                            label: el.getAttribute('aria-label') || '',
                            title: el.getAttribute('title') || '',
                            text: el.innerText || el.textContent || '',
                            className: typeof el.className === 'string' ? el.className : ''
                        })"""
                    )
                    candidate_label = " ".join(str(value or "") for value in candidate_meta.values())
                    if re.search(r"cancel|отменить|отмена|stop", candidate_label, re.I):
                        continue
                except Exception:
                    continue
                try:
                    with page.expect_download(timeout=3000) as download_info:
                        candidate.click(timeout=1000, force=True)
                    download = download_info.value
                    download_url = download.url
                    suggested = download.suggested_filename or filename_hint or "document.pdf"
                    if download_url:
                        media = download_url_once(download_url, suggested)
                        if media and media.get("oversized"):
                            return media
                        if media and media.get("bytes"):
                            return media
                except Exception as e:
                    print(f"[{chat_id}] ℹ️ Клик по кнопке скачивания не дал download event: {e}")
        candidates = card.locator(
            '[href], [src], [data-url], [data-href], [data-download-url], '
            '[data-file-url], [data-src], [data-link]'
        )
        values = candidates.evaluate_all(
            """
            els => els.map(el => ({
                url: el.getAttribute('href') || el.getAttribute('data-url') ||
                    el.getAttribute('data-href') || el.getAttribute('data-download-url') ||
                    el.getAttribute('data-file-url') || el.getAttribute('data-src') ||
                    el.getAttribute('data-link') || el.src || '',
                download: el.getAttribute('download') || '',
                text: el.innerText || el.textContent || ''
            })).filter(x => x.url)
            """
        )
        for item in values:
            url = (item.get("url") or "").strip()
            hint = " ".join([filename_hint, item.get("download", ""), item.get("text", "")]).strip()
            if not re.search(r"\.(?:pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|txt|rtf|odt|ods|odp)(?:[?#]|$)", hint, re.I) and not re.search(
                r"скачать|download|pdf|document|file|attachment", hint, re.I
            ):
                continue
            media = download_url_once(
                url, item.get("download", "") or item.get("text", "")
            )
            if media and media.get("oversized"):
                return media
            if media and media.get("bytes"):
                return media
        if not specific_control_attempted and not is_rich_media:
            try:
                with page.expect_download(timeout=3000) as download_info:
                    card.click(timeout=1000, force=True)
                download = download_info.value
                download_url = download.url
                suggested = download.suggested_filename or filename_hint or "document.pdf"
                if download_url:
                    return download_url_once(download_url, suggested)
            except Exception as e:
                print(f"[{chat_id}] ℹ️ Карточка файла не дала download event: {e}")
    except Exception as e:
        print(f"[{chat_id}] ❌ Ошибка поиска карточки документа: {e}")
    return None

# Inspect only a visible overlay opened by the selected message's image.
# A gallery embedded in the chat is not a photo viewer.
_MAX_PHOTO_VIEWER_SNAPSHOT_JS = r"""(mark) => {
    const visible = el => {
        const r=el.getBoundingClientRect(), s=getComputedStyle(el);
        return r.width>0 && r.height>0 && r.bottom>0 && r.right>0 &&
            r.top<innerHeight && r.left<innerWidth && s.display!=='none' &&
            s.visibility!=='hidden' && Number(s.opacity||1)>0;
    };
    const roots=[...document.querySelectorAll(
        '[role="dialog"],[aria-modal="true"],[class*="lightbox" i],'+
        '[class*="viewer" i],[class*="gallery" i],[class*="modal" i],[class*="overlay" i],'+
        '[class*="photo-preview" i],[class*="image-preview" i],[class*="media-preview" i],'+
        '[data-testid*="viewer" i],[data-testid*="lightbox" i],[data-testid*="gallery" i]'
    )].filter(el=>{
        if(!visible(el) || !el.querySelector('img,canvas,video'))return false;
        const r=el.getBoundingClientRect(), s=getComputedStyle(el);
        const modal=el.getAttribute('aria-modal')==='true' || el.getAttribute('role')==='dialog';
        const fixed=s.position==='fixed' || (el.parentElement && getComputedStyle(el.parentElement).position==='fixed');
        const large=r.width>=Math.min(300,innerWidth*.7) && r.height>=Math.min(250,innerHeight*.6);
        return large && (modal || fixed || (!el.closest('.item') &&
            r.width>=innerWidth*.55 && r.height>=innerHeight*.55));
    }).map(el=>{
        const r=el.getBoundingClientRect();
        const modal=el.getAttribute('aria-modal')==='true' || el.getAttribute('role')==='dialog';
        return {el,score:(modal?1e9:0)+r.width*r.height};
    }).sort((a,b)=>b.score-a.score);
    if(mark)document.querySelectorAll('[data-max-parser-active-photo-viewer]')
        .forEach(el=>el.removeAttribute('data-max-parser-active-photo-viewer'));
    if(!roots.length)return {found:false,urls:[],pixels:0};
    const root=roots[0].el;
    if(mark)root.setAttribute('data-max-parser-active-photo-viewer','1');
    const images=[...root.querySelectorAll('img')].filter(el=>visible(el)&&el.naturalWidth&&el.naturalHeight)
        .map(img=>{
            const r=img.getBoundingClientRect();
            let active=false;
            for(let el=img;el&&el!==root;el=el.parentElement){
                const cls=String(el.className||'');
                if(el.getAttribute('aria-current')==='true'||el.getAttribute('aria-selected')==='true'||
                    el.getAttribute('data-active')==='true'||/(^|[\s_-])(active|current|selected)([\s_-]|$)/i.test(cls))active=true;
            }
            const urls=[];
            const add=value=>{
                value=String(value||'').trim();
                if(!/^(https?:|blob:|\/\/|\/)/i.test(value))return;
                try{value=new URL(value,location.href).href;}catch(e){return;}
                if(!urls.includes(value))urls.push(value);
            };
            const attrs=['data-original','data-original-src','data-full-size','data-full-src',
                'data-download-url','data-file-url','data-attachment-url','data-content-url',
                'data-photo-url','data-image-url','data-src','data-lazy-src'];
            for(const attr of attrs)add(img.getAttribute(attr));
            add(img.currentSrc);add(img.getAttribute('src'));
            for(const entry of String(img.getAttribute('srcset')||img.getAttribute('data-srcset')||'').split(','))
                add(entry.trim().split(/\s+/)[0]);
            for(let el=img.parentElement,depth=0;el&&el!==root&&depth<6;el=el.parentElement,depth++){
                if(el.querySelectorAll('img').length!==1)break;
                for(const attr of attrs)add(el.getAttribute(attr));
            }
            return {urls,active,area:r.width*r.height,pixels:img.naturalWidth*img.naturalHeight};
        }).sort((a,b)=>Number(b.active)-Number(a.active)||b.area-a.area);
    if(!images.length)return {found:true,urls:[],pixels:0};
    // A viewer can also contain a strip of thumbnails. Use the active or
    // largest displayed image; never pick a different gallery slide by size.
    const first=images[0];
    const ambiguous=images.length>1 && images[1].active===first.active &&
        Math.abs(images[1].area-first.area)<100;
    return {found:true,urls:ambiguous?[]:first.urls.slice(0,20),pixels:ambiguous?0:first.pixels};
}"""


def _open_exact_photo_viewer_candidate_urls(
    page, msg: dict, target_url: str, chat_id: int = 0
) -> tuple[list[str], bool, list]:
    """Open the exact card and capture image responses made while its viewer loads."""
    clicked = False
    responses = []
    listener = None
    try:
        card = _strict_message_card_locator(page, msg)
        if card.count() == 0:
            return [], False, []
        # MAX recycles DOM rows while scrolling. Verify any stable row IDs
        # before clicking, even if the temporary parser tag is still present.
        expected_ids = {
            attr: str(msg.get(key) or "").strip()
            for key, attr in (("data_message_id", "data-message-id"), ("mid", "data-mid"), ("data_id", "data-id"))
            if str(msg.get(key) or "").strip()
        }
        if expected_ids:
            actual_ids = card.evaluate(
                "(el, attrs) => Object.fromEntries(attrs.map(attr => [attr, el.getAttribute(attr) || '']))",
                list(expected_ids),
            )
            if any(actual_ids.get(attr) != value for attr, value in expected_ids.items()):
                return [], False, []
        original_url_text = str(page.url or "")
        original_url = urlparse(original_url_text)
        if page.evaluate(_MAX_PHOTO_VIEWER_SNAPSHOT_JS, False).get("found"):
            return [], False, []
        card.scroll_into_view_if_needed(timeout=1500)
        matches = card.locator("img").evaluate_all(
            r"""(images,target)=>{
                const normalize=v=>{if(!v)return '';try{return new URL(v,location.href).href;}catch(e){return '';}};
                return images.map((img,index)=>{
                    const urls=new Set([img.currentSrc,img.getAttribute('src')].map(normalize).filter(Boolean));
                    const attrs=['data-original','data-original-src','data-full-size','data-full-src',
                        'data-download-url','data-file-url','data-attachment-url','data-content-url',
                        'data-photo-url','data-image-url','data-src','data-lazy-src'];
                    for(const attr of attrs)urls.add(normalize(img.getAttribute(attr)));
                    for(let node=img.parentElement,depth=0;node&&depth<4;node=node.parentElement,depth++){
                        if(node.querySelectorAll('img').length!==1)break;
                        for(const attr of attrs)urls.add(normalize(node.getAttribute(attr)));
                    }
                    const anchor=img.closest('a[href]');if(anchor)urls.add(normalize(anchor.getAttribute('href')));
                    for(const entry of String(img.getAttribute('srcset')||img.getAttribute('data-srcset')||'').split(','))
                        urls.add(normalize(entry.trim().split(/\s+/)[0]));
                    return {index,matched:!!target&&urls.has(normalize(target))};
                });
            }""", target_url,
        )
        matches = [item for item in matches if item.get("matched")]
        if len(matches) != 1:
            return [], False, []

        def capture(response):
            try:
                content_type = str(response.headers.get("content-type") or "").lower()
                size = _declared_media_size(response.headers)
                is_image = content_type.startswith("image/") and not content_type.startswith("image/svg")
                is_binary_fetch = (content_type.startswith("application/octet-stream")
                                   and response.request.resource_type in {"fetch", "xhr"})
                if (len(responses) < 32 and response.ok and (is_image or is_binary_fetch)
                        and size <= MAX_MEDIA_DOWNLOAD_BYTES):
                    responses.append(response)
            except Exception:
                pass

        listener = capture
        page.on("response", listener)
        image = card.locator("img").nth(int(matches[0]["index"]))
        image.scroll_into_view_if_needed(timeout=1000)
        clicked = True
        image.click(timeout=2000)
        urls, last, stable, viewer_seen = [], None, 0, False
        # The preview often appears first; MAX loads the full image afterwards.
        # Wait for the full-size image or the bounded timeout before selecting.
        for _ in range(25):
            page.wait_for_timeout(200)
            snapshot = page.evaluate(_MAX_PHOTO_VIEWER_SNAPSHOT_JS, True)
            current = urlparse(str(page.url or ""))
            if (current.scheme, current.netloc, current.path, current.query, current.fragment) != (
                    original_url.scheme, original_url.netloc, original_url.path,
                    original_url.query, original_url.fragment):
                raise RuntimeError("MAX changed chat route after opening the image")
            viewer_seen = viewer_seen or bool(snapshot.get("found"))
            for url in snapshot.get("urls") or []:
                if url not in urls:
                    urls.append(url)
            state = (tuple(snapshot.get("urls") or []), snapshot.get("pixels") or 0)
            stable = stable + 1 if state == last else 0
            last = state
            if snapshot.get("found") and state[1] >= 1024 * 768 and stable >= 3:
                break
            if not viewer_seen and _ >= 9:
                break
        # Even an unrecognized viewer may be open. The caller must close it
        # before moving to the next message.
        return urls[:32], clicked, responses
    except Exception as exc:
        debug_logger.info(
            "MAX_SCOPED_PHOTO_VIEWER_UNAVAILABLE chat_id=%s source_id=%s error_type=%s",
            chat_id, msg.get("source_id") or msg.get("idx") or "?", type(exc).__name__,
        )
        if clicked:
            current = urlparse(str(page.url or ""))
            if current != original_url:
                # A photo link may navigate instead of opening a viewer.
                # Never continue parsing on an unverified chat route.
                try:
                    page.goto(original_url_text, wait_until="domcontentloaded", timeout=15000)
                    if urlparse(str(page.url or "")) != original_url:
                        raise RuntimeError("chat route was not restored")
                except Exception as restore_error:
                    raise RuntimeError("MAX_PHOTO_VIEWER_CHAT_CHANGED") from restore_error
                # Navigating rebuilds the DOM, so the remaining row tags are
                # no longer trustworthy. Start a fresh scan next cycle.
                raise RuntimeError("MAX_PHOTO_VIEWER_CHAT_CHANGED") from exc
            else:
                try:
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(100)
                except Exception:
                    pass
        return [], False, []
    finally:
        if listener is not None:
            try:
                page.remove_listener("response", listener)
            except Exception:
                pass


def _close_max_photo_viewer(page):
    """Close only the viewer opened for the selected photo."""
    try:
        page.keyboard.press("Escape")
        page.wait_for_timeout(150)
        if not page.evaluate(_MAX_PHOTO_VIEWER_SNAPSHOT_JS, True).get("found"):
            return
        controls = page.locator(
            '[data-max-parser-active-photo-viewer] button, '
            '[data-max-parser-active-photo-viewer] [role="button"]'
        )
        matches = controls.evaluate_all(r"""buttons => buttons.map((el,index) => {
            const r=el.getBoundingClientRect(), s=getComputedStyle(el);
            const label=[el.getAttribute('aria-label'),el.title,el.getAttribute('data-testid')].filter(Boolean).join(' ');
            return {index,ok:r.width>0&&r.height>0&&s.visibility!=='hidden'&&s.display!=='none'&&
                !el.disabled&&/^(?:close|close (?:photo|viewer|gallery)|закрыть(?: (?:фото|просмотр))?)$/i.test(label.trim())};
        }).filter(x=>x.ok).map(x=>x.index)""")
        if len(matches) == 1:
            controls.nth(matches[0]).click(timeout=1500)
            page.wait_for_timeout(150)
            if not page.evaluate(_MAX_PHOTO_VIEWER_SNAPSHOT_JS, True).get("found"):
                return
    except Exception:
        pass
    raise RuntimeError("MAX_PHOTO_VIEWER_CLOSE_FAILED")


def _photo_viewer_response_media(responses, target_data: bytes, chat_id: int, source_id):
    """Read only responses triggered during this viewer opening and verify pixels."""
    if not target_data:
        return
    total = 0
    for response in responses:
        try:
            headers = response.headers
            size = _declared_media_size(headers)
            if size > MAX_MEDIA_DOWNLOAD_BYTES or total >= 64 * 1024 * 1024:
                continue
            data = response.body()
            total += len(data)
            if (len(data) > MAX_MEDIA_DOWNLOAD_BYTES or total > 64 * 1024 * 1024
                    or not _looks_like_image(data) or not _same_photo_rendition(target_data, data)):
                continue
            yield {
                "bytes": data, "type": "image", "url": str(response.url or ""),
                "hash": get_media_hash(data=data), "content_type": headers.get("content-type", ""),
                "filename": _media_filename("", str(response.url or ""), headers.get("content-type", ""), data, "image"),
            }
        except Exception as exc:
            debug_logger.debug("MAX_PHOTO_VIEWER_RESPONSE_FAILED chat_id=%s source_id=%s error_type=%s",
                               chat_id, source_id, type(exc).__name__)


def _download_open_photo_original(page, target_data: bytes, chat_id: int, source_id) -> dict | None:
    """Use the open viewer's own download button only for a matching image."""
    try:
        # Restrict the action to one visible viewer, never a chat/file button.
        controls = page.locator(
            '[data-max-parser-active-photo-viewer] button, '
            '[data-max-parser-active-photo-viewer] [role="button"], '
            '[data-max-parser-active-photo-viewer] a[download]'
        )
        matches = controls.evaluate_all(r"""buttons => buttons.map((el, index) => {
            const r=el.getBoundingClientRect(), s=getComputedStyle(el);
            const label=[el.getAttribute('aria-label'),el.title,el.getAttribute('data-testid'),el.innerText]
                .filter(Boolean).join(' ');
            return {index, ok:r.width>0&&r.height>0&&s.visibility!=='hidden'&&s.display!=='none'&&
                !el.disabled&&/download|скачать|сохранить оригинал/i.test(label)};
        }).filter(x=>x.ok).map(x=>x.index)""")
        if len(matches) != 1 or not target_data:
            return None
        with page.expect_download(timeout=4000) as pending:
            controls.nth(matches[0]).click(timeout=1500)
        download = pending.value
        path = download.path()
        if not path or os.path.getsize(path) > MAX_MEDIA_DOWNLOAD_BYTES:
            return None
        with open(path, "rb") as source:
            data = source.read(MAX_MEDIA_DOWNLOAD_BYTES + 1)
        if len(data) > MAX_MEDIA_DOWNLOAD_BYTES or not _looks_like_image(data):
            return None
        if not _same_photo_rendition(target_data, data):
            debug_logger.warning("MAX_PHOTO_DOWNLOAD_IDENTITY_MISMATCH chat_id=%s source_id=%s", chat_id, source_id)
            return None
        return {"bytes": data, "type": "image", "hash": get_media_hash(data=data),
                "filename": _media_filename(download.suggested_filename, "", "", data, "image"),
                "content_type": ""}
    except Exception as exc:
        debug_logger.debug("MAX_PHOTO_DOWNLOAD_UNAVAILABLE chat_id=%s source_id=%s error_type=%s",
                           chat_id, source_id, type(exc).__name__)
        return None


def _warmup_captioned_photo_card(page, msg: dict, chat_id: int = 0) -> None:
    """Force only the current captioned-photo card to materialize its image."""
    try:
        card = _strict_message_card_locator(page, msg)
        if card.count() == 0:
            return
        card.scroll_into_view_if_needed(timeout=1500)
        page.wait_for_timeout(300)
        card.evaluate("""card => {
            const attrs = ['data-src','data-original','data-lazy-src','data-image','data-photo',
                'data-image-url','data-photo-url','data-media-url','data-original-src',
                'data-attachment-url','data-content-url'];
            const excluded=[];
            const addExcluded=node=>{
                if(!node)return;
                if(excluded.some(existing=>existing===node||existing.contains(node)))return;
                for(let i=excluded.length-1;i>=0;i--){if(node.contains(excluded[i]))excluded.splice(i,1);}
                excluded.push(node);
            };
            const marker=card.querySelector('.link button.mark');
            if(marker)addExcluded(marker.closest('.link')||marker.parentElement||marker);
            for(const selector of ['[class*="reply" i]','[class*="quoted" i]','[class*="quote" i]','[data-testid*="reply" i]','[data-testid*="quote" i]']){
                try{card.querySelectorAll(selector).forEach(addExcluded);}catch(e){}
            }
            const inReply=node=>excluded.some(block=>block===node||block.contains(node));
            for (const img of card.querySelectorAll('img')) {
                if(inReply(img))continue;
                try {
                    img.loading = 'eager';
                    img.decoding = 'sync';
                    if (!img.currentSrc || /^data:image/i.test(img.currentSrc)) {
                        for (const a of attrs) {
                            const v = img.getAttribute(a) || '';
                            if (/^(https?:|blob:)/i.test(v)) {
                                img.src = v;
                                break;
                            }
                        }
                    }
                } catch(e) {}
            }
            for (const el of card.querySelectorAll('img, [style*="background-image" i], [data-image-url], [data-photo-url], [data-media-url]')) {
                if(inReply(el))continue;
                try { el.scrollIntoView({block:'center', inline:'nearest'}); } catch(e) {}
            }
        }""")
        page.wait_for_timeout(700)
    except Exception as exc:
        print(f"[{chat_id}] ℹ️ Не удалось прогреть фото с caption: {exc}")


def _refresh_emoji_texts(page, msg: dict, chat_id: int = 0) -> list[str]:
    """Refresh Unicode emoji from the exact card after MAX lazy-renders it."""
    try:
        card = _strict_message_card_locator(page, msg)
        if card.count() == 0:
            return []
        try:
            card.scroll_into_view_if_needed(timeout=1200)
            page.wait_for_timeout(350)
        except Exception:
            pass
        values = card.evaluate("""card => {
            const out=[];
            const emojiPoint=cp=>(cp>=0x1F000&&cp<=0x1FAFF)||(cp>=0x2600&&cp<=0x27BF)||(cp>=0x2194&&cp<=0x21FF)||(cp>=0x2300&&cp<=0x23FF)||(cp>=0x2B00&&cp<=0x2BFF)||(cp>=0x1F1E6&&cp<=0x1F1FF)||[0x00A9,0x00AE,0x203C,0x2049,0x2122,0x2139,0x24C2,0x3030,0x303D,0x3297,0x3299].includes(cp);
            const emojiClusters=value=>{
                const chars=Array.from(String(value||'')); const found=[];
                for(let i=0;i<chars.length;){
                    let cp=chars[i].codePointAt(0);
                    if((cp>=0x30&&cp<=0x39)||cp===0x23||cp===0x2A){
                        let j=i+1; if(chars[j]?.codePointAt(0)===0xFE0F)j++;
                        if(chars[j]?.codePointAt(0)===0x20E3){found.push(chars.slice(i,j+1).join(''));i=j+1;continue;}
                    }
                    if(cp>=0x1F1E6&&cp<=0x1F1FF){let cluster=chars[i++];if(chars[i]&&chars[i].codePointAt(0)>=0x1F1E6&&chars[i].codePointAt(0)<=0x1F1FF)cluster+=chars[i++];found.push(cluster);continue;}
                    if(!emojiPoint(cp)){i++;continue;}
                    let cluster=chars[i++];
                    const consumeModifiers=()=>{while(i<chars.length){const next=chars[i].codePointAt(0);if(next===0xFE0E||next===0xFE0F||(next>=0x1F3FB&&next<=0x1F3FF)){cluster+=chars[i++];}else break;}};
                    consumeModifiers();
                    while(i<chars.length&&chars[i].codePointAt(0)===0x200D){cluster+=chars[i++];if(i<chars.length){cluster+=chars[i++];consumeModifiers();}}
                    while(i<chars.length&&chars[i].codePointAt(0)>=0xE0020&&chars[i].codePointAt(0)<=0xE007F)cluster+=chars[i++];
                    found.push(cluster);
                }
                return found;
            };
            const add=(s,nodeSeen)=>{
                s=String(s||'').trim(); if(!s) return;
                for(const x of emojiClusters(s)){if(!nodeSeen.has(x)){nodeSeen.add(x);out.push(x);}}
            };
            const cp=(s,nodeSeen)=>{
                const raw=String(s||'');
                const explicit=raw.match(/(?:U\\+|0x)[0-9a-f]{4,6}/gi)||[];
                const parts=[...explicit.map(p=>p.replace(/^(?:U\\+|0x)/i,'')),...raw.split(/[^0-9a-f]+/i).filter(p=>/^[0-9a-f]{4,6}$/i.test(p)&&/\\d/.test(p))];
                const chars=[]; for(const token of parts){try{if(!/\\d/.test(token))continue;const n=parseInt(token,16);if(n>=0x2000&&n<=0x1FAFF)chars.push(String.fromCodePoint(n));}catch(e){}}
                if(chars.length)add(chars.join(''),nodeSeen);
            };
            const nodes=[card,...Array.from(card.querySelectorAll('*'))];
            for(const el of nodes){
                const nodeSeen=new Set();
                const ancestorMeta=[]; for(let n=el;n&&ancestorMeta.length<20;n=n.parentElement) ancestorMeta.push(n.className||'',n.getAttribute?.('data-type')||'',n.getAttribute?.('data-testid')||'',n.getAttribute?.('aria-label')||'');
                const meta=[...ancestorMeta,el.getAttribute?.('title')||'',el.getAttribute?.('role')||'',el.getAttribute?.('data-name')||'',el.getAttribute?.('data-icon')||'',el.getAttribute?.('data-emoji')||'',el.getAttribute?.('data-emoji-char')||'',el.getAttribute?.('data-emoji-text')||'',el.getAttribute?.('data-animated-emoji')||'',el.getAttribute?.('data-custom-emoji')||'',el.getAttribute?.('data-emoji-id')||'',el.getAttribute?.('data-emoji-name')||''].join(' ').toLowerCase();
                if(/sticker|стикер/.test(meta)) continue;
                if(!/(emoji|эмодзи|animated.?emoji|custom.?emoji|emoticon|smiley)/i.test(meta) && !/^(img|canvas|video)$/i.test(el.tagName||'') && !el.hasAttribute?.('data-custom-emoji') && !el.hasAttribute?.('data-emoji-id') && !el.hasAttribute?.('data-emoji-name')) continue;
                const attrs=['aria-label','alt','title','data-emoji','data-emoji-char','data-emoji-text','data-text','data-character','data-name','data-custom-emoji','data-emoji-name','data-emoji-alias'];
                for(const a of attrs) add(el.getAttribute?.(a),nodeSeen);
                for(const a of ['data-codepoint','data-codepoints','data-unicode','data-emoji-code','data-emoji-codepoint','data-code','data-custom-emoji','data-emoji-id','data-emoji-name']) cp(el.getAttribute?.(a),nodeSeen);
                add(el.textContent,nodeSeen);
                for(const pseudo of ['::before','::after']){
                    try{
                        const pseudoText=String(getComputedStyle(el,pseudo).content||'').replace(/^["']|["']$/g,'');
                        if(pseudoText&&pseudoText!=='none'&&pseudoText!=='normal')add(pseudoText,nodeSeen);
                    }catch(e){}
                }
                try{cp(String(el.outerHTML||''),nodeSeen);}catch(e){}
            }
            return out;
        }""")
        return [str(x) for x in (values or []) if str(x).strip()]
    except Exception as exc:
        print(f"[{chat_id}] ℹ️ Не удалось обновить emoji из карточки: {exc}")
        return []


def _screenshot_card_images(page, msg: dict, chat_id: int = 0) -> list[dict]:
    """Fallback for rendered photo nodes when MAX hides the original URL.
    Sticker images remain allowed; emoji visual nodes are excluded.
    """
    dom_id = str(msg.get("dom_id") or "").strip()
    if not dom_id:
        return []
    out=[]
    try:
        card=_strict_message_card_locator(page, msg)
        if card.count()==0: return []
        try:
            card.scroll_into_view_if_needed(timeout=1500)
            page.wait_for_timeout(250)
        except Exception:
            pass
        imgs=card.locator("img, picture img")
        for i in range(min(imgs.count(),20)):
            img=imgs.nth(i)
            try:
                info=img.evaluate("""el => {
                    const r=el.getBoundingClientRect();
                    const parent=el.parentElement;
                    const attrs={};
                    for(const a of ['alt','aria-label','title','data-type','data-testid','data-emoji','data-emoji-char','data-sticker','data-codepoint','data-codepoints','data-unicode','data-emoji-id','data-custom-emoji','data-animated-emoji','data-smile','data-character']) attrs[a]=el.getAttribute(a)||'';
                    const meta=[el.className||'',attrs['data-testid'],attrs['aria-label'],attrs['alt'],attrs['title'],attrs['data-type'],parent?.className||'',parent?.getAttribute?.('data-testid')||''].join(' ').toLowerCase();
                    return {w:r.width||0,h:r.height||0,nw:el.naturalWidth||0,nh:el.naturalHeight||0,meta,attrs,visible:!!(r.width&&r.height)};
                }""")
            except Exception: continue
            meta=str(info.get('meta') or '')
            attrs=info.get('attrs') or {}
            sticker_marker=bool(re.search(r'sticker|стикер',meta,re.I)) or bool(attrs.get('data-sticker'))
            hint=' '.join(str(v) for v in attrs.values())
            try:
                pictographic=bool(re.search(r'[\u2600-\u27BF\U0001F000-\U0001FAFF]',hint))
            except re.error:
                pictographic=False
            rw=max(float(info.get('w') or 0),float(info.get('nw') or 0)); rh=max(float(info.get('h') or 0),float(info.get('nh') or 0));
            if rw<20 or rh<20: continue
            if re.search(r'avatar|userpic|profile|favicon|spacer|blank',meta,re.I): continue
            if not sticker_marker and (re.search(r'emoji|animated.?emoji|эмодзи|emoticon|smiley',meta,re.I) or pictographic): continue
            if not sticker_marker and max(float(info.get('w') or 0),float(info.get('h') or 0)) <= 48 and not (msg.get('text') or '').strip().replace(' ',''):
                continue
            if not sticker_marker and re.search(r'file|document|attachment|download|pdf|docx?|xlsx?|pptx?|zip|rar',meta,re.I): continue
            try: data=img.screenshot(type='png',animations='disabled',timeout=5000)
            except Exception as exc:
                print(f"[{chat_id}] ℹ️ Screenshot фото #{i} не получен: {exc}"); continue
            if data and len(data)>200:
                out.append({'url':f'screenshot:{dom_id}:{i}','bytes':data,'type':'image','hash':get_media_hash(data=data),'content_type':'image/png','visual_fallback':True})
        try:
            candidates=card.locator("[style*='background-image' i], [data-image-url], [data-photo-url], [data-media-url]")
            for i in range(min(candidates.count(),20)):
                el=candidates.nth(i)
                try:
                    info=el.evaluate("""el=>{
                        const r=el.getBoundingClientRect();
                        const meta=[el.className||'',el.getAttribute('data-testid')||'',el.getAttribute('aria-label')||'',el.getAttribute('alt')||'',el.getAttribute('title')||'',el.getAttribute('data-type')||''].join(' ').toLowerCase();
                        return {w:r.width,h:r.height,meta};
                    }""")
                    meta=str(info.get('meta') or '')
                    if float(info.get('w') or 0)<40 or float(info.get('h') or 0)<40: continue
                    if re.search(r'avatar|userpic|profile|favicon|spacer|blank',meta,re.I): continue
                    if re.search(r'emoji|animated.?emoji|эмодзи',meta,re.I) and not re.search(r'sticker|стикер',meta,re.I): continue
                    data=el.screenshot(type='png',animations='disabled',timeout=5000)
                    if data and len(data)>500:
                        h=get_media_hash(data=data)
                        if not any(x.get('hash')==h for x in out):
                            out.append({'url':f'screenshot-bg:{dom_id}:{i}','bytes':data,'type':'image','hash':h,'content_type':'image/png','visual_fallback':True})
                except Exception:
                    continue
        except Exception:
            pass
        # Третий fallback: lazy-photo может быть дочерним img без URL, но картинка уже
        # реально отрисована. Берём screenshot ближайшего визуального контейнера с img.
        try:
            for i in range(min(imgs.count(), 20)):
                img=imgs.nth(i)
                try:
                    info=img.evaluate("""el=>{
                        const out=[]; let n=el;
                        for(let d=0; d<4 && n; d++, n=n.parentElement){
                            const r=n.getBoundingClientRect();
                            const meta=[n.className||'',n.getAttribute?.('data-testid')||'',n.getAttribute?.('aria-label')||'',n.getAttribute?.('data-type')||''].join(' ').toLowerCase();
                            out.push({w:r.width||0,h:r.height||0,meta});
                        }
                        return out;
                    }""")
                    for depth,inf in enumerate(info or []):
                        w=float(inf.get('w') or 0); h=float(inf.get('h') or 0); meta=str(inf.get('meta') or '')
                        if w<100 or h<80 or re.search(r'avatar|userpic|profile|favicon|emoji|animated.?emoji|эмодзи',meta,re.I):
                            continue
                        parent=img
                        for _ in range(depth):
                            parent=parent.locator("xpath=..")
                        try:
                            data=parent.screenshot(type='png',animations='disabled',timeout=5000)
                        except Exception:
                            continue
                        if data and len(data)>500:
                            hsh=get_media_hash(data=data)
                            if not any(x.get('hash')==hsh for x in out):
                                out.append({'url':f'screenshot-parent:{dom_id}:{i}:{depth}','bytes':data,'type':'image','hash':hsh,'content_type':'image/png','visual_fallback':True})
                            break
                except Exception:
                    continue
        except Exception:
            pass
    except Exception as exc:
        print(f"[{chat_id}] ℹ️ Fallback screenshot gallery: {exc}")
    return out

def _read_media_element_bytes(page, msg: dict, expected_type: str, chat_id: int = 0) -> list[dict]:
    """Read bytes directly from the media element inside this exact MAX card."""
    try:
        card = _strict_message_card_locator(page, msg)
        if card.count() == 0:
            return []
        selector = "video" if expected_type == "video_note" else "audio"
        values = card.locator(selector).evaluate_all("""els => els.map((el,i)=>({
            i,
            src: el.currentSrc || el.src || el.getAttribute('src') || '',
            readyState: el.readyState || 0,
            duration: Number.isFinite(el.duration) ? el.duration : 0
        }))""")
        for item in values[:4]:
            idx = int(item.get("i") or 0)
            el = card.locator(selector).nth(idx)
            try:
                el.scroll_into_view_if_needed(timeout=1000)
            except Exception:
                pass
            try:
                result = el.evaluate("""async el => {
                    const url = el.currentSrc || el.src || el.getAttribute('src') || '';
                    if (!url) return {url:'',bytes:[],contentType:''};
                    try {
                        const r = await fetch(url, {credentials:'include'});
                        if (!r.ok) return {url,bytes:[],contentType:''};
                        const declared = Number(r.headers.get('content-length')||0);
                        const maxBytes = 49283072;
                        if (declared > maxBytes) return {url,bytes:[],contentType:r.headers.get('content-type')||'',oversizedSize:declared};
                        const blob = await r.blob();
                        if (blob.size > maxBytes) return {url,bytes:[],contentType:blob.type||'',oversizedSize:blob.size};
                        const dataUrl = await new Promise((resolve,reject)=>{
                            const reader=new FileReader();
                            reader.onload=()=>resolve(reader.result);
                            reader.onerror=()=>reject(reader.error||new Error('FileReader failed'));
                            reader.readAsDataURL(blob);
                        });
                        return {url,dataUrl,contentType:blob.type||''};
                    } catch(e) {
                        return {url,bytes:[],contentType:''};
                    }
                }""")
            except Exception:
                continue
            if result.get("oversizedSize"):
                return [_media_size_limit_marker(chat_id, result.get("url") or "", expected_type, result["oversizedSize"])]
            data_url = str(result.get("dataUrl") or "")
            data = (
                base64.b64decode(data_url.split(",", 1)[1])
                if "," in data_url else b""
            )
            if len(data) <= 300:
                continue
            ct = str(result.get("contentType") or "").lower()
            ext = ".ogg" if expected_type == "voice" and ("ogg" in ct or "opus" in ct) else (".mp4" if expected_type == "video_note" and ("mp4" in ct or "mpeg" in ct) else (".webm" if "webm" in ct else ".bin"))
            return [{
                "url": str(result.get("url") or ""),
                "bytes": data,
                "type": expected_type,
                "filename": ("voice" + ext if expected_type == "voice" else "video_note" + ext),
                "hash": get_media_hash(data=data),
                "content_type": ct,
            }]
    except Exception as exc:
        print(f"[{chat_id}] ℹ️ Не удалось прочитать {expected_type} из media-element: {exc}")
    return []


def _activate_media_card(page, msg: dict, chat_id: int = 0, wait_after_click_ms: int = 450) -> None:
    """Force MAX to materialize lazy voice/video-note sources."""
    dom_id=str(msg.get('dom_id') or '').strip()
    if not dom_id: return
    try:
        card=_strict_message_card_locator(page, msg)
        if card.count()==0: return
        selectors=[
            "button[aria-label*='видео' i]","[role='button'][aria-label*='видео' i]",
            "button[aria-label*='video' i]","[role='button'][aria-label*='video' i]",
            "button[class*='video' i]","[class*='videoCanvas' i]",
            "[class*='attachAudio' i] button","[class*='attach-audio' i] button",
            "[class*='audio' i] button","[class*='wave' i] button",
            "button[aria-label*='воспроизв' i]","[role='button'][aria-label*='воспроизв' i]",
            "button[aria-label*='слушать' i]","[role='button'][aria-label*='слушать' i]",
            "button[aria-label*='play' i]","[role='button'][aria-label*='play' i]",
            "button[title*='воспроизв' i]","[role='button'][title*='воспроизв' i]",
            "button[title*='слушать' i]","[role='button'][title*='слушать' i]",
            "button[title*='play' i]","[role='button'][title*='play' i]",
            "[data-testid*='play' i]","[class~='play' i]","[class*='playButton' i]",
            'video','audio',
            "[class*='voice-message' i]","[class*='voice' i]",
            "[class*='video-note' i]","[class*='videonote' i]","[class*='круж' i]",
            "[data-testid*='video-note' i]","[data-testid*='voice' i]"
        ]
        for sel in selectors:
            loc=card.locator(sel)
            for i in range(min(loc.count(),8)):
                el=loc.nth(i)
                try:
                    if not el.is_visible(timeout=200): continue
                    el.scroll_into_view_if_needed(timeout=1000)
                    el.click(timeout=1200)
                    page.wait_for_timeout(wait_after_click_ms)
                    return
                except Exception: continue
        # MAX may expose only the 00:01 duration and make the real play button
        # a parent element without a useful aria-label. Click the closest
        # button/role=button inside the SAME already-classified media card.
        try:
            clicked = card.evaluate("""card => {
                const nodes = Array.from(card.querySelectorAll('*'));
                for (const n of nodes) {
                    const t = String(n.textContent || '').trim();
                    if (!/^\d{1,2}:\d{2}$/.test(t)) continue;
                    let p = n;
                    for (let d=0; p && d<5; d++, p=p.parentElement) {
                        if ((p.matches && p.matches('button,[role=\"button\"]')) ||
                            p.getAttribute?.('data-testid')?.toLowerCase().includes('play')) {
                            try { p.click(); return true; } catch(e) {}
                        }
                    }
                }
                return false;
            }""")
            if clicked:
                page.wait_for_timeout(700)
                return
        except Exception:
            pass
    except Exception as exc:
        print(f"[{chat_id}] ℹ️ Не удалось активировать lazy-media: {exc}")

def _capture_media_after_click(page, msg: dict, expected_type: str, chat_id: int = 0) -> list[dict]:
    """Capture a freshly fetched audio/video response triggered by MAX play control."""
    dom_id=str(msg.get('dom_id') or '').strip()
    if not dom_id: return []
    captured=[]
    oversized_captured=[]
    def on_response(resp):
        try:
            ct=str(resp.headers.get('content-type','')).lower()
            url=str(resp.url or '')
            declared_size = _declared_media_size(resp.headers)
            if declared_size > MAX_MEDIA_DOWNLOAD_BYTES:
                if (
                    ct.startswith(("audio/", "video/"))
                    or re.search(r"voice|audio|video|media|attachment|file", url, re.I)
                ):
                    oversized_captured.append((url, declared_size))
                return
            body=resp.body()
            if (
                not body or len(body) <= 300 or len(body) > MAX_MEDIA_DOWNLOAD_BYTES
                or len(captured) >= 4
                or sum(len(item[2]) for item in captured) + len(body) > MAX_MEDIA_DOWNLOAD_BYTES
            ):
                if body and len(body) > MAX_MEDIA_DOWNLOAD_BYTES:
                    oversized_captured.append((url, len(body)))
                return
            parsed_url=urlparse(url)
            path=(parsed_url.netloc + parsed_url.path)[:180]
            head=body[:16].hex()
            if len(captured) < 20 and (
                any(term in ct for term in ('audio','video','octet-stream','json','binary')) or
                re.search(r'voice|audio|video|media|attachment|upload|file|message', path, re.I)
            ):
                debug_logger.info(
                    "MAX_MEDIA_RESPONSE chat_id=%s source_id=%s expected=%s status=%s endpoint=%s content_type=%s bytes=%s head=%s",
                    chat_id, msg.get("source_id") or msg.get("idx"), expected_type,
                    getattr(resp, "status", "?"), path, ct or "<none>", len(body), head
                )
            obvious = ct.startswith('audio/') or ct.startswith('video/') or re.search(
                r'\.(?:ogg|opus|mp3|m4a|aac|wav|webm|mp4|mov|m4v)(?:[?#]|$)', url, re.I
            )
            if not obvious and ('application/octet-stream' in ct or 'binary' in ct or not ct):
                head=body[:64]
                signature = (head.startswith(b'OggS') or head.startswith(b'ID3') or
                             head.startswith(b'RIFF') or b'ftyp' in head[:32] or
                             head.startswith(b'\x1aE\xdf\xa3'))
                hinted = bool(re.search(r'voice|audio|video|media|attachment|upload|file|message', url, re.I))
                # During a click inside an already identified voice/circle card,
                # MAX often serves valid media as an opaque binary URL.
                obvious = signature and (hinted or expected_type in ('voice','video_note'))
            if not obvious:
                return
            kind = "audio" if (ct.startswith("audio/") or body.startswith((b"OggS", b"ID3", b"fLaC")) or (body.startswith(b"RIFF") and body[8:12] == b"WAVE")) else (
                "video" if (ct.startswith("video/") or b"ftyp" in body[:32] or body.startswith(b"\x1aE\xdf\xa3")) else ""
            )
            wanted = "audio" if expected_type == "voice" else "video" if expected_type == "video_note" else ""
            if wanted and kind != wanted:
                debug_logger.warning(
                    "MAX_MEDIA_RESPONSE_KIND_MISMATCH chat_id=%s source_id=%s expected=%s detected=%s content_type=%s bytes=%s head=%s",
                    chat_id, msg.get("source_id") or msg.get("idx"), expected_type,
                    kind or "unknown", ct or "<none>", len(body), head
                )
                return
            captured.append((url,ct,body))
        except Exception:
            pass
    try:
        page.on('response',on_response)
        _activate_media_card(
            page, msg, chat_id=chat_id,
            wait_after_click_ms=40 if expected_type == "video_note" else 450,
        )
        if expected_type == "video_note":
            # Do not screen-record MAX's playback canvas: the result is not the
            # original video note and changes on every parse, defeating dedupe.
            page.wait_for_timeout(200)
            if not captured:
                debug_logger.warning(
                    "MAX_CANVAS_VIDEO_CAPTURE_SKIPPED chat_id=%s source_id=%s reason=original_video_unavailable",
                    chat_id, msg.get("source_id") or msg.get("idx"),
                )
        else:
            page.wait_for_timeout(1600)
    finally:
        try: page.remove_listener('response',on_response)
        except Exception: pass
    out=[]
    seen_hashes=set()
    for url,ct,body in captured[-12:]:
        typ=expected_type if expected_type in ('voice','video_note') else ('voice' if ct.startswith('audio/') else 'video_note' if ct.startswith('video/') else expected_type)
        ext='.ogg' if typ=='voice' and ('ogg' in ct or 'opus' in ct) else ('.mp4' if typ=='video_note' and ('mp4' in ct or 'mpeg' in ct) else ('.webm' if 'webm' in ct else '.bin'))
        h=get_media_hash(data=body)
        if h in seen_hashes: continue
        seen_hashes.add(h)
        out.append({'url':url,'bytes':body,'type':typ,'filename':('voice'+ext if typ=='voice' else 'video_note'+ext),'hash':h,'content_type':ct})
    if expected_type == "voice" and len(out) > 1:
        wanted_duration = float(msg.get("media_duration_seconds") or 0)
        if wanted_duration:
            measured = [(_probe_media_duration(item["bytes"]), item) for item in out]
            known = [(abs(duration-wanted_duration), item, duration) for duration,item in measured if duration is not None]
            if known:
                difference, selected, actual_duration = min(known, key=lambda pair: pair[0])
                if difference <= max(1.25, wanted_duration*0.75):
                    debug_logger.warning(
                        "MAX_MEDIA_CAPTURE_DISAMBIGUATED chat_id=%s source_id=%s candidates=%s wanted_seconds=%.2f selected_seconds=%.2f selected_bytes=%s",
                        chat_id, msg.get("source_id") or msg.get("idx"), len(out),
                        wanted_duration, actual_duration, len(selected.get("bytes") or b"")
                    )
                    out=[selected]
    if out:
        debug_logger.info(
            "MAX_MEDIA_CAPTURED chat_id=%s source_id=%s expected=%s count=%s types=%s sizes=%s content_types=%s",
            chat_id, msg.get("source_id") or msg.get("idx"), expected_type, len(out),
            [item.get("type") for item in out], [len(item.get("bytes") or b"") for item in out],
            [item.get("content_type") or "<none>" for item in out]
        )
    else:
        debug_logger.warning(
            "MAX_MEDIA_CAPTURE_EMPTY chat_id=%s source_id=%s expected=%s",
            chat_id, msg.get("source_id") or msg.get("idx"), expected_type
        )
        if oversized_captured:
            url, size_bytes = oversized_captured[0]
            return [_media_size_limit_marker(chat_id, url, expected_type, size_bytes)]
    return out


def _extract_live_rich_media(page, msg: dict, chat_id: int = 0) -> list[dict]:
    """Read live video/audio DOM sources after lazy-loading/activation."""
    dom_id=str(msg.get('dom_id') or '').strip()
    if not dom_id: return []
    out=[]
    try:
        card=_strict_message_card_locator(page, msg)
        if card.count()==0: return []
        selector=(
            'video,audio,source,'
            "[data-video-url],[data-audio-url],[data-voice-url],[data-video-note],[data-voice-message],"
            "[data-video],[data-audio],[data-voice],[data-media],"
            "[class*='voice' i],[class*='video-note' i],[class*='videonote' i],[class*='videoMessage' i],"
            "[class*='videoCanvas' i],[class*='attachAudio' i],[class*='attach-audio' i],"
            "[class*='waveform' i],[class*='круж' i],[class*='голос' i]"
        )
        values=card.locator(selector).evaluate_all("""els=>els.map(el=>{
            const attrs=['src','current-src','data-video-url','data-audio-url','data-voice-url','data-video-note','data-voice-message','data-video','data-audio','data-voice','data-media','data-url','data-href','data-media-url','data-src','href','data-attachment-url','data-content-url'];
            let url='';
            for(const a of attrs){
                let v=(a==='src'&&typeof el.currentSrc==='string'&&el.currentSrc)?el.currentSrc:(el.getAttribute?el.getAttribute(a):'');
                if(v&&/^(https?:|blob:)/i.test(v)){url=v;break;}
            }
            if(!url&&typeof el.src==='string'&&/^(https?:|blob:)/i.test(el.src)) url=el.src;
            let meta=[el.className||'',el.getAttribute?.('data-testid')||'',el.getAttribute?.('aria-label')||'',el.getAttribute?.('data-type')||'',el.getAttribute?.('role')||''];
            let parent=el.parentElement;
            for(let d=0;parent&&d<4;d++,parent=parent.parentElement){
                meta.push(parent.className||'',parent.getAttribute?.('data-testid')||'',parent.getAttribute?.('aria-label')||'',parent.getAttribute?.('data-type')||'');
                if(!url){for(const a of attrs){const v=parent.getAttribute?parent.getAttribute(a):''; if(v&&/^(https?:|blob:)/i.test(v)){url=v;break;}}}
            }
            if(!url&&el.querySelectorAll){for(const s of el.querySelectorAll('source')){const v=s.src||s.getAttribute('src')||s.getAttribute('data-src')||'';if(/^(https?:|blob:)/i.test(v)){url=v;break;}}}
            const r=el.getBoundingClientRect?el.getBoundingClientRect():{width:0,height:0};
            return {url,meta:meta.join(' '),tag:(el.tagName||'').toLowerCase(),width:r.width||0,height:r.height||0};
        }).filter(x=>x.url)""")
        seen=set()
        for item in values:
            url=str(item.get('url') or '').strip()
            if not url or url in seen: continue
            seen.add(url)
            low=str(item.get('meta') or '').lower()
            if re.search(r'video.?note|videonote|кружок|кружочек|round.?video|roundvideo',low,re.I): typ='video_note'
            elif re.search(r'voice|voice.?message|voice_message|attach.?audio|waveform|голосов(?:ое|ая|ым|ого)|аудиосообщ',low,re.I): typ='voice'
            elif item.get('tag')=='video' or re.search(r'(^|[\s_-])video(?:[\s_-]|message|$)|movie|mp4',low,re.I): typ='video'
            else: typ='audio'
            media=_download_document_to_memory(page=page,context=page.context,url=url,filename='',chat_id=chat_id,media_type=typ)
            if media and media.get("oversized"):
                out.append(media)
            elif media and media.get('bytes'):
                media['type']=typ; out.append(media)
    except Exception as exc:
        print(f"[{chat_id}] ℹ️ Live rich-media fallback: {exc}")
    return out


def _normalize_contact_phone(value: str, allow_bare: bool = False) -> str:
    """Accept actual phone-shaped values and reject short MAX user identifiers."""
    raw = unquote(str(value or "")).replace("%2B", "+").strip()
    digits = re.sub(r"\D", "", raw)
    if not 10 <= len(digits) <= 15:
        return ""
    if not allow_bare and not raw.startswith("+") and not re.search(r"[\s().-]", raw):
        return ""
    return ("+" if raw.startswith("+") else "") + digits


def _phone_from_labeled_text(value: str) -> str:
    text = str(value or "")
    candidate = r"(\+?\d[\d\s().-]{8,}\d)"
    labeled = re.search(
        rf"(?:phone(?:\s*number)?|mobile(?:\s*phone)?|telephone|tel|msisdn|телефон|мобильный)\s*[:=]?\s*{candidate}",
        text,
        re.I,
    )
    if labeled:
        phone = _normalize_contact_phone(labeled.group(1), allow_bare=True)
        if phone:
            return phone
    for match in re.finditer(r"(?<!\w)\+?\d[\d\s().-]{8,}\d(?!\w)", text):
        phone = _normalize_contact_phone(match.group(0))
        if phone:
            return phone
    return ""


def _phone_from_contact_payload(value) -> str:
    """Read phone fields from MAX JSON/vCard without mistaking adjacent IDs for phones."""
    if isinstance(value, (bytes, bytearray)):
        text = bytes(value).decode("utf-8", "ignore")
    else:
        text = str(value or "")
    phone_keys = {
        "phone", "phonenumber", "contactphone", "userphone", "telephone",
        "tel", "mobile", "mobilephone", "msisdn", "dataphone",
        "datacontactphone", "datauserphone", "datamobile", "dataphonenumber",
    }
    try:
        payload = json.loads(text)
    except Exception:
        payload = None

    def scan(item):
        if isinstance(item, dict):
            for key, raw in item.items():
                normalized_key = re.sub(r"[^a-z]", "", str(key).lower())
                if normalized_key in phone_keys and isinstance(raw, (str, int, float)):
                    phone = _normalize_contact_phone(str(raw), allow_bare=True)
                    if phone:
                        return phone
            for raw in item.values():
                phone = scan(raw)
                if phone:
                    return phone
        elif isinstance(item, list):
            for raw in item:
                phone = scan(raw)
                if phone:
                    return phone
        return ""

    phone = scan(payload)
    if phone:
        return phone
    field_pattern = re.compile(
        r"[\"']?(?:data[-_])?(?:phone(?:number)?|contactphone|userphone|telephone|tel|mobile(?:phone)?|msisdn)"
        r"[\"']?\s*[:=]\s*[\"']?(\+?\d[\d\s().-]{8,}\d)",
        re.I,
    )
    match = field_pattern.search(text)
    if match:
        phone = _normalize_contact_phone(match.group(1), allow_bare=True)
        if phone:
            return phone
    vcard = re.search(r"TEL(?:;[^:\r\n]*)?:\s*(?:tel:)?([+\d][\d ()+.-]{8,}\d)", text, re.I)
    return _normalize_contact_phone(vcard.group(1), allow_bare=True) if vcard else ""


def _resolve_contact_phone_from_card(page, msg: dict, chat_id: int = 0, group_url: str = "") -> str:
    """Ищет номер только в явно распознанной карточке контакта."""
    dom_id=str(msg.get("dom_id") or "").strip()
    if not dom_id: return ""
    def norm(v, allow_bare=False): return _normalize_contact_phone(v, allow_bare=allow_bare)
    def scan_scope(scope):
        try:
            info=scope.evaluate("""el=>{
                const fields=[];
                for(const n of [el,...Array.from(el.querySelectorAll('*'))]){
                    for(const a of Array.from(n.attributes||[])){
                        const key=String(a.name||'').toLowerCase();
                        if(/(?:^|[-_])(phone|telephone|tel|mobile|msisdn)(?:$|[-_])/.test(key) && !/(^|[-_])(?:id|identifier)(?:$|[-_])/.test(key)) fields.push(a.value||'');
                    }
                }
                const links=Array.from(el.querySelectorAll("a[href^='tel:' i],[href^='tel:' i]")).map(a=>a.getAttribute('href')||'');
                return {fields,links,text:el.innerText||el.textContent||''};
            }""")
            for value in (info or {}).get('fields',[]):
                phone=norm(value,allow_bare=True)
                if phone: return phone
            for href in (info or {}).get('links',[]):
                m=re.search(r'tel:([^?#]+)',str(href),re.I)
                if m:
                    phone=norm(m.group(1),allow_bare=True)
                    if phone: return phone
            phone=_phone_from_labeled_text((info or {}).get('text',''))
            if phone: return phone
        except Exception:
            pass
        return ''
    try:
        card=_strict_message_card_locator(page, msg)
        if card.count()==0: return ''
        phone=scan_scope(card)
        if phone: return phone

        # Самый надёжный доступ в web MAX к данным контакта — штатная кнопка
        # "Перейти к диалогу" внутри уже подтверждённой contact-card. Никаких
        # кликов по медиа/аудио здесь нет.
        try:
            dialog_btn = card.locator(
                "button[aria-label*='Перейти к диалогу' i],"
                "[role='button'][aria-label*='Перейти к диалогу' i],"
                "button[title*='Перейти к диалогу' i],"
                "button:has-text('Перейти к диалогу'),"
                "[role='button']:has-text('Перейти к диалогу'),"
                "button[aria-label*='open chat' i],"
                "[role='button'][aria-label*='open chat' i],"
                "button[aria-label*='go to conversation' i],"
                "[role='button'][aria-label*='go to conversation' i],"
                "button[title*='go to conversation' i],"
                "button:has-text('Go to conversation'),"
                "[role='button']:has-text('Go to conversation')"
            ).first
            if dialog_btn.count() and dialog_btn.is_visible(timeout=300):
                old_url = page.url
                captured_api = []
                def on_contact_response(resp):
                    try:
                        u=str(resp.url or '')
                        ct=str(resp.headers.get('content-type','')).lower()
                        if ('json' not in ct and 'vcard' not in ct and 'contact' not in ct
                                and 'api' not in u.lower() and 'graphql' not in u.lower()
                                and 'contact' not in u.lower() and 'vcard' not in u.lower()):
                            return
                        if resp.status >= 400:
                            return
                        body=resp.body()
                        if body and len(body) < 2_000_000:
                            low=body.lower()
                            if any(k in low for k in (b'phone', b'tel', b'mobile', b'telephone', b'msisdn', b'vcard')):
                                captured_api.append(body)
                    except Exception:
                        pass
                try: page.on('response', on_contact_response)
                except Exception: pass
                try:
                    dialog_btn.scroll_into_view_if_needed(timeout=1000)
                    dialog_btn.click(timeout=2500)
                    page.wait_for_timeout(1800)
                finally:
                    try: page.remove_listener('response', on_contact_response)
                    except Exception: pass

                phone_from_api=''
                for raw in captured_api:
                    try:
                        phone_from_api=_phone_from_contact_payload(raw)
                        if phone_from_api: break
                    except Exception:
                        continue
                if phone_from_api:
                    try:
                        if group_url and page.url != group_url:
                            page.goto(group_url, timeout=30000, wait_until='domcontentloaded')
                            page.wait_for_timeout(500)
                    except Exception:
                        pass
                    return phone_from_api

                # 0) Некоторые сборки MAX меняют содержимое SPA без смены URL.
                # Сразу сканируем body, но только после нажатия кнопки контакта.
                try:
                    body_text = page.locator("body").inner_text(timeout=1000)
                    phone = _phone_from_labeled_text(str(body_text or ""))
                    if phone:
                        if phone:
                            if group_url and page.url != group_url:
                                try:
                                    page.goto(group_url, timeout=30000, wait_until='domcontentloaded')
                                    page.wait_for_timeout(500)
                                except Exception: pass
                            return phone
                except Exception:
                    pass

                # Открываем информацию о человеке в 1:1 чате, если она представлена
                # отдельной кнопкой/аватаром.
                try:
                    name_hint = str(msg.get('contact_name') or (msg.get('contact') or {}).get('first_name') or '').strip()
                    controls = page.locator("button, [role='button'], a")
                    for ci in range(min(120, controls.count())):
                        el = controls.nth(ci)
                        try:
                            if not el.is_visible(timeout=80): continue
                            label = ((el.get_attribute('aria-label') or '')+' '+(el.get_attribute('title') or '')+' '+(el.inner_text(timeout=100) or '')).strip()
                            low = label.lower()
                            if not re.search(r'профил|profile|информац|information|details|подробнее|о пользовател|contact', low):
                                if name_hint and name_hint.lower() not in low:
                                    continue
                            if re.search(r'назад|back|закрыть|close|вызов|call|video|микроф', low): continue
                            el.click(timeout=1000)
                            page.wait_for_timeout(500)
                            phone = scan_scope(page.locator("body"))
                            if phone:
                                if group_url and page.url != group_url:
                                    try:
                                        page.goto(group_url, timeout=30000, wait_until='domcontentloaded')
                                        page.wait_for_timeout(500)
                                    except Exception: pass
                                return phone
                            try: page.keyboard.press('Escape')
                            except Exception: pass
                        except Exception:
                            continue
                except Exception:
                    pass

                # 1) Видимые окна/панели.
                scopes = page.locator(
                    "[role='dialog'], [class*='drawer' i], [class*='profile' i],"
                    "[class*='user-card' i], [class*='chat-info' i]"
                )
                for i in range(max(0, scopes.count()-12), scopes.count()):
                    sc=scopes.nth(i)
                    try:
                        if not sc.is_visible(timeout=150): continue
                        phone=scan_scope(sc)
                        if phone:
                            if group_url and page.url != group_url:
                                try:
                                    page.goto(group_url, timeout=30000, wait_until='domcontentloaded')
                                    page.wait_for_timeout(500)
                                except Exception: pass
                            return phone
                    except Exception: continue

                # 2) Если кнопка перевела в отдельный 1:1 диалог — ищем номер
                # только при реально изменившемся route либо внутри открытого окна.
                if page.url != old_url:
                    phone = scan_scope(page.locator("body"))
                    if not phone:
                        phone = _phone_from_contact_payload(page.content())
                    if phone:
                        if group_url:
                            try:
                                page.goto(group_url, timeout=30000, wait_until='domcontentloaded')
                                page.wait_for_timeout(500)
                            except Exception: pass
                        return phone

                    # Открываем профиль/информацию только в этом 1:1 диалоге.
                    controls=page.locator("button[aria-label], [role='button'][aria-label], button[title], [role='button'][title]")
                    for i in range(min(80, controls.count())):
                        el=controls.nth(i)
                        try:
                            if not el.is_visible(timeout=80): continue
                            a=((el.get_attribute('aria-label') or '')+' '+(el.get_attribute('title') or '')).lower()
                            if not re.search(r'профил|profile|информац|information|info|подробнее|details|о пользовател',a): continue
                            el.click(timeout=1200)
                            page.wait_for_timeout(400)
                            scopes=page.locator("[role='dialog'], [class*='modal' i], [class*='drawer' i], [class*='profile' i]")
                            for j in range(max(0,scopes.count()-8), scopes.count()):
                                sc=scopes.nth(j)
                                try:
                                    if sc.is_visible(timeout=100):
                                        phone=scan_scope(sc)
                                        if phone:
                                            if group_url and page.url != group_url:
                                                try:
                                                    page.goto(group_url, timeout=30000, wait_until='domcontentloaded')
                                                    page.wait_for_timeout(500)
                                                except Exception: pass
                                            return phone
                                except Exception: continue
                            try: page.keyboard.press('Escape')
                            except Exception: pass
                        except Exception: continue
        except Exception:
            pass

        # Открываем только имя/карточку уже подтверждённого контакта.
        name_hint=str(msg.get('contact_name') or (msg.get('contact') or {}).get('first_name') or '').strip()
        sels=["[data-contact-name]","[data-display-name]","[data-testid*='contact-name' i]","[class*='contact-name' i]","[class*='display-name' i]",".name"]
        clicked=False
        for sel in sels:
            loc=card.locator(sel)
            for i in range(min(loc.count(),10)):
                el=loc.nth(i)
                try:
                    if not el.is_visible(timeout=200): continue
                    txt=' '.join((el.inner_text(timeout=200) or '').split()).strip()
                    if name_hint and name_hint.lower() not in txt.lower(): continue
                    aria=((el.get_attribute('aria-label') or '')+' '+(el.get_attribute('title') or '')).lower()
                    if re.search(r'call|позвон|video|видео|mic|микрофон',aria): continue
                    el.click(timeout=1500); clicked=True; break
                except Exception: continue
            if clicked: break
        if clicked:
            page.wait_for_timeout(600)
            scopes=page.locator("[role='dialog'],[class*='modal' i],[class*='drawer' i],[class*='profile' i]")
            for i in range(max(0,scopes.count()-8),scopes.count()):
                sc=scopes.nth(i)
                try:
                    if not sc.is_visible(timeout=200): continue
                    phone=scan_scope(sc)
                    if phone:
                        try: page.keyboard.press('Escape')
                        except Exception: pass
                        return phone
                except Exception: continue
            try: page.keyboard.press('Escape')
            except Exception: pass
        # Узкий HTML fallback: ключ phone рядом с именем контакта.
        html=page.content()
        if name_hint:
            pos=html.lower().find(name_hint.lower())
            if pos>=0:
                window=html[max(0,pos-10000):min(len(html),pos+20000)]
                phone=_phone_from_contact_payload(window)
                if phone: return phone
        if group_url and page.url != group_url:
            try:
                page.goto(group_url, timeout=30000, wait_until='domcontentloaded')
                page.wait_for_timeout(500)
            except Exception: pass
        return ''
    except Exception as exc:
        print(f"[{chat_id}] ℹ️ Не удалось получить номер контакта: {exc}")
        if group_url:
            try:
                if page.url != group_url:
                    page.goto(group_url, timeout=30000, wait_until='domcontentloaded')
                    page.wait_for_timeout(500)
            except Exception: pass
        return ''


def _resolve_contact_link_via_dialog(page, msg: dict, group_url: str, chat_id: int = 0) -> str:
    """Для подтверждённого контакта нажимает ровно 'Перейти к диалогу',
    затем ищет share-link /c/ в открытом диалоге/профиле и возвращается в группу.
    """
    dom_id=str(msg.get('dom_id') or '').strip()
    if not dom_id or not group_url:
        return ''
    pat=re.compile(r"https?://max\.ru/c/[^\s\"'<>]+", re.I)
    try:
        card=_message_card_locator(page, msg)
        if card.count()==0: return ''
        btn=card.locator("button[aria-label*='Перейти к диалогу' i], [role='button'][aria-label*='Перейти к диалогу' i]").first
        if btn.count()==0 or not btn.is_visible(timeout=300): return ''
        try: btn.scroll_into_view_if_needed(timeout=1000)
        except Exception: pass
        btn.click(timeout=2500)
        page.wait_for_timeout(1200)
        # Прямой поиск /c/ на странице/в атрибутах.
        try:
            vals=page.locator("a[href], [data-url], [data-href], [data-link], [data-share-url], [data-profile-url]").evaluate_all("""els=>els.flatMap(el=>[el.getAttribute('href')||'',el.getAttribute('data-url')||'',el.getAttribute('data-href')||'',el.getAttribute('data-link')||'',el.getAttribute('data-share-url')||'',el.getAttribute('data-profile-url')||''])""")
            for v in vals:
                m=pat.search(str(v or ''))
                if m: return m.group(0)
        except Exception: pass
        try:
            m=pat.search(page.content())
            if m: return m.group(0)
        except Exception: pass
        # Попытка открыть только профиль/info в новом диалоге.
        controls=page.locator("button[aria-label], [role='button'][aria-label], button[title], [role='button'][title]")
        for i in range(min(70,controls.count())):
            el=controls.nth(i)
            try:
                if not el.is_visible(timeout=100): continue
                a=((el.get_attribute('aria-label') or '')+' '+(el.get_attribute('title') or '')).lower()
                if not re.search(r'профил|profile|информац|information|info|подробнее|details',a): continue
                el.click(timeout=1200); page.wait_for_timeout(500)
                m=pat.search(page.content())
                if m: return m.group(0)
                try: page.keyboard.press('Escape')
                except Exception: pass
            except Exception: continue
        return ''
    except Exception as e:
        print(f"[{chat_id}] ℹ️ Не удалось открыть диалог контакта: {e}")
        return ''
    finally:
        try:
            if page.url != group_url:
                page.goto(group_url, timeout=30000, wait_until='domcontentloaded')
                page.wait_for_timeout(1000)
        except Exception: pass

def _detect_max_chat_source_type(page) -> str | None:
    """Classify from MAX's visible chat signals, including a real group composer."""
    try:
        signals = page.evaluate("""() => {
            const visible = el => {
                const r = el.getBoundingClientRect();
                const s = getComputedStyle(el);
                return r.width > 0 && r.height > 0 && s.display !== 'none' &&
                    s.visibility !== 'hidden' && Number(s.opacity || 1) > 0;
            };
            const nodes = [...document.querySelectorAll('header,[role="banner"],[class*="header" i]')]
                .filter(el => {
                    if (!visible(el)) return false;
                    const r = el.getBoundingClientRect();
                    return r.top >= 0 && r.top < 300 && r.left > window.innerWidth * 0.22 &&
                        r.width > 180 && r.height < 220;
                });
            const parts = [];
            for (const el of nodes) {
                const text = (el.innerText || '').trim();
                if (text && text.length < 700) parts.push(text);
                for (const control of el.querySelectorAll('button,[role="button"],[aria-label],[title]')) {
                    const label = [control.innerText, control.getAttribute('aria-label'), control.title,
                        control.getAttribute('data-testid')].filter(Boolean).join(' ').trim();
                    if (label && label.length < 180) parts.push(label);
                }
            }
            const composers = [...document.querySelectorAll(
                'textarea,[contenteditable="true"],[role="textbox"]'
            )].filter(el => {
                if (!visible(el) || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
                const r = el.getBoundingClientRect();
                if (r.top < window.innerHeight * 0.58 || r.left < window.innerWidth * 0.20 ||
                    r.width < 180 || r.height > 220) return false;
                const label = [el.getAttribute('aria-label'), el.getAttribute('placeholder'),
                    el.getAttribute('data-placeholder'), el.getAttribute('title')].filter(Boolean).join(' ');
                return !/поиск|search|найти/i.test(label);
            });
            const composerLabels = composers.map(el => [
                el.getAttribute('aria-label'), el.getAttribute('placeholder'),
                el.getAttribute('data-placeholder'), el.getAttribute('title')
            ].filter(Boolean).join(' ')).join(' | ');
            return {
                text: [...new Set(parts)].join(' | ').slice(0, 3000),
                hasComposer: composers.length > 0,
                composerLabels
            };
        }""")
    except Exception:
        return None
    if isinstance(signals, dict):
        header_text = signals.get("text") or ""
        has_composer = bool(signals.get("hasComposer"))
        composer_labels = str(signals.get("composerLabels") or "")
    else:
        header_text = signals or ""
        has_composer = False
        composer_labels = ""
    text = re.sub(r"\s+", " ", str(header_text)).casefold()
    composer_text = re.sub(r"\s+", " ", composer_labels).casefold()
    channel_signal = bool(re.search(
        r"\b\d[\d\s.,]*\s*(?:подписчик\w*|subscribers?)\b|"
        r"\b(?:подписчик\w*|subscriber\w*|подписаться|subscribe)\b",
        text,
    )) or bool(re.search(r"комментар\w*|comment", composer_text))
    group_signal = bool(re.search(
        r"\b\d[\d\s.,]*\s*(?:участник\w*|участниц\w*|members?)\b|"
        r"\b(?:участник\w*|участниц\w*|member\w*)\b|\bпригласить участников\b",
        text,
    ))
    if channel_signal and not group_signal:
        return "channel"
    if group_signal and not channel_signal:
        return "group"
    direct_signal = bool(re.search(
        r"\b(?:в сети|был(?:а|\(а\))? в сети|был(?:а|\(а\))? недавно|last seen|online)\b",
        text,
    ))
    # MAX also shows call controls in group headers. Treat a chat as a private
    # one-to-one conversation only when the header has a direct-contact status.
    if direct_signal:
        return "private"
    if has_composer:
        return "group"
    return None


def _scroll_max_message_feed_to_latest(page, chat_id):
    """Move MAX's inner message scroller to the newest edge, not just the window."""
    try:
        state = page.evaluate(r"""() => {
            const rows = [...document.querySelectorAll('.item')];
            const idAttributes = ['data-message-id', 'data-mid', 'data-id', 'data-index'];
            let direction = 'ascending';
            for (const attr of idAttributes) {
                const ids = rows.map(row => {
                    const value = String(row.getAttribute(attr) || '').trim();
                    try { return /^-?\d+$/.test(value) ? BigInt(value) : null; }
                    catch (e) { return null; }
                }).filter(value => value !== null);
                if (ids.length >= 2) {
                    direction = ids[0] > ids[ids.length - 1] ? 'descending' : 'ascending';
                    break;
                }
            }

            const candidates = new Map();
            for (const row of rows) {
                let node = row.parentElement;
                let depth = 1;
                while (node && node !== document.body && depth <= 24) {
                    const range = Math.max(0, node.scrollHeight - node.clientHeight);
                    const style = getComputedStyle(node);
                    const overflowY = String(style.overflowY || '').toLowerCase();
                    if (range > 30 && /auto|scroll|overlay|hidden/.test(overflowY)) {
                        const count = node.querySelectorAll('.item').length;
                        const current = candidates.get(node);
                        if (!current || depth < current.depth) {
                            candidates.set(node, {node, depth, count, range});
                        }
                    }
                    node = node.parentElement;
                    depth += 1;
                }
            }

            const ranked = [...candidates.values()].sort((a, b) =>
                (b.count - a.count) || (a.depth - b.depth) || (b.range - a.range)
            );
            const target = ranked[0];
            let method = 'window';
            if (target) {
                target.node.scrollTop = direction === 'descending' ? 0 : target.node.scrollHeight;
                target.node.dispatchEvent(new Event('scroll', {bubbles: true}));
                method = 'message-ancestor';
            }
            if (direction === 'descending') window.scrollTo(0, 0);
            else window.scrollTo(0, document.documentElement.scrollHeight || document.body.scrollHeight);

            return {
                rows: rows.length,
                direction,
                method,
                containerDepth: target ? target.depth : 0,
                containerRows: target ? target.count : rows.length,
                scrollTop: target ? Math.round(target.node.scrollTop) : Math.round(window.scrollY),
                scrollRange: target ? target.range : Math.max(0, document.documentElement.scrollHeight - innerHeight),
                firstId: rows[0] ? idAttributes.map(a => rows[0].getAttribute(a)).find(Boolean) || '' : '',
                lastId: rows.length ? idAttributes.map(a => rows[rows.length - 1].getAttribute(a)).find(Boolean) || '' : '',
            };
        }""")
        if not isinstance(state, dict):
            state = {"state": str(state)[:200]}
        debug_logger.info(
            "MAX_MESSAGE_FEED_SCROLL chat_id=%s rows=%s direction=%s method=%s container_depth=%s container_rows=%s scroll_top=%s scroll_range=%s first_id=%s last_id=%s",
            chat_id, state.get("rows", 0), state.get("direction", "unknown"),
            state.get("method", "unknown"), state.get("containerDepth", 0),
            state.get("containerRows", 0), state.get("scrollTop", 0),
            state.get("scrollRange", 0), state.get("firstId", ""), state.get("lastId", ""),
        )
        return state
    except Exception as error:
        debug_logger.warning(
            "MAX_MESSAGE_FEED_SCROLL_FAILED chat_id=%s error_type=%s error=%s",
            chat_id, type(error).__name__, log_preview(error, 180),
        )
        return {}


def _clean_max_message_rows(raw_messages, deduplicate=True):
    cleaned = []
    seen_ids = set()
    for msg in raw_messages:
        text = _normalize_message_lines(msg.get("text") or "")
        text = _coalesce_leading_emoji_lines(text, msg.get("emoji_texts") or [])
        # MAX sometimes exposes animated emoji as ordinary text nodes and
        # misses the animation marker. Their block-level wrappers still
        # create false blank lines, so normalize whenever the DOM supplied
        # the emoji glyphs, not only when its animation hint was detected.
        if msg.get("emoji_texts"):
            text = _coalesce_embedded_animated_emoji_lines(
                text, msg.get("emoji_texts") or []
            )
        text = _strip_browser_video_fallback(text)
        name = " ".join((msg.get("name") or "").split()).strip()
        source_id = str(msg.get("source_id") or "").strip()
        reply_text = " ".join((msg.get("reply_text") or "").split()).strip()
        if re.match(
            r"^(today|yesterday|сегодня|вчера|new messages?|новые сообщения)\b",
            name,
            re.I,
        ):
            name = ""
        if name and text and name.casefold() == text.casefold():
            name = ""
        if name and text:
            prefix = name + " "
            while text.casefold().startswith(prefix.casefold()):
                text = text[len(prefix):].strip()
        if reply_text and text.casefold().startswith(reply_text.casefold()):
            text = text[len(reply_text):].strip()
        msg["name"] = name or "Аноним"
        if re.fullmatch(r"\d{1,2}:\d{2}", text) and (msg.get("attachments") or re.search(r"voice|audio|video|круж|голос", json.dumps(msg, ensure_ascii=False), re.I)):
            text = ""
        msg["text"] = text
        msg["source_id"] = source_id
        if not is_human_message(msg):
            continue
        if source_id and deduplicate:
            if source_id in seen_ids:
                existing = next((x for x in cleaned if str(x.get("source_id") or "") == source_id), None)
                if existing and existing.get("_pre_signature") == msg.get("_pre_signature"):
                    continue
            seen_ids.add(source_id)
        cleaned.append(msg)

    return cleaned


def _find_max_preview_row(rows, record):
    """Find one selected source row without trusting recycled DOM indexes."""
    source_id = str(record.get("source_id") or "").strip()
    date = str(record.get("date") or "").strip()
    time_text = str(record.get("time") or "").strip()
    name = normalize_for_hash(str(record.get("name") or "")).casefold()
    text = normalize_for_hash(str(record.get("full_text") or ""))
    expected_time = _message_datetime({"date": date, "time": time_text})

    def same_metadata(row):
        if expected_time and _message_datetime(row) != expected_time:
            return False
        if name and normalize_for_hash(str(row.get("name") or "")).casefold() != name:
            return False
        if "full_text" in record:
            current_text = normalize_for_hash(str(row.get("text") or ""))
            if current_text != text and not (
                len(str(record.get("full_text") or "")) == 4000 and current_text.startswith(text)
            ):
                return False
        return True

    if source_id and record.get("source_id_is_index") is False:
        matches = [
            row for row in rows
            if source_id in {
                str(row.get("data_message_id") or "").strip(),
                str(row.get("mid") or "").strip(),
            } and same_metadata(row)
        ]
        if len(matches) > 1:
            raise RuntimeError("MAX_PREVIEW_MESSAGE_AMBIGUOUS")
        if matches:
            return matches[0]

    if not date or not time_text or "full_text" not in record:
        return None
    if not expected_time or not re.fullmatch(r"\d{1,2}:\d{2}(?:\s*[AP]M)?", time_text, re.I):
        return None
    matches = []
    for row in rows:
        if source_id and record.get("source_id_is_index") is False:
            row_id = str(row.get("data_message_id") or row.get("mid") or "").strip()
            if row_id and row_id != source_id:
                continue
        if not same_metadata(row):
            continue
        if record.get("has_media") and not any(row.get(key) for key in (
            "images", "documents", "attachments", "photo_visual_hint", "voice_hint",
            "video_note_hint", "sticker_hint", "animated_emoji_hint",
        )):
            continue
        # A media-only anonymous row has no reliable identity.
        if not text and name in {"", "аноним"}:
            continue
        matches.append(row)
    if len(matches) > 1:
        raise RuntimeError("MAX_PREVIEW_MESSAGE_AMBIGUOUS")
    return matches[0] if matches else None


def _preview_media_matches_record(post, record, matched_row=None):
    """Verify the selected row even when MAX serves a different photo rendition."""
    if not record.get("has_media"):
        return True
    media = post.get("media_files") or []
    if not media:
        return False
    # Check the attachment kinds before accepting an ID or a rendition hash.
    expected_types = {}
    for detail in record.get("media_details") or []:
        if isinstance(detail, dict):
            kind = str(detail.get("type") or "").casefold()
            if kind in {"image", "video", "video_note", "voice", "audio", "document", "sticker", "animation"}:
                expected_types[kind] = expected_types.get(kind, 0) + 1
    actual_types = {}
    for item in media:
        if isinstance(item, dict):
            kind = str(item.get("type") or "").casefold()
            actual_types[kind] = actual_types.get(kind, 0) + 1
    if any(actual_types.get(kind, 0) < count for kind, count in expected_types.items()):
        return False
    # A true MAX message ID is sufficient. Positional IDs are not.
    if record.get("source_id_is_index") is False and not post.get("source_id_is_index"):
        if str(record.get("source_id") or "") == str(post.get("source_id") or ""):
            return True
    hashes = set(str(value) for value in record.get("media_hashes") or [])
    hashes.update(str(value) for value in record.get("media_visual_hashes") or [])
    for item in media:
        if not isinstance(item, dict):
            continue
        if str(item.get("hash") or "") in hashes:
            return True
        current = _parse_visual_cache_key(item.get("visual_hash"))
        if current and any(
            _similar_visual_image(current, _parse_visual_cache_key(value))
            for value in hashes
        ):
            return True
    # MAX may crop a thumbnail or change its compression when opening the
    # viewer. A byte hash and even a perceptual hash can then differ. The
    # selector must already have found exactly one row in the requested chat
    # with the same author, date, minute and text. Never trust a DOM index.
    name = normalize_for_hash(str(record.get("name") or "")).casefold()
    date = str(record.get("date") or "").strip()
    time_text = str(record.get("time") or "").strip()
    if (
        matched_row is not None
        and (name not in {"", "аноним"} or bool(str(record.get("full_text") or "").strip()))
        and date and re.fullmatch(r"\d{1,2}:\d{2}(?:\s*[AP]M)?", time_text, re.I)
        and "full_text" in record
        and _find_max_preview_row([matched_row], record) is not None
    ):
        return True
    return False


def _scroll_max_history_for_preview(page, direction):
    """Move one viewport toward older messages in MAX's inner scroller."""
    return page.evaluate(r"""direction => {
        const rows = [...document.querySelectorAll('.item')];
        const candidates = new Map();
        for (const row of rows) {
            for (let node=row.parentElement, depth=0; node && node!==document.body && depth<24;
                 node=node.parentElement, depth++) {
                const range=node.scrollHeight-node.clientHeight;
                if (range>30 && /auto|scroll|overlay|hidden/.test(getComputedStyle(node).overflowY)) {
                    if (!candidates.has(node)) candidates.set(node, {node, depth, count:node.querySelectorAll('.item').length});
                }
            }
        }
        const target=[...candidates.values()].sort((a,b)=>(b.count-a.count)||(a.depth-b.depth))[0]?.node;
        if (!target) return false;
        const before=target.scrollTop;
        const step=Math.max(150, target.clientHeight*0.8);
        target.scrollTop=before+(direction==='descending' ? step : -step);
        target.dispatchEvent(new Event('scroll', {bubbles:true}));
        return Math.abs(target.scrollTop-before)>1;
    }""", direction)


def parse_max_group_media(
    group_url: str,
    chat_id: int,
    session_path: str = None,
    verify_only: bool = False,
    navigation_timeout_ms: int = 60000,
    navigation_attempts: int = 4,
    post_callback=None,
    source_type_callback=None,
    connection_generation: str = None,
    preview_record: dict = None,
) -> Union[List[Dict], Dict[str, object]]:
    """Парсит чат MAX через точные карточки .item[data-index]."""
    debug_logger.info("MAX_PARSE_START chat_id=%s", chat_id)
    if not isinstance(chat_id, int):
        raise Exception(f"Некорректный chat_id: {chat_id} (должен быть int)")
    session_file = session_path or f"{SESSIONS_DIR}/{chat_id}.json"
    if not os.path.exists(session_file):
        raise Exception("NO_SESSION")
    pw = browser = context = page = None
    media_spool_paths = []
    parse_completed = False
    try:
        pw = sync_playwright().start()
        browser = pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-blink-features=AutomationControlled"],
        )
        context = browser.new_context(
            storage_state=session_file,
            viewport={"width": 1280, "height": 800},
            timezone_id=MAX_TIMEZONE_ID,
        )
        page = context.new_page()
        if not verify_only:
            _install_max_media_response_cache(page, chat_id)
        print(f"[{chat_id}] Переход на главную MAX...")
        _goto_max_with_retry(
            page, "https://web.max.ru", chat_id, "главная страница MAX",
            timeout=navigation_timeout_ms, max_attempts=navigation_attempts,
        )
        page.wait_for_timeout(1200 if verify_only else 3000)
        logged_in = False
        for auth_check in range(3):
            if _is_logged_in(page):
                logged_in = True
                break
            if auth_check < 2:
                page.wait_for_timeout(800)
        if not logged_in:
            debug_path = f"{SESSIONS_DIR}/parse_debug_{chat_id}.png"
            debug_path = _save_max_debug_screenshot(page, debug_path, chat_id)
            raise Exception(f"SESSION_EXPIRED|{debug_path}")
        _goto_max_with_retry(
            page, group_url, chat_id, "переход в чат MAX",
            timeout=navigation_timeout_ms, max_attempts=navigation_attempts,
        )
        page.wait_for_timeout(1200 if verify_only else 4000)
        _accept_max_invite_if_available(page, group_url, chat_id)
        current_url = page.url
        if not _max_chat_route_is_open(group_url, current_url):
            first_route = urlparse(current_url)
            debug_logger.warning(
                "MAX_CHAT_ROUTE_MISMATCH_RETRY chat_id=%s requested_host=%s requested_path=%s current_host=%s current_path=%s",
                chat_id,
                urlparse(group_url).hostname or "",
                urlparse(group_url).path[:160],
                first_route.hostname or "",
                first_route.path[:160],
            )
            # MAX Web occasionally lands on its chat list after the first
            # navigation. Retry the requested URL once before declaring that
            # the user was redirected away from the selected source.
            _goto_max_with_retry(
                page, group_url, chat_id, "повторный переход в чат MAX",
                timeout=navigation_timeout_ms, max_attempts=2,
            )
            page.wait_for_timeout(1200 if verify_only else 2200)
            _accept_max_invite_if_available(page, group_url, chat_id)
            current_url = page.url
        if not _max_chat_route_is_open(group_url, current_url):
            if not _is_logged_in(page):
                debug_path = f"{SESSIONS_DIR}/parse_debug_{chat_id}.png"
                debug_path = _save_max_debug_screenshot(page, debug_path, chat_id)
                raise Exception(f"SESSION_EXPIRED|{debug_path}")
            debug_path = f"{SESSIONS_DIR}/wrong_chat_debug_{chat_id}.png"
            debug_path = _save_max_debug_screenshot(page, debug_path, chat_id)
            current_parts = urlparse(current_url)
            debug_logger.error(
                "MAX_CHAT_ROUTE_MISMATCH chat_id=%s requested_host=%s requested_path=%s current_host=%s current_path=%s",
                chat_id,
                urlparse(group_url).hostname or "",
                urlparse(group_url).path[:160],
                current_parts.hostname or "",
                current_parts.path[:160],
            )
            raise Exception(f"WRONG_CHAT_REDIRECT|{debug_path}")
        if len(page.content()) < 1000:
            debug_path = f"{SESSIONS_DIR}/parse_debug_{chat_id}.png"
            debug_path = _save_max_debug_screenshot(page, debug_path, chat_id)
            raise Exception(f"EMPTY_PAGE|{debug_path}")
        detected_source_type = _detect_max_chat_source_type(page)
        if detected_source_type and source_type_callback:
            try:
                source_type_callback(detected_source_type)
            except Exception as error:
                debug_logger.warning(
                    "MAX_SOURCE_TYPE_CALLBACK_FAILED chat_id=%s error_type=%s",
                    chat_id, type(error).__name__,
                )
        debug_logger.info("MAX_CHAT_OPENED chat_id=%s route=%s verify_only=%s", chat_id, urlparse(current_url).path, verify_only)
        if verify_only:
            message_cards = page.locator(".item")
            card_count = 0
            for _ in range(10):
                try:
                    card_count = message_cards.count()
                except Exception:
                    card_count = 0
                if card_count:
                    break
                page.wait_for_timeout(500)
            composer_visible = page.evaluate("""() => {
                const visible = el => {
                    const r = el.getBoundingClientRect();
                    const s = getComputedStyle(el);
                    return r.width > 0 && r.height > 0 && s.display !== 'none' &&
                        s.visibility !== 'hidden' && Number(s.opacity || 1) > 0;
                };
                return [...document.querySelectorAll(
                    'textarea,[contenteditable="true"],[role="textbox"]'
                )].some(el => {
                    if (!visible(el) || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
                    const r = el.getBoundingClientRect();
                    if (r.top < window.innerHeight * 0.58 || r.left < window.innerWidth * 0.20 ||
                        r.width < 180 || r.height > 220) return false;
                    const label = [el.getAttribute('aria-label'), el.getAttribute('placeholder'),
                        el.getAttribute('data-placeholder'), el.getAttribute('title')]
                        .filter(Boolean).join(' ').toLowerCase();
                    return !/поиск|search|найти/.test(label);
                });
            }""")
            if not card_count and not composer_visible:
                debug_path = f"{SESSIONS_DIR}/parse_debug_{chat_id}.png"
                debug_path = _save_max_debug_screenshot(page, debug_path, chat_id)
                raise Exception(f"MAX_CHAT_NO_MESSAGES|{debug_path}")
            debug_logger.info(
                "MAX_CHAT_ACCESS_VERIFIED chat_id=%s visible_message_cards=%s composer_visible=%s",
                chat_id, card_count, bool(composer_visible),
            )
            return {
                "message_cards": card_count,
                "composer_visible": bool(composer_visible),
                "source_type": detected_source_type,
            }
        print(f"[{chat_id}] Ожидание загрузки последних сообщений...")
        try:
            page.keyboard.press("End")
            page.wait_for_timeout(700)
            feed_state = _scroll_max_message_feed_to_latest(page, chat_id)
            page.wait_for_timeout(700)
            last_marker=""
            stable=0
            for _ in range(12):
                page.wait_for_timeout(250)
                try:
                    newest_row = (
                        page.locator(".item").first
                        if feed_state.get("direction") == "descending"
                        else page.locator(".item").last
                    )
                    marker=newest_row.evaluate("""el => ({
                        id: el.getAttribute('data-message-id') || el.getAttribute('data-mid') || el.getAttribute('data-id') || '',
                        index: el.getAttribute('data-index') || '', text: (el.innerText||'').slice(0,180)
                    })""")
                    marker_key=json.dumps(marker,ensure_ascii=False,sort_keys=True)
                except Exception:
                    marker_key=""
                if marker_key and marker_key==last_marker: stable+=1
                else: stable=0
                last_marker=marker_key
                if stable>=2: break
            page.evaluate("""async maxMessagesToParse => {
                const allRows=Array.from(document.querySelectorAll('.item'));
                const rowLimit=Math.max(0,Math.floor(Number(maxMessagesToParse)||0));
                let indexed=[];
                for (const attr of ['data-message-id','data-mid','data-id','data-index']) {
                    const candidates=allRows.map(row=>{
                        const raw=String(row.getAttribute(attr)||'').trim();
                        if (!/^-?\d+$/.test(raw)) return null;
                        try { return {row,key:BigInt(raw)}; } catch(e) { return null; }
                    }).filter(Boolean);
                    if (candidates.length>=2) { indexed=candidates; break; }
                }
                const descending=indexed.length>=2 && indexed[0].key>indexed[indexed.length-1].key;
                const rows=rowLimit
                    ? (descending ? allRows.slice(0,rowLimit) : allRows.slice(-rowLimit))
                    : [];
                for(const row of rows){try{row.scrollIntoView({block:'center',inline:'nearest'});}catch(e){} await new Promise(r=>setTimeout(r,45));}
                window.scrollTo(0,document.body.scrollHeight);
            }""", MAX_MESSAGES_TO_PARSE)
            _scroll_max_message_feed_to_latest(page, chat_id)
            page.wait_for_timeout(700)
        except Exception as e:
            print(f"[{chat_id}] ⚠️ Не удалось загрузить/прогреть последние сообщения: {e}")
        def extract_raw_messages(limit=MAX_MESSAGES_TO_PARSE):
            return page.evaluate(
            r"""
            maxMessagesToParse => {
                const results = [];
                const allRows = Array.from(document.querySelectorAll('.item'));
                const previewWindow = Number(maxMessagesToParse) < 0;
                const rowLimit = Math.max(0, Math.floor(Math.abs(Number(maxMessagesToParse)) || 0));
                if (previewWindow) {
                    // The same DOM index may refer to a different row after scrolling.
                    allRows.forEach(row=>row.removeAttribute("data-max-parser-message-id"));
                }
                let indexed=[];
                for (const attr of ['data-message-id','data-mid','data-id','data-index']) {
                    const candidates=allRows.map(row=>{
                        const raw=String(row.getAttribute(attr)||'').trim();
                        if (!/^-?\d+$/.test(raw)) return null;
                        try { return {row,key:BigInt(raw)}; } catch(e) { return null; }
                    }).filter(Boolean);
                    if (candidates.length>=2) { indexed=candidates; break; }
                }
                const descending=indexed.length>=2 && indexed[0].key>indexed[indexed.length-1].key;
                let firstSelectedIndex=descending ? 0 : Math.max(0,allRows.length-rowLimit);
                if (previewWindow && allRows.length > rowLimit) {
                    // MAX can retain hundreds of rows in the DOM while scrolling.
                    // Inspect the window around the current viewport, including old rows.
                    let nearest=0, distance=Infinity;
                    allRows.forEach((row,index)=>{
                        const box=row.getBoundingClientRect();
                        const delta=Math.abs((box.top+box.bottom)/2-innerHeight/2);
                        if(delta<distance){nearest=index;distance=delta;}
                    });
                    firstSelectedIndex=Math.max(0,Math.min(allRows.length-rowLimit,nearest-Math.floor(rowLimit/2)));
                }
                const rows = rowLimit
                    ? (previewWindow ? allRows.slice(firstSelectedIndex,firstSelectedIndex+rowLimit)
                        : descending ? allRows.slice(0,rowLimit) : allRows.slice(firstSelectedIndex))
                    : [];

                function clean(value) {
                    return String(value || "")
                        .replace(/[\u200B\u200C\u200D\uFEFF]/g, "")
                        .replace(/\s+/g, " ")
                        .trim();
                }

                function safeAttr(el, attr) {
                    try {
                        const value = el.getAttribute(attr);
                        return typeof value === "string" ? value : "";
                    } catch (e) {
                        return "";
                    }
                }

                function getCandidateUrl(el) {
                    if (!el) return "";
                    const attrs = [
                        "href", "src", "currentSrc", "data-url", "data-href",
                        "data-download-url", "data-file-url", "data-src", "data-link",
                        "data-media-url", "data-video-url", "data-audio-url", "data-voice-url",
                        "data-video", "data-audio", "data-voice", "data-media", "data-voice-message",
                        "data-video-note", "data-content-url", "data-attachment-url", "data-original", "data-original-src"
                    ];
                    for (const attr of attrs) {
                        let value = "";
                        try {
                            value = attr === "currentSrc"
                                ? (typeof el.currentSrc === "string" ? el.currentSrc : "")
                                : safeAttr(el, attr);
                        } catch (e) {
                            value = "";
                        }
                        if (typeof value !== "string") continue;
                        value = value.trim();
                        if (
                            value.startsWith("http://") ||
                            value.startsWith("https://") ||
                            value.startsWith("blob:")
                        ) {
                            return value;
                        }
                    }
                    // MAX/Chromium может держать реальный media URL только как DOM property.
                    const mediaProperty = (typeof el.src === "string" ? el.src : "") ||
                                          (typeof el.currentSrc === "string" ? el.currentSrc : "");
                    if (/^(?:https?:|blob:)/i.test(mediaProperty)) return mediaProperty;
                    const propertyHref = typeof el.href === "string" ? el.href : "";
                    if (/^(?:https?:|blob:)/i.test(propertyHref)) return propertyHref;
                    return "";
                }

                function getReplyBlock(row) {
                    const selectors = [
                        ".link button.mark",
                        '[class*="reply" i]',
                        '[class*="quoted" i]',
                        '[class*="quote" i]',
                        '[data-testid*="reply" i]',
                        '[data-testid*="quote" i]'
                    ];
                    for (const selector of selectors) {
                        try {
                            const element = row.querySelector(selector);
                            if (element) return element;
                        } catch (e) {}
                    }
                    return null;
                }

                function getReplyMediaBlock(row) {
                    // The reply marker is sometimes only a small button inside a
                    // larger preview card. Exclude the whole card from media
                    // discovery so its old thumbnail cannot be sent as new media.
                    try {
                        const marker = row.querySelector(".link button.mark");
                        if (marker) return marker.closest(".link") || marker.parentElement || marker;
                    } catch (e) {}
                    return getReplyBlock(row);
                }

                function isExcludedMessageMedia(el, excludedBlock) {
                    return Boolean(el && excludedBlock &&
                        (el === excludedBlock || excludedBlock.contains(el)));
                }

                function getReplyText(block) {
                    if (!block) return "";
                    return clean(block.textContent);
                }

                function getAuthor(row) {
                    // ВАЖНО: только реальные header/name-селекторы.
                    // Никаких широких [class*=name], которые могли принять текст сообщения за имя.
                    // Ответ MAX содержит автора цитаты в той же карточке — пропускаем
                    // все элементы имени, которые находятся внутри preview ответа.
                    const replyPreview = getReplyMediaBlock(row);
                    const selectors = [
                        ".bubbleContent .header .name .text",
                        ".bubbleContent .header .name",
                        ".header .name .text",
                        ".header .name",
                        ".name .text"
                    ];
                    for (const selector of selectors) {
                        try {
                            for (const element of row.querySelectorAll(selector)) {
                                if (isExcludedMessageMedia(element, replyPreview)) continue;
                                let value = clean(element.textContent);
                                value = value.replace(/^👤\s*/u, "").trim();
                                if (!value) continue;
                                if (/^(сегодня|вчера|today|yesterday)$/i.test(value)) continue;
                                if (/\b\d{1,2}:\d{2}\b/.test(value)) continue;
                                return value;
                            }
                        } catch (e) {}
                    }
                    return "";
                }

                function getRole(row, author) {
                    if (!author) return "";
                    try {
                        const authorNode = row.querySelector(
                            ".bubbleContent .header .name .text, " +
                            ".bubbleContent .header .name, " +
                            ".header .name .text, " +
                            ".header .name"
                        );
                        if (!authorNode || !authorNode.parentElement) return "";
                        const parentText = clean(authorNode.parentElement.textContent);
                        if (!parentText.toLowerCase().startsWith(author.toLowerCase())) return "";
                        const role = parentText.substring(author.length).trim();
                        return role.length <= 60 ? role : "";
                    } catch (e) {
                        return "";
                    }
                }

                function getTime(row) {
                    // Берём только время сообщения из meta. Нельзя использовать любой
                    // [class*=time]: у кружка/видео там часто находится ДЛИТЕЛЬНОСТЬ.
                    const selectors = [
                        ".bubbleContent .meta .text",
                        ".bubbleContent .meta time",
                        ".meta .text",
                        ".meta time",
                        "time[datetime]"
                    ];
                    for (const selector of selectors) {
                        try {
                            const element = row.querySelector(selector);
                            if (!element) continue;
                            const visibleValue = clean(element.textContent);
                            const datetimeValue = safeAttr(element, "datetime");
                            const value = visibleValue || clean(datetimeValue);
                            if (!visibleValue && /^\d{4}-\d{2}-\d{2}T/.test(datetimeValue)) {
                                const absoluteTime = new Date(datetimeValue);
                                if (!Number.isNaN(absoluteTime.getTime())) {
                                    return `${String(absoluteTime.getHours()).padStart(2,"0")}:${String(absoluteTime.getMinutes()).padStart(2,"0")}`;
                                }
                            }
                            const match = value.match(/\b(\d{1,2}:\d{2})(?:\s*(AM|PM))?\b/i);
                            if (match) return match[0].trim();
                        } catch (e) {}
                    }
                    // Fallback: ищем timestamp/time в атрибутах meta, но не duration.
                    try {
                        const nodes = row.querySelectorAll("[data-time],[data-timestamp],[data-created-at],[datetime]");
                        for (const el of nodes) {
                            const v = safeAttr(el,"data-time") || safeAttr(el,"data-timestamp") || safeAttr(el,"data-created-at") || safeAttr(el,"datetime");
                            if (typeof v === "string" && /^\d{4}-\d{2}-\d{2}T/.test(v)) {
                                const isoDate = new Date(v);
                                if (!Number.isNaN(isoDate.getTime())) return `${String(isoDate.getHours()).padStart(2,"0")}:${String(isoDate.getMinutes()).padStart(2,"0")}`;
                            }
                            const m = String(v).match(/\b(\d{1,2}:\d{2})(?:\s*(AM|PM))?\b/i);
                            if (m) return m[0];
                            const n = Number(v);
                            if (Number.isFinite(n) && n > 1000000000) {
                                const d = new Date(n < 10000000000 ? n * 1000 : n);
                                if (!Number.isNaN(d.getTime())) return `${String(d.getHours()).padStart(2,"0")}:${String(d.getMinutes()).padStart(2,"0")}`;
                            }
                        }
                    } catch(e) {}
                    return "";
                }

                function getDate(row) {
                    const months = {
                        "января":1,"февраля":2,"марта":3,"апреля":4,"мая":5,"июня":6,
                        "июля":7,"августа":8,"сентября":9,"октября":10,"ноября":11,"декабря":12,
                        "january":1,"february":2,"march":3,"april":4,"may":5,"june":6,
                        "july":7,"august":8,"september":9,"october":10,"november":11,"december":12,
                        "jan":1,"feb":2,"mar":3,"apr":4,"jun":6,"jul":7,"aug":8,"sep":9,"sept":9,"oct":10,"nov":11,"dec":12
                    };
                    const withDateSource = (value, source) => {
                        try { row.setAttribute("data-max-parser-date-source", source); } catch(e) {}
                        return value;
                    };

                    function dateText(value) {
                        const text = clean(value);
                        if (!text || text.length > 40) return "";
                        // MAX often omits the year in date separators. Treat a
                        // date in the future as the previous year's occurrence
                        // so December 31 is still "yesterday" on January 1.
                        const yearForPastDay = (day, month) => {
                            const now = new Date();
                            const candidate = new Date(now.getFullYear(), month - 1, day);
                            const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
                            return now.getFullYear() - (candidate > today ? 1 : 0);
                        };
                        let m = text.match(/^\s*(\d{1,2})[.\/-](\d{1,2})[.\/-](\d{4})\s*$/);
                        if (m) return `${m[1].padStart(2,"0")}.${m[2].padStart(2,"0")}.${m[3]}`;
                        if (/^\d{4}-\d{2}-\d{2}T/.test(text)) {
                            const absoluteDate = new Date(text);
                            if (!Number.isNaN(absoluteDate.getTime())) return `${String(absoluteDate.getDate()).padStart(2,"0")}.${String(absoluteDate.getMonth()+1).padStart(2,"0")}.${absoluteDate.getFullYear()}`;
                        }
                        m = text.match(/^\s*(\d{1,2})\s+(января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)(?:\s+(\d{4}))?\s*$/i);
                        if (m) return `${m[1].padStart(2,"0")}.${String(months[m[2].toLowerCase()]).padStart(2,"0")}.${m[3] || yearForPastDay(Number(m[1]), months[m[2].toLowerCase()])}`;
                        m = text.match(/^\s*(\d{1,2})\s+(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)(?:,?\s+(\d{4}))?\s*$/i);
                        if (m) return `${m[1].padStart(2,"0")}.${String(months[m[2].toLowerCase()]).padStart(2,"0")}.${m[3] || yearForPastDay(Number(m[1]), months[m[2].toLowerCase()])}`;
                        m = text.match(/^\s*(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+(\d{1,2})(?:,?\s+(\d{4}))?\s*$/i);
                        if (m) return `${String(m[2]).padStart(2,"0")}.${String(months[m[1].toLowerCase()]).padStart(2,"0")}.${m[3] || yearForPastDay(Number(m[2]), months[m[1].toLowerCase()])}`;
                        m = text.match(/^\s*(\d{4})-(\d{2})-(\d{2})(?:T.*)?\s*$/);
                        if (m) return `${m[3]}.${m[2]}.${m[1]}`;
                        if (/^(сегодня|today)$/i.test(text)) {
                            const d = new Date(); return `${String(d.getDate()).padStart(2,"0")}.${String(d.getMonth()+1).padStart(2,"0")}.${d.getFullYear()}`;
                        }
                        if (/^(вчера|yesterday)$/i.test(text)) {
                            const d = new Date(); d.setDate(d.getDate()-1);
                            return `${String(d.getDate()).padStart(2,"0")}.${String(d.getMonth()+1).padStart(2,"0")}.${d.getFullYear()}`;
                        }
                        const numeric = Number(text);
                        if (Number.isFinite(numeric) && numeric >= 1000000000 && numeric <= 2000000000000) {
                            const d = new Date(numeric < 10000000000 ? numeric * 1000 : numeric);
                            if (!Number.isNaN(d.getTime())) return `${String(d.getDate()).padStart(2,"0")}.${String(d.getMonth()+1).padStart(2,"0")}.${d.getFullYear()}`;
                        }
                        return "";
                    }

                    // Абсолютная метка времени конкретного сообщения точнее общего
                    // date-separator ленты: после подгрузки истории separator может
                    // относиться к соседнему дню или остаться от виртуализированной карточки.
                    const absoluteTimestampFallback = [];
                    const addAbsoluteTimestamp = value => {
                        const text = String(value || "").trim();
                        if (/^\d{4}-\d{2}-\d{2}T/.test(text) || /^\d{10,13}$/.test(text)) {
                            absoluteTimestampFallback.push(text);
                        }
                    };
                    ["datetime","data-timestamp","data-created-at","data-time"].forEach(a => {
                        addAbsoluteTimestamp(safeAttr(row,a));
                    });
                    try {
                        row.querySelectorAll("time[datetime],[data-timestamp],[data-created-at],[data-time]").forEach(el => {
                            ["datetime","data-timestamp","data-created-at","data-time"].forEach(a => {
                                addAbsoluteTimestamp(safeAttr(el,a));
                            });
                        });
                    } catch(e) {}
                    for (const v of absoluteTimestampFallback) {
                        const d = dateText(v);
                        if (d) return withDateSource(d,"message_timestamp");
                    }

                    // Some MAX builds place the date capsule inside the .item, while
                    // its data-date attribute can describe a stale recycled element.
                    try {
                        for (const el of row.querySelectorAll('[class*="date" i],[class*="day" i],[class*="capsule" i]')) {
                            if (el.closest && el.closest(".bubbleContent")) continue;
                            const rect=el.getBoundingClientRect();
                            const style=getComputedStyle(el);
                            if(!rect.width||!rect.height||style.display==="none"||style.visibility==="hidden") continue;
                            const d=dateText(clean(el.textContent));
                            if (d) return withDateSource(d,"message_date_capsule");
                        }
                    } catch(e) {}

                    // Prefer the closest visible timeline separator over generic
                    // row attributes, which React can leave behind when recycling
                    // the last message card.
                    try {
                        let capsuleFeed=row.parentElement;
                        for(let i=0;capsuleFeed&&i<10;i++,capsuleFeed=capsuleFeed.parentElement){
                            if(capsuleFeed.querySelectorAll(".item").length>=3) break;
                        }
                        if(capsuleFeed){
                            const rowTop=row.getBoundingClientRect().top;
                            let nearestCapsule=null,nearestCapsuleTop=-Infinity;
                            capsuleFeed.querySelectorAll("*").forEach(el=>{
                                if(row.contains(el)||el.closest?.(".bubbleContent")) return;
                                const value=clean(el.textContent);
                                const parsed=dateText(value);
                                if(!parsed||value.length>40) return;
                                let rect,style;
                                try{style=getComputedStyle(el);if(style.position==="fixed"||style.position==="sticky"||style.display==="none"||style.visibility==="hidden")return;rect=el.getBoundingClientRect();if(!rect.width||!rect.height)return;}catch(e){return;}
                                if(el.parentElement&&clean(el.parentElement.textContent)===value) return;
                                try{
                                    const pos=el.compareDocumentPosition(row);
                                    if(!(pos&Node.DOCUMENT_POSITION_FOLLOWING)) return;
                                    if(rect.bottom<=rowTop+4&&rect.top>nearestCapsuleTop){
                                        nearestCapsule={date:parsed};nearestCapsuleTop=rect.top;
                                    }
                                }catch(e){}
                            });
                            if(nearestCapsule) return withDateSource(nearestCapsule.date,"nearest_date_separator");
                        }
                    } catch(e) {}

                    // Дата внутри самой карточки имеет приоритет над separator-ом.
                    const own = [];
                    const timestampFallback = [];
                    ["data-date","data-day","data-message-date"].forEach(a => {
                        const v = safeAttr(row,a); if (v) own.push(v);
                    });
                    ["datetime","data-created-at","data-timestamp","data-time"].forEach(a => {
                        const v = safeAttr(row,a); if (v) timestampFallback.push(v);
                    });
                    try {
                        row.querySelectorAll("time[datetime],[data-date],[data-day],[data-message-date]").forEach(el => {
                            ["data-date","data-day","data-message-date"].forEach(a => {
                                const v=safeAttr(el,a); if(v) own.push(v);
                            });
                            ["datetime","data-created-at","data-timestamp","data-time"].forEach(a => {
                                const timestamp=safeAttr(el,a); if(timestamp) timestampFallback.push(timestamp);
                            });
                            const t=clean(el.textContent); if(t) own.push(t);
                        });
                    } catch(e) {}
                    for (const v of own) { const d=dateText(v); if(d) return withDateSource(d,"message_date_attribute"); }

                    // Некоторые версии MAX не используют class=data-date у разделителя.
                    // Проверяем атрибуты ближайших элементов на реальную календарную дату.
                    try {
                        const attrs = ["data-date","data-day","data-message-date","title","aria-label"];
                        for (const el of row.querySelectorAll("*")) {
                            for (const a of attrs) {
                                const v = safeAttr(el,a);
                                const d = dateText(v);
                                if (d) return withDateSource(d,"message_date_label");
                            }
                        }
                    } catch(e) {}

                    // Находим именно контейнер ленты, а не body. Это критично:
                    // sticky-копия текущей даты в шапке больше не сможет заменить дату
                    // старого сообщения.
                    let feed = row.parentElement;
                    for (let i=0; feed && i<10; i++, feed=feed.parentElement) {
                        try {
                            if (feed.querySelectorAll(".item").length >= 3) break;
                        } catch(e) {}
                    }
                    if (!feed) feed = row.parentElement || document.body;

                    const markers = [];
                    try {
                        feed.querySelectorAll("*").forEach(el => {
                            if (!el || row.contains(el)) return;
                            // Дата-разделитель MAX может быть капсулой внутри собственного
                            // .item. Отбрасываем текстовые пузырьки, но сохраняем такие метки.
                            if (el.closest && el.closest(".bubbleContent")) return;
                            const text = clean(el.textContent);
                            const parsed = dateText(text);
                            if (!parsed || text.length > 40) return;

                            // Отбрасываем sticky/fixed элементы и элементы шапки.
                            try {
                                const pos = getComputedStyle(el).position;
                                if (pos === "fixed" || pos === "sticky") return;
                            } catch(e) {}

                            // Оставляем только самый внутренний узел с датой.
                            if (el.parentElement && clean(el.parentElement.textContent) === text) return;
                            markers.push({el, date: parsed});
                        });
                    } catch(e) {}

                    // Выбираем ближайший видимый разделитель по вертикальной позиции.
                    // Это защищает от sticky-копий даты и от DOM-обёрток, где порядок узлов
                    // не совпадает с визуальным порядком сообщений.
                    let nearest = null;
                    let nearestTop = -Infinity;
                    let rowTop = 0;
                    try { rowTop = row.getBoundingClientRect().top; } catch(e) {}
                    for (const marker of markers) {
                        try {
                            const pos = marker.el.compareDocumentPosition(row);
                            if (!(pos & Node.DOCUMENT_POSITION_FOLLOWING)) continue;
                            const r = marker.el.getBoundingClientRect();
                            if (r.bottom <= rowTop + 4 && r.top > nearestTop) {
                                nearest = marker;
                                nearestTop = r.top;
                            }
                        } catch(e) {}
                    }
                    if (nearest) return withDateSource(nearest.date,"nearest_date_separator");
                    // Fallback: если карточка вне viewport, используем DOM-порядок,
                    // но только среди не-sticky маркеров.
                    for (const marker of markers) {
                        try {
                            const pos = marker.el.compareDocumentPosition(row);
                            if (pos & Node.DOCUMENT_POSITION_FOLLOWING) nearest = marker;
                        } catch(e) {}
                    }
                    if (nearest) return withDateSource(nearest.date,"dom_order_date_separator");

                    // Иногда разделитель является дочерним элементом wrapper-а,
                    // а wrapper располагается перед row. Поднимаемся по DOM.
                    let node = row;
                    for (let depth=0; node && depth<12; depth++, node=node.parentElement) {
                        let prev = node.previousElementSibling;
                        for (let n=0; prev && n<30; n++, prev=prev.previousElementSibling) {
                            const direct = dateText(clean(prev.textContent));
                            if (direct) return withDateSource(direct,"previous_sibling_date_separator");
                            try {
                                const found = prev.querySelector(
                                    '[data-date],[data-day],[data-message-date],' +
                                    '[class*="date" i],[class*="day" i],[class*="capsule" i]'
                                );
                                if (found) {
                                    const d=dateText(clean(found.textContent));
                                    if(d) return withDateSource(d,"previous_sibling_date_capsule");
                                }
                            } catch(e) {}
                        }
                    }
                    for (const v of timestampFallback) { const d=dateText(v); if(d) return withDateSource(d,"timestamp_fallback"); }
                    return withDateSource("","unresolved");
                }

                const emojiNodeSelectors = [
                    '[class*="emoji" i]', '[class*="animated" i]', '[data-animated-emoji]',
                    '[data-custom-emoji]', '[data-emoji-id]', '[data-emoji-name]', '[data-emoji-code]',
                    '[data-emoji-codepoint]', '[data-codepoint]', '[data-codepoints]', '[data-unicode]',
                    '[data-type*="emoji" i]', '[data-testid*="emoji" i]', '[aria-label*="emoji" i]',
                    '[title*="emoji" i]', '[role="img"]', 'canvas', 'video', 'img[alt]',
                    'img[aria-label]', '[data-emoji]', '[data-emoji-char]', '[data-emoji-text]',
                    '[data-character]', '[data-name]', '[data-icon]'
                ];
                const emojiNodeSelector = emojiNodeSelectors.join(",");

                function emojiClusters(value) {
                    const text = String(value || "");
                    const matches = [];
                    const emojiPoint = cp => (cp >= 0x1F000 && cp <= 0x1FAFF) || (cp >= 0x2600 && cp <= 0x27BF) || (cp >= 0x2194 && cp <= 0x21FF) || (cp >= 0x2300 && cp <= 0x23FF) || (cp >= 0x2B00 && cp <= 0x2BFF) || (cp >= 0x1F1E6 && cp <= 0x1F1FF) || [0x00A9,0x00AE,0x203C,0x2049,0x2122,0x2139,0x24C2,0x3030,0x303D,0x3297,0x3299].includes(cp);
                    try {
                        if (typeof Intl !== "undefined" && Intl.Segmenter) {
                            const segmenter = new Intl.Segmenter(undefined, {granularity:"grapheme"});
                            for (const part of segmenter.segment(text)) {
                                if (Array.from(part.segment).some(char => emojiPoint(char.codePointAt(0))) || /[#*0-9]\uFE0F?\u20E3/.test(part.segment)) {
                                    matches.push(part.segment);
                                }
                            }
                            return matches;
                        }
                    } catch(e) {}
                    const chars = Array.from(text);
                    for (let i = 0; i < chars.length;) {
                        const cp = chars[i].codePointAt(0);
                        if ((cp >= 0x30 && cp <= 0x39) || cp === 0x23 || cp === 0x2A) {
                            let j = i + 1;
                            if (chars[j]?.codePointAt(0) === 0xFE0F) j++;
                            if (chars[j]?.codePointAt(0) === 0x20E3) { matches.push(chars.slice(i, j + 1).join("")); i = j + 1; continue; }
                        }
                        if (cp >= 0x1F1E6 && cp <= 0x1F1FF) {
                            let flag = chars[i++];
                            const next = chars[i]?.codePointAt(0);
                            if (next >= 0x1F1E6 && next <= 0x1F1FF) flag += chars[i++];
                            matches.push(flag); continue;
                        }
                        if (!emojiPoint(cp)) { i++; continue; }
                        let cluster = chars[i++];
                        const consumeModifiers = () => {
                            while (i < chars.length) {
                                const next = chars[i].codePointAt(0);
                                if (next === 0xFE0E || next === 0xFE0F || (next >= 0x1F3FB && next <= 0x1F3FF)) cluster += chars[i++];
                                else break;
                            }
                        };
                        consumeModifiers();
                        while (i < chars.length && chars[i].codePointAt(0) === 0x200D) {
                            cluster += chars[i++];
                            if (i < chars.length) { cluster += chars[i++]; consumeModifiers(); }
                        }
                        while (i < chars.length && chars[i].codePointAt(0) >= 0xE0020 && chars[i].codePointAt(0) <= 0xE007F) cluster += chars[i++];
                        matches.push(cluster);
                    }
                    return matches;
                }

                function cleanMessageText(value) {
                    return String(value || "")
                        .replace(/\r\n?/g, "\n")
                        .split("\n")
                        .map(line => line.replace(/[^\S\n]+/g, " ").trim())
                        .join("\n")
                        .replace(/\n{3,}/g, "\n\n")
                        .trim();
                }

                function emojiValueFromElement(el) {
                    if (!el) return "";
                    const textAttrs = ["alt", "data-emoji", "data-emoji-char", "data-emoji-text", "data-text", "data-unicode", "aria-label", "title", "data-emoji-name", "data-custom-emoji"];
                    for (const attr of textAttrs) {
                        const found = emojiClusters(safeAttr(el, attr));
                        if (found.length) return found.join("");
                    }
                    const codeAttrs = ["data-codepoint", "data-codepoints", "data-emoji-code", "data-emoji-codepoint"];
                    for (const attr of codeAttrs) {
                        const tokens = safeAttr(el, attr).match(/(?:U\+|0x)?[0-9a-f]{4,6}/gi) || [];
                        const decoded = tokens.map(token => parseInt(token.replace(/^(?:U\+|0x)/i, ""), 16))
                            .filter(cp => cp >= 0x2000 && cp <= 0x1FAFF)
                            .map(cp => String.fromCodePoint(cp));
                        if (decoded.length) return emojiClusters(decoded.join("")).join("");
                    }
                    const mediaNodes = [el, ...Array.from(el.querySelectorAll("img,video,canvas,source"))];
                    for (const mediaNode of mediaNodes) {
                        let src = mediaNode.currentSrc || mediaNode.src || safeAttr(mediaNode, "src") || safeAttr(mediaNode, "data-src") || safeAttr(mediaNode, "data-emoji-url") || safeAttr(mediaNode, "data-animation-url") || "";
                        if (!src) {
                            try {
                                const match = String(getComputedStyle(mediaNode).backgroundImage || "").match(/url\(["']?(.*?)["']?\)/i);
                                if (match) src = match[1];
                            } catch(e) {}
                        }
                        const tokens = String(src).match(/(?:U\+|0x|emoji[=_-]|codepoint[=_-])([0-9a-f]{4,6})|(?:^|[\/_-])((?:1f|26|27)[0-9a-f]{2,4})(?=$|[\/_-])/gi) || [];
                        const decoded = [];
                        for (const token of tokens) {
                            const hexes = token.match(/[0-9a-f]{4,6}/gi) || [];
                            for (const hex of hexes) {
                                const cp = parseInt(hex, 16);
                                if (cp >= 0x2000 && cp <= 0x1FAFF) decoded.push(String.fromCodePoint(cp));
                            }
                        }
                        if (decoded.length) return emojiClusters(decoded.join("")).join("");
                    }
                    return "";
                }

                function getOwnContent(row) {
                    const pollSelector = "[data-testid*='poll' i],[data-testid*='survey' i],[data-testid*='quiz' i],[class*='poll' i],[data-type*='poll' i],[class*='survey' i],[data-type*='survey' i],[class*='quiz' i],[data-poll],[data-poll-id],[aria-label*='poll' i],[aria-label*='опрос' i]";
                    try {
                        const bubble = row.querySelector(".bubbleContent");
                        if (!bubble) return {text:"", links:[], emojiTexts:[]};
                        const clone = bubble.cloneNode(true);
                        const reactionSelectors = [
                            '[class*="reaction" i]', '[data-testid*="reaction" i]',
                            '[data-reaction]', '[data-reaction-id]', '[data-reaction-count]',
                            '[aria-label*="reaction" i]', '[title*="reaction" i]',
                            '[aria-label*="реакц" i]', '[title*="реакц" i]'
                        ].join(",");
                        try { clone.querySelectorAll(reactionSelectors).forEach(el => el.remove()); } catch(e) {}
                        [
                            ".header", ".meta", "button.mark",
                            '[class*="reply" i]', '[class*="quoted" i]', '[class*="quote" i]', pollSelector
                        ].forEach(selector => {
                            try { clone.querySelectorAll(selector).forEach(el => el.remove()); } catch(e) {}
                        });
                        // Link cards are UI previews, not part of the author's
                        // message. Strip their title/description/coordinate
                        // text while preserving the URL written in the bubble.
                        const linkPreviewSelectors = [
                            '[class*="preview" i]', '[data-testid*="preview" i]',
                            '[aria-label*="preview" i]', '[aria-label*="предпросмотр" i]',
                            '[class*="webpage" i]', '[class*="web-page" i]',
                            '[class*="link-card" i]', '[data-testid*="webpage" i]',
                        ].join(",");
                        try {
                            clone.querySelectorAll(linkPreviewSelectors).forEach(el => {
                                if (!clone.contains(el)) return;
                                const source = el.matches('a[href]') ? el : el.querySelector('a[href]');
                                const href = source ? safeAttr(source, 'href') : '';
                                if (!/^https?:/i.test(href)) {
                                    el.remove();
                                    return;
                                }
                                const alreadyInMessage = Array.from(clone.querySelectorAll('a[href]')).some(anchor =>
                                    anchor !== source && !el.contains(anchor) && safeAttr(anchor, 'href') === href
                                );
                                if (alreadyInMessage) {
                                    el.remove();
                                    return;
                                }
                                const keptLink = document.createElement('a');
                                keptLink.setAttribute('href', href);
                                keptLink.textContent = /maps\.google\.|google\.[^/]+\/maps|yandex\.[^/]+\/maps|2gis/i.test(href)
                                    ? `Карта: ${href}` : href;
                                el.replaceWith(keptLink);
                            });
                        } catch(e) {}
                        // Some MAX builds render a webpage card without preview
                        // classes or test ids. Detect that card from its domain,
                        // rich title/description text and thumbnail while keeping
                        // the URL that the author actually posted.
                        try {
                            for (const anchor of [...clone.querySelectorAll('a[href]')]) {
                                if (!clone.contains(anchor)) continue;
                                const href = safeAttr(anchor, 'href');
                                if (!/^https?:/i.test(href)) continue;
                                let host = '';
                                try { host = new URL(href, location.href).hostname.replace(/^www\./i, '').toLowerCase(); }
                                catch(e) { continue; }
                                if (!host) continue;
                                let card = null;
                                let cardTextLength = Infinity;
                                // Scan sibling subtrees too: MAX often puts the
                                // author's plain URL and its preview in separate
                                // nodes under the same message bubble.
                                for (const node of [...clone.querySelectorAll('*')]) {
                                    const text = String(node.innerText || node.textContent || '')
                                        .replace(/\s+/g, ' ').trim();
                                    const lowered = text.toLowerCase();
                                    const hasDomain = lowered.includes(host);
                                    const includesTypedUrl = lowered.includes(href.toLowerCase());
                                    const hasThumbnail = !!node.querySelector(
                                        'img,picture,video,canvas,[style*="background-image" i]'
                                    );
                                    const hasRichCardText = text.length >= 80;
                                    if (
                                        hasDomain && !includesTypedUrl &&
                                        (hasThumbnail || hasRichCardText) &&
                                        text.length < cardTextLength
                                    ) {
                                        card = node;
                                        cardTextLength = text.length;
                                    }
                                }
                                if (!card) continue;
                                const sameUrlOutsideCard = [...clone.querySelectorAll('a[href]')].some(existing =>
                                    !card.contains(existing) && safeAttr(existing, 'href') === href
                                );
                                if (sameUrlOutsideCard) {
                                    card.remove();
                                } else {
                                    const keptLink = document.createElement('a');
                                    keptLink.setAttribute('href', href);
                                    keptLink.textContent = href;
                                    card.replaceWith(keptLink);
                                }
                            }
                        } catch(e) {}
                        // MAX's map card may not have a semantic preview class;
                        // retain its direct URL while dropping the card's title,
                        // coordinates, and thumbnail from extracted message text.
                        try {
                            for (const anchor of [...clone.querySelectorAll('a[href]')]) {
                                const href = safeAttr(anchor, 'href');
                                if (!/maps\.google\.|google\.[^/]+\/maps|yandex\.[^/]+\/maps/i.test(href)) continue;
                                let node = anchor;
                                let card = null;
                                for (let depth = 0; node && node !== clone && depth < 6; depth++, node = node.parentElement) {
                                    const meta = `${safeAttr(node, 'class')} ${safeAttr(node, 'data-testid')} ${safeAttr(node, 'aria-label')}`;
                                    if (/preview|кар|map|location|карта|геопозиц/i.test(meta) &&
                                        node.querySelector('img,picture,canvas,[style*="background-image" i]')) {
                                        card = node;
                                        break;
                                    }
                                }
                                if (card && card !== clone) {
                                    const alreadyInMessage = Array.from(clone.querySelectorAll('a[href]')).some(existing =>
                                        !card.contains(existing) && safeAttr(existing, 'href') === href
                                    );
                                    if (alreadyInMessage) {
                                        card.remove();
                                    } else {
                                        const keptLink = document.createElement('a');
                                        keptLink.setAttribute('href', href);
                                        keptLink.textContent = `Карта: ${href}`;
                                        card.replaceWith(keptLink);
                                    }
                                }
                            }
                        } catch(e) {}
                        clone.querySelectorAll(".link").forEach(el => {
                            if (!el.matches("a[href]") && !el.querySelector("a[href]")) el.remove();
                        });

                        const emojiTexts = getEmojiTexts(clone);
                        const emojiQueue = emojiTexts.slice();
                        const candidates = Array.from(clone.querySelectorAll(emojiNodeSelector));
                        const consume = value => {
                            for (const emoji of emojiClusters(value)) {
                                const index = emojiQueue.indexOf(emoji);
                                if (index >= 0) emojiQueue.splice(index, 1);
                            }
                        };
                        for (const el of candidates) {
                            if (!clone.contains(el)) continue;
                            const meta = `${safeAttr(el, "class")} ${safeAttr(el, "data-testid")} ${safeAttr(el, "data-type")} ${safeAttr(el, "aria-label")} ${safeAttr(el, "alt")} ${safeAttr(el, "title")}`;
                            if (/sticker|стикер/i.test(meta)) continue;
                            let parent = el.parentElement;
                            let insideSticker = false;
                            for (; parent && parent !== clone; parent = parent.parentElement) {
                                if (/sticker|стикер/i.test(`${safeAttr(parent, "class")} ${safeAttr(parent, "data-testid")} ${safeAttr(parent, "data-type")}`)) { insideSticker = true; break; }
                            }
                            if (insideSticker) continue;
                            const hasNestedEmoji = candidates.some(child => {
                                if (child === el || !el.contains(child)) return false;
                                const childMeta = `${safeAttr(child, "class")} ${safeAttr(child, "data-testid")} ${safeAttr(child, "data-type")} ${safeAttr(child, "aria-label")} ${safeAttr(child, "alt")} ${safeAttr(child, "title")}`;
                                if (/sticker|стикер/i.test(childMeta)) return false;
                                return /emoji|эмодзи|emoticon|smiley|custom.?emoji/i.test(childMeta) ||
                                    emojiClusters(childMeta).length > 0 || child.hasAttribute("data-animated-emoji") ||
                                    ["data-custom-emoji", "data-emoji-id", "data-emoji-name", "data-codepoint", "data-codepoints", "data-emoji-code", "data-emoji-codepoint"].some(attr => child.hasAttribute(attr));
                            });
                            if (hasNestedEmoji) continue;
                            const visibleText = String(el.textContent || "");
                            if (visibleText.trim()) {
                                consume(visibleText);
                                continue;
                            }
                            const hasEmojiMetadata = /emoji|эмодзи|emoticon|smiley|custom.?emoji/i.test(meta) ||
                                emojiClusters(meta).length > 0 || el.hasAttribute("data-animated-emoji") ||
                                ["data-custom-emoji", "data-emoji-id", "data-emoji-name", "data-codepoint", "data-codepoints", "data-emoji-code", "data-emoji-codepoint"].some(attr => el.hasAttribute(attr));
                            if (!hasEmojiMetadata) continue;
                            const emoji = emojiValueFromElement(el) || emojiQueue[0] || "";
                            if (!emoji) continue;
                            el.replaceWith(document.createTextNode(emoji));
                            consume(emoji);
                        }

                        const blockTags = /^(?:DIV|P|LI|UL|OL|BLOCKQUOTE|PRE|SECTION|ARTICLE)$/;
                        const blockBreak = "\uE000";
                        const explicitBreak = "\uE001";
                        const emojiBlockStart = "\uE002";
                        const emojiBlockEnd = "\uE003";
                        const flatten = node => {
                            if (node.nodeType === 3) return node.nodeValue || "";
                            if (node.nodeType !== 1) return "";
                            if (node.tagName === "BR") return explicitBreak;
                            const inner = Array.from(node.childNodes).map(flatten).join("");
                            if (!blockTags.test(node.tagName)) return inner;
                            const visibleInner = inner.replace(/[\uE000-\uE003]/g, "").trim();
                            const visibleEmojis = emojiClusters(visibleInner);
                            const nonEmojiRemainder = visibleEmojis.reduce(
                                (value, emoji) => value.split(emoji).join(""), visibleInner
                            ).replace(/[\s\uFE0E\uFE0F\u200D\u20E3]/g, "");
                            if (visibleInner && visibleEmojis.length && !nonEmojiRemainder) {
                                return `${emojiBlockStart}${inner}${emojiBlockEnd}`;
                            }
                            return `${blockBreak}${inner}${blockBreak}`;
                        };
                        const flattenText = node => cleanMessageText(
                            flatten(node)
                                .replace(new RegExp(`${emojiBlockEnd}${blockBreak}*${emojiBlockStart}`, "g"), " ")
                                .replace(new RegExp(`${blockBreak}*${emojiBlockStart}([\\s\\S]*?)${emojiBlockEnd}${blockBreak}*`, "g"), "$1 ")
                                .replace(/[\uE000\uE001]/g, "\n")
                        );
                        const links = Array.from(clone.querySelectorAll("a[href]")).map(anchor => {
                            let url = safeAttr(anchor, "href");
                            try { url = new URL(url, location.href).href; } catch(e) {}
                            return {text:flattenText(anchor), url};
                        }).filter(link => link.text && /^(?:https?:\/\/|tg:|mailto:|tel:)/i.test(link.url));
                        return {text:flattenText(clone), links, emojiTexts};
                    } catch(e) {
                        return {text:"", links:[], emojiTexts:[]};
                    }
                }

                function getOwnText(row) {
                    return getOwnContent(row).text;
                }

                function getEmojiTexts(row) {
                    const out = [];
                    const seenElements = new WeakSet();
                    function add(value, nodeSeen) {
                        const s = clean(value);
                        if (!s) return;
                        const matches = emojiClusters(s);
                        for (const emoji of matches) {
                            if (!nodeSeen.has(emoji)) { nodeSeen.add(emoji); out.push(emoji); }
                        }
                    }
                    function addCodepoints(value, nodeSeen) {
                        const raw=String(value||'').trim(); if(!raw) return;
                        const explicit=raw.match(/(?:U\+|0x)[0-9a-f]{4,6}/gi)||[];
                        const parts=[...explicit.map(p=>p.replace(/^(?:U\+|0x)/i,'')),...raw.split(/[^0-9a-f]+/i).filter(p=>/^[0-9a-f]{4,6}$/i.test(p)&&/\d/.test(p))]; if(!parts.length) return;
                        const chars=[];
                        for(const token of parts){ try { if(!/\d/.test(token)) continue; const n=parseInt(token,16); if(n>=0x2000&&n<=0x1FAFF) chars.push(String.fromCodePoint(n)); } catch(e){} }
                        if(chars.length) add(chars.join(''), nodeSeen);
                    }

                    const selectorText = emojiNodeSelector;
                    function hasNestedEmojiNode(el) {
                        try {
                            return Array.from(el.querySelectorAll(selectorText)).some(child => {
                                const meta = `${safeAttr(child,"class")} ${safeAttr(child,"data-type")} ${safeAttr(child,"data-testid")} ${safeAttr(child,"aria-label")} ${safeAttr(child,"title")} ${safeAttr(child,"data-emoji")} ${safeAttr(child,"data-emoji-char")} ${safeAttr(child,"data-emoji-name")} ${safeAttr(child,"data-custom-emoji")}`.toLowerCase();
                                const hint = `${safeAttr(child,"alt")} ${safeAttr(child,"aria-label")} ${safeAttr(child,"title")} ${safeAttr(child,"data-emoji")} ${safeAttr(child,"data-emoji-char")} ${safeAttr(child,"data-emoji-text")}`;
                                if (/sticker|стикер/.test(meta)) return false;
                                return /emoji|эмодзи|animated|emoticon|smiley|custom.?emoji/.test(meta) ||
                                    emojiClusters(hint).length > 0;
                            });
                        } catch(e) { return false; }
                    }
                    function insideSticker(el) {
                        for (let node=el; node; node=node.parentElement) {
                            const meta=`${safeAttr(node,"class")} ${safeAttr(node,"data-type")} ${safeAttr(node,"data-testid")} ${safeAttr(node,"aria-label")} ${safeAttr(node,"title")}`;
                            if (/sticker|стикер/i.test(meta)) return true;
                        }
                        return false;
                    }
                    try {
                            row.querySelectorAll(selectorText).forEach(el => {
                                if (seenElements.has(el)) return;
                                if (insideSticker(el)) return;
                                // MAX renders one emoji as nested .emojis/.emoji/image nodes.
                                // Read the innermost matching node once; separate sibling emoji
                                // nodes remain separate so intentional repeats are preserved.
                                if (hasNestedEmojiNode(el)) return;
                                seenElements.add(el);
                                const nodeSeen = new Set();
                                const emeta = `${safeAttr(el,"class")} ${safeAttr(el,"data-type")} ${safeAttr(el,"data-testid")} ${safeAttr(el,"aria-label")} ${safeAttr(el,"title")} ${safeAttr(el,"data-custom-emoji")} ${safeAttr(el,"data-emoji-id")} ${safeAttr(el,"data-emoji-name")}`.toLowerCase();
                                if (/sticker|стикер/.test(emeta)) return;
                                add(safeAttr(el,"alt"),nodeSeen); add(safeAttr(el,"aria-label"),nodeSeen); add(safeAttr(el,"title"),nodeSeen);
                                add(safeAttr(el,"data-emoji"),nodeSeen); add(safeAttr(el,"data-emoji-char"),nodeSeen); add(safeAttr(el,"data-emoji-text"),nodeSeen); add(safeAttr(el,"data-emoji-name"),nodeSeen); add(safeAttr(el,"data-emoji-alias"),nodeSeen); add(safeAttr(el,"data-custom-emoji"),nodeSeen); add(safeAttr(el,"data-text"),nodeSeen); addCodepoints(safeAttr(el,"data-codepoint"),nodeSeen); addCodepoints(safeAttr(el,"data-codepoints"),nodeSeen); addCodepoints(safeAttr(el,"data-unicode"),nodeSeen); addCodepoints(safeAttr(el,"data-emoji-code"),nodeSeen); addCodepoints(safeAttr(el,"data-emoji-codepoint"),nodeSeen); addCodepoints(safeAttr(el,"data-code"),nodeSeen); addCodepoints(safeAttr(el,"data-custom-emoji"),nodeSeen); addCodepoints(safeAttr(el,"data-emoji-id"),nodeSeen); addCodepoints(safeAttr(el,"data-emoji-name"),nodeSeen); add(el.textContent,nodeSeen);
                                for (const pseudo of ["::before","::after"]) {
                                    try {
                                        const pseudoText=String(getComputedStyle(el,pseudo).content||"").replace(/^["']|["']$/g,"");
                                        if (pseudoText&&pseudoText!=="none"&&pseudoText!=="normal") add(pseudoText,nodeSeen);
                                    } catch(e) {}
                                }
                                const emeta2 = `${safeAttr(el,"class")} ${safeAttr(el,"data-type")} ${safeAttr(el,"data-testid")} ${safeAttr(el,"role")} ${safeAttr(el,"data-name")} ${safeAttr(el,"data-icon")} ${safeAttr(el,"data-custom-emoji")} ${safeAttr(el,"data-emoji-id")} ${safeAttr(el,"data-emoji-name")}`.toLowerCase();
                                if (/emoji|эмодзи|animated/.test(emeta2) || el.hasAttribute("data-custom-emoji") || el.hasAttribute("data-emoji-id") || el.hasAttribute("data-emoji-name")) {
                                    add(el.textContent,nodeSeen);
                                    for (const pseudo of ["::before","::after"]) {
                                        try {
                                            const pseudoText=String(getComputedStyle(el,pseudo).content||"").replace(/^["']|["']$/g,"");
                                            if (pseudoText&&pseudoText!=="none"&&pseudoText!=="normal") add(pseudoText,nodeSeen);
                                        } catch(e) {}
                                    }
                                    try {
                                        const html = String(el.outerHTML || "");
                                        add(html,nodeSeen);
                                        const mediaNodes = [el, ...Array.from(el.querySelectorAll("img,video,canvas,source"))];
                                        for (const mediaNode of mediaNodes) {
                                            let mediaSrc = (mediaNode.currentSrc || mediaNode.src || "") || safeAttr(mediaNode,"src") || safeAttr(mediaNode,"current-src") || safeAttr(mediaNode,"data-src") || safeAttr(mediaNode,"data-image-url") || safeAttr(mediaNode,"data-media-url") || safeAttr(mediaNode,"data-emoji-url") || safeAttr(mediaNode,"data-animation-url") || "";
                                            if (!mediaSrc) {
                                                try {
                                                    const bg=getComputedStyle(mediaNode).backgroundImage||"";
                                                    const bgMatch=bg.match(/url\(["']?(.*?)["']?\)/i);
                                                    if(bgMatch) mediaSrc=bgMatch[1];
                                                } catch(e) {}
                                            }
                                            if (!mediaSrc) continue;
                                            const tokens = mediaSrc.match(/(?:u[+_-]|emoji[_-]?|codepoint[_-]?)([0-9a-f]{4,6})(?:[_-]([0-9a-f]{4,6}))?|(?:^|[\/_-])((?:1f|26|27)[0-9a-f]{2,4})(?:[_-]((?:1f|26|27)[0-9a-f]{2,4}))?/gi) || [];
                                            for (const token of tokens) {
                                                const cleaned = token.replace(/^[^0-9a-f]+/i, "");
                                                addCodepoints(cleaned,nodeSeen);
                                            }
                                        }
                                        const hexes = html.match(/(?:U\\+|0x|\\\\u\\{|&#x)([0-9a-f]{4,6})\\}?;?/gi) || [];
                                        for (const token of hexes) addCodepoints(token,nodeSeen);
                                        const decs = html.match(/&#(\\d{4,7});/g) || [];
                                        for (const token of decs) {
                                            const m = token.match(/\\d+/);
                                            if (m) { try { const n=Number(m[0]); if(n>=0x2000&&n<=0x1FAFF) add(String.fromCodePoint(n),nodeSeen); } catch(e) {} }
                                        }
                                    } catch(e) {}
                                }
                            });
                    } catch(e) {}
                    return out;
                }

                function isLinkPreviewMedia(el, row) {
                    try {
                        let node = el;
                        for (let depth = 0; node && node !== row && depth < 9; depth++, node = node.parentElement) {
                            const meta = `${safeAttr(node,"class")} ${safeAttr(node,"data-testid")} ${safeAttr(node,"aria-label")} ${safeAttr(node,"title")}`;
                            const hasAsset = Boolean(node.querySelector(
                                "img,picture,canvas,video,[style*='background-image' i]"
                            ));
                            if (!hasAsset) continue;
                            const hasLink = Array.from(node.querySelectorAll("a[href]")).some(anchor =>
                                /^https?:/i.test(safeAttr(anchor,"href"))
                            );
                            const mapAnchor = node.matches("a[href]") &&
                                /maps\.google\.|google\.[^/]+\/maps|yandex\.[^/]+\/maps|2gis/i.test(safeAttr(node,"href"));
                            const hasMapLink = Array.from(node.querySelectorAll("a[href]")).some(anchor =>
                                /maps\.google\.|google\.[^/]+\/maps|yandex\.[^/]+\/maps|2gis/i.test(safeAttr(anchor,"href"))
                            );
                            const semanticCard = /link[-_\s]?(?:preview|card)|web[-_\s]?page|preview[-_\s]?card|map[-_\s]?(?:preview|card)|location[-_\s]?(?:preview|card)/i.test(meta);
                            const genericPreview = /preview|предпросмотр/i.test(meta) && hasLink;
                            if (mapAnchor || (hasMapLink && semanticCard) || (hasLink && (semanticCard || genericPreview))) return true;
                        }
                    } catch(e) {}
                    return false;
                }

                function getImageCandidateCount(row, excludedBlock = null) {
                    // Count the same logical image sources that will actually be
                    // downloaded. Counting every srcset rendition inflated this
                    // value and made thumbnails look like separate attachments.
                    return getImageUrls(row, excludedBlock).length;
                }

                function getEmojiImageUrls(row, excludedBlock = null) {
                    const out=[]; const seen=new Set();
                    const add=u=>{ if(!u||typeof u!=='string'||u.startsWith('data:')) return; if(!seen.has(u)){seen.add(u);out.push(u);} };
                    const emojiMeta = el => {
                        const parts=[]; let n=el;
                        for(let d=0;n&&d<8;d++,n=n.parentElement){
                            parts.push(safeAttr(n,'class'),safeAttr(n,'data-testid'),safeAttr(n,'aria-label'),safeAttr(n,'alt'),
                                safeAttr(n,'title'),safeAttr(n,'data-type'),safeAttr(n,'role'),safeAttr(n,'data-emoji'),
                                safeAttr(n,'data-emoji-char'),safeAttr(n,'data-emoji-text'),safeAttr(n,'data-animated-emoji'),
                                safeAttr(n,'data-custom-emoji'),safeAttr(n,'data-emoji-id'),safeAttr(n,'data-emoji-name'),
                                safeAttr(n,'data-codepoint'),safeAttr(n,'data-codepoints'),safeAttr(n,'data-unicode'));
                        }
                        return parts.join(' ').toLowerCase();
                    };
                    const onlyEmojiLabel = value => {
                        let text = clean(String(value || ""));
                        const emojis = emojiClusters(text);
                        if (!emojis.length) return false;
                        for (const emoji of emojis) text = text.split(emoji).join("");
                        return !text.replace(/[\s\uFE0E\uFE0F\u200D]/g, "");
                    };
                    row.querySelectorAll('img,video,canvas,[role="img"],[class*="emoji" i],[class*="animated" i],[data-type*="emoji" i],[data-testid*="emoji" i],[data-emoji],[data-emoji-char],[data-animated-emoji],[data-custom-emoji],[data-emoji-id],[data-emoji-name],[data-emoji-code],[data-emoji-codepoint],[data-codepoint],[data-codepoints],[data-unicode]').forEach(el=>{
                        if (isExcludedMessageMedia(el, excludedBlock)) return;
                        if (isLinkPreviewMedia(el, row)) return;
                        const meta=emojiMeta(el);
                        if(/sticker|стикер/.test(meta)) return;
                        if(/avatar|userpic|profile|favicon|spacer|blank/i.test(meta)) return;
                        const explicitEmoji=/(emoji|эмодзи|animated.?emoji|custom.?emoji|emoticon|smiley)/i.test(meta)
                            || /(?:^|\s)(?:U\+|0x)?[0-9a-f]{4,6}(?:[-,\s]+(?:U\+|0x)?[0-9a-f]{4,6})*(?:$|\s)/i.test(meta);
                        let glyphEmoji=false;
                        for(let n=el,d=0;n&&d<8&&!glyphEmoji;d++,n=n.parentElement){
                            glyphEmoji=['alt','aria-label','title','data-emoji','data-emoji-char','data-emoji-text'].some(attr=>onlyEmojiLabel(safeAttr(n,attr)));
                        }
                        if(!explicitEmoji&&!glyphEmoji) return;
                        const attrs=['src','current-src','data-src','data-image-url','data-media-url','data-emoji-url','data-animation-url','data-original','data-original-src'];
                        for(const a of attrs){ const v=(a==='src'&&el.currentSrc)?el.currentSrc:safeAttr(el,a); if(/^(https?:|blob:)/i.test(v)) add(v); }
                        const srcset=safeAttr(el,'srcset')||safeAttr(el,'data-srcset');
                        if(srcset) srcset.split(',').map(item=>item.trim().split(/\s+/)[0]).forEach(add);
                        try{ const bg=getComputedStyle(el).backgroundImage||''; const m=bg.match(/url\(["']?(.*?)["']?\)/i); if(m) add(m[1]); }catch(e){}
                    });
                    return out;
                }

                function getImageUrls(row, excludedBlock = null) {
                    const images = [];
                    const imageCandidateGroups = [];
                    const seen = new Set();
                    function add(src) {
                        if (!src || typeof src !== "string") return;
                        src = src.trim();
                        if (!src || src.startsWith("data:")) return;
                        try {
                            if (src.startsWith("//")) src = location.protocol + src;
                            else if (src.startsWith("/")) src = new URL(src, location.href).href;
                        } catch(e) {}
                        if (!seen.has(src)) { seen.add(src); images.push(src); }
                    }
                    function metaOf(el) {
                        return `${safeAttr(el,"class")} ${safeAttr(el,"data-testid")} ${safeAttr(el,"aria-label")} ${safeAttr(el,"alt")} ${safeAttr(el,"title")} ${safeAttr(el,"data-type")} ${safeAttr(el,"role")}`.toLowerCase();
                    }
                    function isEmojiNode(el, includeSmallHeuristic = true) {
                        let node = el;
                        let stickerSeen = false;
                        for (let depth=0; node && depth<8; depth++, node=node.parentElement) {
                            const meta = metaOf(node);
                            if (/sticker|стикер/.test(meta)) stickerSeen = true;
                            if (!stickerSeen && /(^|[ _:-])emoji([ _:-]|$)|animated.?emoji|эмодзи|emoticon|smiley|custom.?emoji/.test(meta)) return true;
                            try {
                                const hint = safeAttr(node,"alt")||safeAttr(node,"aria-label")||safeAttr(node,"title")||safeAttr(node,"data-text")||safeAttr(node,"data-emoji")||"";
                                if (!stickerSeen && /[\u2600-\u27BF\u{1F000}-\u{1FAFF}]/u.test(hint)) return true;
                            } catch(e) {}
                        }
                        if (stickerSeen || !includeSmallHeuristic) return false;
                        // Маленькая картинка без caption чаще всего является визуальным emoji.
                        try {
                            const r=el.getBoundingClientRect();
                            if (r.width>0 && r.height>0 && r.width<=96 && r.height<=96) return true;
                        } catch(e) {}
                        return false;
                    }
                    function validUrl(value) {
                        let url = String(value || "").trim();
                        if (!/^(?:https?:|blob:|\/\/|\/)/i.test(url)) return "";
                        try {
                            if (url.startsWith("//")) url = location.protocol + url;
                            else if (url.startsWith("/")) url = new URL(url, location.href).href;
                        } catch(e) {}
                        return url;
                    }
                    function srcsetChoice(value) {
                        let best = "";
                        let bestScore = -1;
                        for (const entry of String(value || "").split(",")) {
                            const parts = entry.trim().split(/\s+/);
                            const url = validUrl(parts[0]);
                            if (!url) continue;
                            const descriptor = String(parts[1] || "");
                            const width = descriptor.match(/^(\d+(?:\.\d+)?)w$/i);
                            const density = descriptor.match(/^(\d+(?:\.\d+)?)x$/i);
                            const score = width ? Number(width[1]) : density ? Number(density[1]) * 1000 : 1;
                            if (score > bestScore) { best = url; bestScore = score; }
                        }
                        return {url:best, score:bestScore};
                    }
                    function chooseImageUrls(img) {
                        const ranked = [];
                        const addRanked = (value, score) => {
                            const url = validUrl(value);
                            if (url) ranked.push({url, score});
                        };
                        // Prefer MAX's explicit original/download URLs, then the
                        // largest responsive image, and only then the visible src.
                        for (const attr of ["data-original", "data-original-src", "data-full-size", "data-full-src", "data-download-url", "data-file-url", "data-attachment-url", "data-content-url"]) {
                            addRanked(safeAttr(img, attr), 100000);
                        }
                        for (let node = img.parentElement, depth = 1; node && node !== row && depth <= 4; node = node.parentElement, depth++) {
                            // A wrapper shared by several photos can carry a URL for
                            // another attachment. Trust wrapper variants only when
                            // this wrapper belongs to exactly this image.
                            const wrappedImages = node.querySelectorAll("img");
                            if (wrappedImages.length !== 1 || wrappedImages[0] !== img) break;
                            for (const attr of ["data-original", "data-original-src", "data-full-size", "data-full-src", "data-download-url", "data-file-url", "data-attachment-url", "data-content-url", "data-photo-url", "data-image-url"]) {
                                addRanked(safeAttr(node, attr), 39000 - depth);
                            }
                        }
                        const anchor = img.closest("a[href]");
                        if (anchor && !isExcludedMessageMedia(anchor, excludedBlock) && !isLinkPreviewMedia(anchor, row)) {
                            const href = safeAttr(anchor, "href");
                            const meta = `${metaOf(anchor)} ${href}`;
                            if (/\.(?:jpe?g|png|gif|webp|bmp|avif)(?:[?#].*)?$/i.test(href) || /^blob:/i.test(href) || /(photo|image|media|attachment|picture|фото|изображ|картин)/i.test(meta)) {
                                addRanked(href, 95000);
                            }
                        }
                        const responsive = [];
                        const addSrcset = value => {
                            for (const entry of String(value || "").split(",")) {
                                const parts = entry.trim().split(/\s+/);
                                const url = validUrl(parts[0]);
                                if (!url) continue;
                                const descriptor = String(parts[1] || "");
                                const width = descriptor.match(/^(\d+(?:\.\d+)?)w$/i);
                                const density = descriptor.match(/^(\d+(?:\.\d+)?)x$/i);
                                const score = width ? Number(width[1]) : density ? Number(density[1]) * 1000 : 1;
                                if (!responsive.some(item => item.url === url)) responsive.push({url, score});
                            }
                        };
                        addSrcset(safeAttr(img, "srcset") || safeAttr(img, "data-srcset"));
                        const picture = img.closest("picture");
                        if (picture) {
                            for (const source of picture.querySelectorAll("source")) {
                                if (isExcludedMessageMedia(source, excludedBlock) || isLinkPreviewMedia(source, row)) continue;
                                addSrcset(safeAttr(source, "srcset") || safeAttr(source, "data-srcset"));
                            }
                        }
                        if (responsive.length) {
                            responsive.sort((a, b) => b.score - a.score);
                            responsive.forEach(item =>
                                addRanked(item.url, 50000 + Math.max(0, item.score) * 10)
                            );
                        }
                        for (const attr of ["data-photo-url", "data-image-url", "data-media-url", "data-src", "data-lazy-src", "data-photo", "data-image"]) {
                            addRanked(safeAttr(img, attr), 40000);
                        }
                        addRanked(img.currentSrc, 30000);
                        addRanked(safeAttr(img, "src") || img.src, 20000);
                        ranked.sort((a, b) => b.score - a.score);
                        const unique = [];
                        const urls = new Set();
                        for (const item of ranked) {
                            if (!urls.has(item.url)) { urls.add(item.url); unique.push(item.url); }
                            if (unique.length >= 16) break;
                        }
                        // The visible image anchors the identity of this group.
                        // Other URLs are accepted only after comparing their pixels.
                        const visible = validUrl(img.currentSrc) || validUrl(safeAttr(img, "src"));
                        return visible ? [visible, ...unique.filter(url => url !== visible)].slice(0, 16) : unique;
                    }
                    try {
                        row.querySelectorAll("img").forEach(img => {
                            if (isExcludedMessageMedia(img, excludedBlock)) return;
                            if (img.closest("video, audio")) return;
                            if (isLinkPreviewMedia(img, row)) return;
                            const meta = metaOf(img);
                            if (/avatar|userpic|profile|favicon|spacer|blank/.test(meta)) return;
                            if (isEmojiNode(img)) return;
                            // Treat each rendered image as one attachment. MAX can
                            // expose thumbnail, responsive and original URLs at once;
                            // sending all of them made one photo appear several times.
                            const imageCandidates = chooseImageUrls(img);
                            const imageUrl = imageCandidates[0] || "";
                            if (imageUrl) {
                                add(imageUrl);
                                imageCandidateGroups.push(imageCandidates);
                            }
                            // Если URL нет, только тогда требуем заметный размер.
                            const rect = img.getBoundingClientRect();
                            if (!imageUrl && (rect.width < 12 || rect.height < 12)) return;
                        });
                    } catch(e) {}
                    try {
                        row.querySelectorAll("picture source, source").forEach(el => {
                            if (isExcludedMessageMedia(el, excludedBlock) || isLinkPreviewMedia(el, row)) return;
                            if (el.closest("video, audio")) return;
                            if (el.parentElement && el.parentElement.querySelector("img")) return;
                            const meta = metaOf(el);
                            if (/avatar|userpic|profile|favicon|emoji|animated.?emoji|эмодзи/.test(meta) || isEmojiNode(el, false)) return;
                            const choice = srcsetChoice(safeAttr(el,"srcset") || safeAttr(el,"data-srcset"));
                            if (choice.url) add(choice.url);
                            else add(safeAttr(el,"data-original") || safeAttr(el,"data-src") || safeAttr(el,"src") || el.src);
                        });
                    } catch(e) {}
                    try {
                        row.querySelectorAll("*").forEach(el => {
                            if (isExcludedMessageMedia(el, excludedBlock)) return;
                            if (isLinkPreviewMedia(el, row)) return;
                            const meta = metaOf(el);
                            if (/avatar|userpic|profile|favicon|emoji|animated.?emoji|эмодзи/.test(meta) || isEmojiNode(el, false)) return;
                            // An image's descendants/wrappers are handled by its
                            // <img>; do not rediscover a different thumbnail URL
                            // from every node surrounding that same photo.
                            if (el.querySelector && el.querySelector("img")) return;
                            let dataUrl = "";
                            for (const attr of ["data-original", "data-original-src", "data-full-size", "data-full-src", "data-download-url", "data-file-url", "data-attachment-url", "data-content-url", "data-photo-url", "data-image-url", "data-media-url", "data-image", "data-photo", "data-src", "data-lazy-src"]) {
                                dataUrl = validUrl(safeAttr(el, attr));
                                if (dataUrl) break;
                            }
                            let candidates = [];
                            const style = safeAttr(el,"style");
                            const sm = style && style.match(/url\([\"']?(.*?)[\"']?\)/i);
                            if (sm) candidates.push(sm[1]);
                            try {
                                const bg = getComputedStyle(el).backgroundImage || "";
                                const bm = bg.match(/url\([\"']?(.*?)[\"']?\)/i);
                                if (bm) candidates.push(bm[1]);
                            } catch(e) {}
                            const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : {width:0,height:0};
                            // У MAX анимированный стикер может быть CSS background-image, без img/src.
                            if (rect.width >= 40 && rect.height >= 40 &&
                                /(photo|image|media|attachment|picture|sticker|стикер|фото|изображ|картин)/i.test(meta)) {
                                const backgroundUrl = candidates.map(validUrl).find(Boolean) || "";
                                if (!dataUrl && backgroundUrl) dataUrl = backgroundUrl;
                            }
                            if (dataUrl) add(dataUrl);
                        });
                    } catch(e) {}
                    try {
                        row.querySelectorAll("a[href]").forEach(a => {
                            if (isExcludedMessageMedia(a, excludedBlock)) return;
                            if (isLinkPreviewMedia(a, row)) return;
                            if (a.querySelector("img")) return;
                            const href = safeAttr(a,"href");
                            const meta = metaOf(a);
                            if (/avatar|userpic|profile|favicon/.test(meta) || isEmojiNode(a)) return;
                            if (/\.(?:jpe?g|png|gif|webp|bmp)(?:[?#].*)?$/i.test(href) || /^blob:/i.test(href) || /(photo|image|media|attachment|picture|фото|изображ|картин)/i.test(meta)) add(href);
                        });
                    } catch(e) {}
                    images.candidateGroups = imageCandidateGroups;
                    return images;
                }

                function extractFilename(text) {
                    const match = clean(text).match(
                        /([^<>:"/\\|?*]{1,220}\.(?:pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|txt|rtf|odt|ods|odp))/i
                    );
                    if (!match) return "";
                    return match[1].trim().replace(
                        /^(?:PDF|DOCX?|XLSX?|PPTX?|ZIP|RAR|TXT|RTF|ODT|ODS|ODP)\s+/i,
                        ""
                    ).trim();
                }

                function getFileNodes(row) {
                    return row.querySelectorAll(
                        "a[href], button, [role='button'], " +
                        "[data-url], [data-href], [data-download-url], " +
                        "[data-file-url], [data-src], [data-link]"
                    );
                }


                function getRichAttachments(row, excludedBlock = null) {
                    const out = [];
                    const seen = new Set();
                    function push(type, url, filename, extra = {}) {
                        if (!url) return null;
                        url = String(url).trim();
                        if (!url || url.startsWith("data:")) return null;
                        const key = `${type}|${url}`;
                        if (seen.has(key)) return out.find(item => item.type === type && item.url === url) || null;
                        seen.add(key);
                        const attachment = {type, url, filename: filename || "", ...extra};
                        out.push(attachment);
                        return attachment;
                    }
                    function classify(meta, tag) {
                        meta = String(meta || "").toLowerCase();
                        if (/video.?note|videonote|кружок|кружочек|round.?video|roundvideo/.test(meta)) return "video_note";
                        if (/voice|voice.?message|voice_message|голосов|аудиосообщ/.test(meta)) return "voice";
                        if (/emoji|эмодзи|animated.?emoji/.test(meta) && !/sticker|стикер/.test(meta)) return "emoji";
                        if (tag === "video" || /(^|[ _-])video(?:[ _-]|message|$)|movie|mp4/.test(meta)) return "video";
                        if (tag === "audio" || /(^|[ _-])audio([ _-]|$)|ogg|opus|m4a|mp3/.test(meta)) return "audio";
                        if (/sticker/.test(meta)) return "image";
                        return "document";
                    }
                    function isEmojiAttachment(el) {
                        let node = el;
                        let sticker = false;
                        let emoji = false;
                        for (let depth = 0; node && depth < 8; depth++, node = node.parentElement) {
                            const meta = `${safeAttr(node,"class")} ${safeAttr(node,"data-testid")} ${safeAttr(node,"aria-label")} ${safeAttr(node,"alt")} ${safeAttr(node,"title")} ${safeAttr(node,"data-type")}`;
                            if (/sticker|стикер/i.test(meta)) sticker = true;
                            if (/(?:^|[ _:-])emoji(?:[ _:-]|$)|animated.?emoji|эмодзи|emoticon|smiley|custom.?emoji/i.test(meta)) emoji = true;
                            const codepoints = ["data-codepoint", "data-codepoints", "data-unicode", "data-emoji-id"]
                                .map(attr => safeAttr(node, attr)).join(" ");
                            if (/(?:^|\s)(?:U\+|0x)?[0-9a-f]{4,6}(?:[-,\s]+(?:U\+|0x)?[0-9a-f]{4,6})*(?:$|\s)/i.test(codepoints)) emoji = true;
                            for (const attr of ["alt", "aria-label", "title", "data-emoji", "data-emoji-char", "data-emoji-text"]) {
                                const label = clean(safeAttr(node, attr));
                                let remainder = label;
                                for (const glyph of emojiClusters(label)) remainder = remainder.split(glyph).join("");
                                if (label && emojiClusters(label).length && !remainder.replace(/[\s\uFE0E\uFE0F\u200D\u20E3]/g, "")) emoji = true;
                            }
                        }
                        return emoji && !sticker;
                    }
                    function candidate(el) {
                        let u = getCandidateUrl(el);
                        if (!u) u = safeAttr(el,"src") || safeAttr(el,"current-src") || safeAttr(el,"data-src") ||
                            safeAttr(el,"data-video-url") || safeAttr(el,"data-audio-url") || safeAttr(el,"data-voice-url") ||
                            safeAttr(el,"data-media-url") || safeAttr(el,"data-sticker-url") || safeAttr(el,"data-url") || safeAttr(el,"data-href");
                        return u;
                    }
                    // One video element may expose the same clip through <video>,
                    // several <source> nodes and MAX's data-* attributes. Keep the
                    // URL candidates together so they remain one attachment.
                    const mediaOwners = Array.from(row.querySelectorAll("video, audio"))
                        .filter(el => !isExcludedMessageMedia(el, excludedBlock));
                    const videoOwnerAttachments = new Map();
                    mediaOwners.forEach(el => {
                        if (isLinkPreviewMedia(el, row) || isEmojiAttachment(el)) return;
                        const tagName = String(el.tagName || "").toLowerCase();
                        try {
                            const rect = el.getBoundingClientRect();
                            const style = getComputedStyle(el);
                            if (style.display === "none" || style.visibility === "hidden") return;
                            if (tagName === "video" && (!rect.width || !rect.height)) return;
                        } catch(e) {}
                        const mediaTag = tagName;
                        const sourceUrls = [];
                        const addSourceUrl = value => {
                            const valueText = String(value || "").trim();
                            if (/^(https?:|blob:)/i.test(valueText) && !sourceUrls.includes(valueText)) sourceUrls.push(valueText);
                        };
                        // currentSrc can be MAX's playback rendition. Prefer explicit
                        // original/download URLs and source tags before currentSrc.
                        for (const attr of ["data-original", "data-original-src", "data-download-url", "data-file-url",
                            "data-attachment-url", "data-content-url", "data-video-url", "data-media-url", "href"]) {
                            addSourceUrl(safeAttr(el, attr));
                        }
                        let parent = el.parentElement;
                        for (let depth = 0; parent && depth < 5; depth++, parent = parent.parentElement) {
                            if (isExcludedMessageMedia(parent, excludedBlock)) break;
                            if (excludedBlock && parent.contains(excludedBlock)) break;
                            // Stay inside this media's wrapper. A message row can hold
                            // several attachments; its download links must not become
                            // alternate sources for every video in that row.
                            if (parent.querySelectorAll("video, audio").length !== 1) break;
                            for (const attr of ["data-original", "data-original-src", "data-download-url", "data-file-url",
                                "data-attachment-url", "data-content-url", "data-video-url", "data-media-url"]) {
                                addSourceUrl(safeAttr(parent, attr));
                            }
                            try {
                                parent.querySelectorAll('a[download],a[aria-label*="download" i],a[title*="download" i],a[aria-label*="скачать" i],a[title*="скачать" i]').forEach(link => {
                                    addSourceUrl(safeAttr(link, "data-download-url"));
                                    addSourceUrl(safeAttr(link, "href"));
                                });
                            } catch(e) {}
                        }
                        try {
                            const sourceQuality = source => {
                                const attrs = ["data-width", "width", "data-height", "height", "data-bitrate", "bitrate", "data-quality", "label"];
                                const meta = attrs.map(attr => safeAttr(source, attr)).join(" ") + " " + safeAttr(source, "src");
                                const width = Number(safeAttr(source, "data-width") || safeAttr(source, "width") || 0);
                                const height = Number(safeAttr(source, "data-height") || safeAttr(source, "height") || 0);
                                let score = width > 0 && height > 0 ? width * height : 0;
                                const resolution = meta.match(/(?:^|[^\d])(\d{3,4})\s*p(?:[^\d]|$)/i);
                                if (resolution) score = Math.max(score, Number(resolution[1]) ** 2 * 16 / 9);
                                const bitrate = meta.match(/(\d{3,7})\s*(?:kbps|kbit|bps)/i);
                                if (bitrate) {
                                    const value = Number(bitrate[1]);
                                    score = Math.max(score, /kbps|kbit/i.test(bitrate[0]) ? value * 1000 : value);
                                }
                                return score;
                            };
                            const sources = Array.from(el.querySelectorAll("source"))
                                .sort((left, right) => sourceQuality(right) - sourceQuality(left));
                            sources.forEach(source => {
                                addSourceUrl(safeAttr(source, "data-original"));
                                addSourceUrl(safeAttr(source, "src"));
                                addSourceUrl(source.src);
                                addSourceUrl(safeAttr(source, "data-src"));
                            });
                        } catch(e) {}
                        try { addSourceUrl(el.currentSrc); } catch(e) {}
                        addSourceUrl(safeAttr(el, "src"));
                        const url = sourceUrls[0] || "";
                        let meta = "";
                        for (let node = el, depth = 0; node && depth < 8; node = node.parentElement, depth++) {
                            meta += ` ${safeAttr(node,"class")} ${safeAttr(node,"data-testid")} ${safeAttr(node,"aria-label")} ${safeAttr(node,"data-type")} ${safeAttr(node,"role")}`;
                        }
                        const duration = Number.isFinite(Number(el.duration)) && Number(el.duration) > 0
                            ? Number(el.duration) : 0;
                        const poster = mediaTag === "video"
                            ? (safeAttr(el, "poster") || (typeof el.poster === "string" ? el.poster : "")) : "";
                        if (url) {
                            const attachment = push(classify(meta, mediaTag), url, safeAttr(el,"download") || safeAttr(el,"data-filename") || "", {duration, poster, source_urls:sourceUrls});
                            if (tagName === "video" && attachment) videoOwnerAttachments.set(el, attachment);
                        }
                    });
                    function addAttachmentOrVideoSource(el, type, url, filename) {
                        if (url) {
                            const addAlternative = ownerVideo => {
                                if (!ownerVideo) return false;
                                let ownerAttachment = videoOwnerAttachments.get(ownerVideo);
                                if (!ownerAttachment) {
                                    let ownerMeta = "";
                                    for (let node = ownerVideo, depth = 0; node && depth < 8; node = node.parentElement, depth++) {
                                        ownerMeta += ` ${safeAttr(node,"class")} ${safeAttr(node,"data-testid")} ${safeAttr(node,"aria-label")} ${safeAttr(node,"data-type")} ${safeAttr(node,"role")}`;
                                    }
                                    let ownerType = classify(ownerMeta, "video");
                                    if (ownerType !== "video_note") ownerType = "video";
                                    const duration = Number.isFinite(Number(ownerVideo.duration)) && Number(ownerVideo.duration) > 0
                                        ? Number(ownerVideo.duration) : 0;
                                    const poster = safeAttr(ownerVideo, "poster") || "";
                                    ownerAttachment = push(ownerType, url, filename, {duration, poster, source_urls:[url]});
                                    if (ownerAttachment) videoOwnerAttachments.set(ownerVideo, ownerAttachment);
                                    return Boolean(ownerAttachment);
                                }
                                if (!Array.isArray(ownerAttachment.source_urls)) ownerAttachment.source_urls = [ownerAttachment.url];
                                if (!ownerAttachment.source_urls.includes(url)) {
                                    ownerAttachment.source_urls.splice(Math.min(1, ownerAttachment.source_urls.length), 0, url);
                                }
                                if (!ownerAttachment.filename && filename) ownerAttachment.filename = filename;
                                return true;
                            };
                            if (el.querySelectorAll) {
                                const containedVideos = el.querySelectorAll("video");
                                if (containedVideos.length === 1 && addAlternative(containedVideos[0])) return;
                            }
                            if (type === "video" || type === "video_note") {
                                let node = el.parentElement;
                                for (let depth = 0; node && depth < 4; depth++, node = node.parentElement) {
                                    const videos = node.querySelectorAll ? node.querySelectorAll("video") : [];
                                    const meta = `${safeAttr(node,"class")} ${safeAttr(node,"data-testid")} ${safeAttr(node,"aria-label")} ${safeAttr(node,"data-type")}`;
                                    if (videos.length === 1 && /video|media|player|attachment/i.test(meta) &&
                                        addAlternative(videos[0])) return;
                                }
                            }
                        }
                        push(type, url, filename || "");
                    }
                    const elements = row.querySelectorAll(
                        "[data-video-url], [data-audio-url], [data-voice-url], [data-media-url], [data-sticker-url], " +
                        "[data-video], [data-audio], [data-voice], [data-media], [data-voice-message], [data-video-note]"
                    );
                    elements.forEach(el => {
                        // Attributes nested in an actual media element are alternate
                        // URLs for that same clip, already handled above.
                        if (isExcludedMessageMedia(el, excludedBlock)) return;
                        if (isLinkPreviewMedia(el, row) || (el.closest && el.closest("video, audio"))) return;
                        if (isEmojiAttachment(el)) return;
                        const meta = `${safeAttr(el,"class")} ${safeAttr(el,"data-testid")} ${safeAttr(el,"aria-label")} ${safeAttr(el,"data-type")} ${safeAttr(el,"role")}`;
                        const url = candidate(el);
                        const explicitVideoUrl = safeAttr(el,"data-video-url") || safeAttr(el,"data-video") || safeAttr(el,"data-video-note");
                        const attachmentType = explicitVideoUrl
                            ? classify(`${meta} video`, String(el.tagName || "").toLowerCase())
                            : classify(meta, String(el.tagName || "").toLowerCase());
                        if (url) addAttachmentOrVideoSource(
                            el, attachmentType, url,
                            safeAttr(el,"download") || safeAttr(el,"data-filename") || ""
                        );
                    });
                    // Некоторые версии MAX держат медиа в div/span как background-image.
                    row.querySelectorAll("div,span,a,canvas").forEach(el => {
                        if (isExcludedMessageMedia(el, excludedBlock)) return;
                        if (isLinkPreviewMedia(el, row) || isEmojiAttachment(el)) return;
                        const meta = `${safeAttr(el,"class")} ${safeAttr(el,"data-testid")} ${safeAttr(el,"aria-label")} ${safeAttr(el,"data-type")} ${safeAttr(el,"role")}`;
                        if (!/(video|voice|audio|круж|голос|sticker|media)/i.test(meta)) return;
                        if (el.closest && el.closest("video, audio")) return;
                        const wantedType = classify(meta, String(el.tagName || "").toLowerCase());
                        if ((wantedType === "video" || wantedType === "video_note") && out.some(item => item.type === "video" || item.type === "video_note")) return;
                        let url = candidate(el);
                        if (!url) {
                            try {
                                const bg = getComputedStyle(el).backgroundImage;
                                const m = bg && bg.match(/url\(["']?(.*?)["']?\)/);
                                if (m) url = m[1];
                            } catch(e) {}
                        }
                        if (url) push(classify(meta, String(el.tagName || "").toLowerCase()), url, safeAttr(el,"data-filename") || "");
                    });
                    // Sticker/emoji-картинки теперь обрабатываются как image в getImageUrls.
                    // Не добавляем их вторично как sticker, чтобы не получить дубль.
                    // Дополнительный fallback: некоторые MAX-карточки хранят видео/voice URL
                    // в произвольных data-* атрибутах контейнера.
                    row.querySelectorAll("*").forEach(el => {
                        if (isExcludedMessageMedia(el, excludedBlock)) return;
                        if (isEmojiAttachment(el)) return;
                        const meta = `${safeAttr(el,"class")} ${safeAttr(el,"data-testid")} ${safeAttr(el,"aria-label")} ${safeAttr(el,"data-type")} ${safeAttr(el,"role")}`;
                        if (!/(video|voice|audio|круж|голос|media|videonote|video-note)/i.test(meta)) return;
                        if (el.closest && el.closest("video, audio")) return;
                        const wantedType = classify(meta, String(el.tagName || "").toLowerCase());
                        if ((wantedType === "video" || wantedType === "video_note") && out.some(item => item.type === "video" || item.type === "video_note")) return;
                        const url = candidate(el);
                        if (url) push(classify(meta, String(el.tagName || "").toLowerCase()), url, safeAttr(el,"data-filename") || "");
                    });
                    // MAX может показывать только длительность 00:01, а URL видео/voice
                    // лежит у одного из ближайших родителей. Ищем такой URL до 6 уровней вверх.
                    try {
                        let hasVideoAttachment = out.some(item => item.type === "video" || item.type === "video_note");
                        row.querySelectorAll("*").forEach(el => {
                            if (isExcludedMessageMedia(el, excludedBlock)) return;
                            const t = clean(el.textContent);
                            if (!/^\d{1,2}:\d{2}$/.test(t)) return;
                            let node = el;
                            for (let depth = 0; node && depth < 6; depth++, node = node.parentElement) {
                                const meta = `${safeAttr(node,"class")} ${safeAttr(node,"data-testid")} ${safeAttr(node,"aria-label")} ${safeAttr(node,"data-type")} ${safeAttr(node,"role")}`;
                                const url = candidate(node);
                                if (url && /(video|voice|audio|круж|голос|message)/i.test(meta)) {
                                    const type = classify(meta, String(node.tagName || "").toLowerCase());
                                    if (!((type === "video" || type === "video_note") && hasVideoAttachment)) {
                                        push(type, url, safeAttr(node,"data-filename") || "");
                                        if (type === "video" || type === "video_note") hasVideoAttachment = true;
                                    }
                                    break;
                                }
                            }
                        });
                    } catch(e) {}
                    return out;
                }

                function getSpecialContent(row, messageRow=null) {
                    const result = {location:null, poll:null, contact:null};
                    const outerRow = messageRow || row.closest(".item") || row;

                    // Геопозиция.
                    try {
                        const nodes = row.querySelectorAll(
                            "[data-latitude][data-longitude],[data-lat][data-lng]," +
                            "[data-latitude][data-long],[class*='location' i],[class*='map' i]"
                        );
                        for (const el of nodes) {
                            const lat = safeAttr(el,"data-latitude") || safeAttr(el,"data-lat");
                            const lon = safeAttr(el,"data-longitude") || safeAttr(el,"data-long") || safeAttr(el,"data-lng");
                            if (lat && lon && isFinite(Number(lat)) && isFinite(Number(lon))) {
                                result.location = {latitude:Number(lat), longitude:Number(lon), title:"", url:""};
                                break;
                            }
                        }
                        if (!result.location) {
                            for (const a of row.querySelectorAll("a[href]")) {
                                const href = safeAttr(a,"href");
                                if (!/yandex\.(?:ru|com)\/maps|maps\.google|2gis/i.test(href)) continue;
                                let m = href.match(/[?&]ll=(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)/i);
                                if (!m) m = href.match(/(?:lat|latitude)=(-?\d+(?:\.\d+)?).*?(?:lon|lng|longitude)=(-?\d+(?:\.\d+)?)/i);
                                if (m) {
                                    if (/yandex\.(?:ru|com)\/maps/i.test(href) && /[?&]ll=/i.test(href)) {
                                        result.location = {latitude:Number(m[2]), longitude:Number(m[1]), title:"", url:href};
                                    } else {
                                        result.location = {latitude:Number(m[1]), longitude:Number(m[2]), title:"", url:href};
                                    }
                                    break;
                                }
                            }
                        }
                        // MAX иногда оставляет только ссылку/атрибут без явных data-lat/data-lng.
                        if (!result.location) {
                            const attrNames = ["href","data-url","data-href","data-map-url","data-location","data-coordinates","aria-label","title"];
                            for (const el of row.querySelectorAll("*") ) {
                                for (const an of attrNames) {
                                    const v = safeAttr(el, an);
                                    if (!v) continue;
                                    let m = String(v).match(/[?&]ll=(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)/i);
                                    if (m) { result.location={latitude:Number(m[2]),longitude:Number(m[1]),title:"",url:(an === "href" ? String(v) : "")}; break; }
                                    m = String(v).match(/(?:lat|latitude)[=:](-?\d+(?:\.\d+)?)[^\d-]+(?:lon|lng|longitude)[=:](-?\d+(?:\.\d+)?)/i);
                                    if (m) { result.location={latitude:Number(m[1]),longitude:Number(m[2]),title:"",url:(an === "href" ? String(v) : "")}; break; }
                                    m = String(v).match(/geo:(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)/i);
                                    if (m) { result.location={latitude:Number(m[1]),longitude:Number(m[2]),title:"",url:""}; break; }
                                }
                                if (result.location) break;
                            }
                        }
                        if (!result.location && /open yandex maps|открыть yandex maps/i.test(clean(row.innerText))) {
                            for (const el of row.querySelectorAll("*")) {
                                const values = [safeAttr(el,"href"), safeAttr(el,"data-url"), safeAttr(el,"data-href"), safeAttr(el,"data-map-url"), safeAttr(el,"data-location"), safeAttr(el,"data-coordinates")];
                                for (const v of values) {
                                    const m = String(v || "").match(/[?&]ll=(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)/i);
                                    if (m) { result.location={latitude:Number(m[2]),longitude:Number(m[1]),title:"",url:String(v)}; break; }
                                }
                                if (result.location) break;
                            }
                        }
                        // Даже без координат сохраняем прямую ссылку на Yandex Maps.
                        if (!result.location && /open yandex maps|открыть yandex maps/i.test(clean(row.innerText))) {
                            for (const el of row.querySelectorAll("a[href],button,[role='button'],[data-url],[data-href],[data-map-url]")) {
                                const values = [safeAttr(el,"href"),safeAttr(el,"data-url"),safeAttr(el,"data-href"),safeAttr(el,"data-map-url")];
                                for (const v of values) {
                                    if (/https?:\/\/yandex\.(?:ru|com)\/maps/i.test(String(v || ""))) {
                                        result.location={latitude:null,longitude:null,title:"",url:String(v)};
                                        break;
                                    }
                                }
                                if (result.location) break;
                            }
                        }
                    } catch(e) {}

                    // Опрос. Название определяем отдельно от вариантов и служебных чисел MAX.
                    try {
                        const pollSelector = "[data-testid*='poll' i],[data-testid*='survey' i],[data-testid*='quiz' i],[class*='poll' i],[data-type*='poll' i],[class*='survey' i],[data-type*='survey' i],[class*='quiz' i],[data-poll],[data-poll-id],[aria-label*='poll' i],[aria-label*='опрос' i]";
                        let poll = row.matches?.(pollSelector) ? row : row.querySelector(pollSelector);
                        if (!poll && outerRow !== row) {
                            poll = outerRow.matches?.(pollSelector) ? outerRow : outerRow.querySelector(pollSelector);
                        }
                        if (poll) {
                            const cleanPollLine = s => clean(String(s || "")).replace(/^[⚪⚫▫•]+\s*/u, "").replace(/\s+/g, " ").trim();
                            const multiSelectMeta = /^(?:select one or multiple answers|select one or more answers|select multiple answers|выберите один или несколько (?:вариантов )?ответов)(?:\s*[:.]?\s*\d+)?$/i;
                            const isPollMetaLine = s => multiSelectMeta.test(cleanPollLine(s)) || /^(?:\d+\s+voted|voted\s+\d+|\d+\s+(?:person|people)\s+voted|(?:проголосовал(?:и|о)?\s+)?\d+\s+голосующ(?:ий|их)|select an answer|выберите(?:\s+вариант)?\s+ответ(?:а)?|голосовать|vote|ответить|проголосовать|show results|показать результаты(?: опроса)?|poll ended\b.*|опрос заверш[её]н\b.*|total votes?\b.*|всего голосов?\b.*)$/i.test(cleanPollLine(s));
                            const serviceOnly = /^(?:select one or multiple answers|select one or more answers|select multiple answers|выберите один или несколько (?:вариантов )?ответов|select an answer|выберите(?:\s+вариант)?\s+ответ(?:а)?|голосовать|vote|ответить|проголосовать|show results|показать результаты(?: опроса)?)(?:\b|$)/i;
                            const rawPollText = String(poll.innerText || poll.textContent || "");
                            const activePoll = /select\s+an\s+answer|choose\s+an\s+answer|выберите\s+(?:вариант\s+)?ответ(?:а)?/i.test(rawPollText);
                            const flatPollVotesMatch = rawPollText.match(/(?:^|\s)(\d+)\s*(?:votes?|голос(?:а|ов)?)(?=$|[\s.,;])/i);
                            const options = [];
                            const addOption = (rawValue, attrVoteValue="", isExplicitOption=false) => {
                                let value = cleanPollLine(rawValue);
                                if (!value || serviceOnly.test(value) || isPollMetaLine(value)) return;
                                let votes = null;
                                // Результат MAX иногда склеен в одну строку:
                                // "Вариант . 2 votes, 100%. Ваш выбор".
                                // Число перед процентом — голоса; отметки выбора/победителя не часть названия.
                                value = value.replace(/\s+(?:your choice|ваш выбор|winner|победитель|you voted|вы проголосовали|selected)(?=$|[\s.,;:]).*$/i, "");
                                let result = value.match(/^(.*?)\s*[.,]\s*(\d+)\s*[,;]\s*\d+(?:[.,]\d+)?\s*%.*$/i);
                                if (result) {
                                    value = cleanPollLine(result[1]);
                                    votes = Number(result[2]);
                                }
                                // Убираем процент/полосу результата прежде, чем разбираем
                                // счетчик "2 votes", иначе хвост процента мешает распознаванию.
                                value = value.replace(/\s*[,;·|]?\s*\d+(?:[.,]\d+)?\s*%.*$/, "").trim();
                                // Сначала явный формат "Название: 2" или "Название . 2 votes".
                                let m = value.match(/^(.*?)\s*:\s*(\d+)\s*$/);
                                if (m) {
                                    value = cleanPollLine(m[1]);
                                    votes = Math.max(Number(votes) || 0, Number(m[2]));
                                } else if (votes == null) {
                                    m = value.match(/^(.*?)[\s.,]+(\d+)\s*(?:votes?|голос(?:а|ов)?)$/i);
                                    if (m) {
                                        value = cleanPollLine(m[1]);
                                        votes = Number(m[2]);
                                    } else {
                                        const av = String(attrVoteValue || "");
                                        const avm = av.match(/(?:^|\s)(\d+)\s*(?:votes?|голос(?:а|ов)?)?/i);
                                        if (avm) votes = Number(avm[1]);
                                    }
                                }
                                value = value.replace(/[\s.,;:]+$/, "").trim();
                                value = value.replace(/^\s*[-•▫]+\s*/, "").trim();
                                if (!value || serviceOnly.test(value)) return;
                                // Некоторые версии MAX отдают все варианты одной строкой:
                                // "1 вариант 2 вариант ... 7 вариант: 0". Делим только
                                // последовательную нумерацию от 1, чтобы не резать обычные фразы.
                                const numberedPattern = /(?:^|\s)(\d{1,2})[.)]?\s+/g;
                                const numberedMarkers = [];
                                let numberedMatch;
                                while ((numberedMatch = numberedPattern.exec(value)) !== null) {
                                    numberedMarkers.push({
                                        number:Number(numberedMatch[1]),
                                        start:numberedMatch.index + numberedMatch[0].search(/\d/),
                                    });
                                }
                                if (numberedMarkers.length >= 3 && numberedMarkers.length <= 30 &&
                                    numberedMarkers.every((marker, index) => marker.number === index + 1)) {
                                    numberedMarkers.forEach((marker, index) => {
                                        const end = index + 1 < numberedMarkers.length ? numberedMarkers[index + 1].start : value.length;
                                        const label = cleanPollLine(value.slice(marker.start, end)).replace(/[\s.,;:]+$/, "").trim();
                                        if (!label) return;
                                        const optionVotes = index === numberedMarkers.length - 1 && votes != null ? votes : 0;
                                        const existing = options.find(x => String(x.text || "").toLowerCase() === label.toLowerCase());
                                        if (!existing) options.push({text:label, votes:optionVotes, explicit:isExplicitOption});
                                        else {
                                            existing.votes = Math.max(Number(existing.votes) || 0, optionVotes);
                                            existing.explicit = existing.explicit || isExplicitOption;
                                        }
                                    });
                                    return;
                                }
                                const numberedAnswerSequence = value.match(/((?:(?:ответ|answer)\s+\d+)(?:\s+(?:ответ|answer)\s+\d+)+)$/i);
                                if (numberedAnswerSequence) {
                                    const labels = numberedAnswerSequence[1].match(/(?:ответ|answer)\s+\d+/gi) || [];
                                    labels.forEach((label, index) => {
                                        const optionVotes = index === labels.length - 1 && votes != null ? votes : 0;
                                        const existing = options.find(x => String(x.text || "").toLowerCase() === label.toLowerCase());
                                        if (!existing) {
                                            options.push({text:label, votes:optionVotes, explicit:isExplicitOption});
                                        } else {
                                            existing.votes = Math.max(Number(existing.votes) || 0, optionVotes);
                                            existing.explicit = existing.explicit || isExplicitOption;
                                        }
                                    });
                                    return;
                                }
                                const capitalizedChoices = value.split(/\s+(?=[A-ZА-ЯЁ])/u);
                                if (capitalizedChoices.length >= 4) {
                                    capitalizedChoices.forEach((rawLabel, index) => {
                                        let label = cleanPollLine(rawLabel).replace(/^[\s.,;:]+|[\s.,;:]+$/g, "");
                                        let optionVotes = index === capitalizedChoices.length - 1 && votes != null ? votes : 0;
                                        const inlineCount = label.match(/^(.*?)\s*:\s*(\d+)$/);
                                        if (inlineCount) {
                                            label = cleanPollLine(inlineCount[1]);
                                            optionVotes = Number(inlineCount[2]);
                                        }
                                        if (!label) return;
                                        const existing = options.find(x => String(x.text || "").toLowerCase() === label.toLowerCase());
                                        if (!existing) {
                                            options.push({text:label, votes:optionVotes, explicit:isExplicitOption});
                                        } else {
                                            existing.votes = Math.max(Number(existing.votes) || 0, optionVotes);
                                            existing.explicit = existing.explicit || isExplicitOption;
                                        }
                                    });
                                    return;
                                }
                                if (/^\d+$/.test(value) && !isExplicitOption) return;
                                if (/^(option|вариант|вариант ответа|название)$/i.test(value)) return;
                                if (/^(?:\d+\s+voted|voted\s+\d+|\d+\s+(?:person|people)\s+voted)$/i.test(value)) return;
                                const existing = options.find(x => String(x.text || "").toLowerCase() === value.toLowerCase());
                                if (!existing) {
                                    options.push({text:value, votes, explicit:isExplicitOption});
                                } else {
                                    if (votes != null) existing.votes = votes;
                                    existing.explicit = existing.explicit || isExplicitOption;
                                }
                            };

                            const optionSelector = "[data-option],[class*='option' i],[class*='answer' i],[data-testid*='option' i],[role='radio'],[role='option'],button,[role='button']";
                            const explicitNodes = Array.from(poll.querySelectorAll(optionSelector)).filter(node => {
                                const ownText = cleanPollLine(node.innerText || node.textContent);
                                if (!ownText) return false;
                                const semanticOption = node.matches("[data-option],[class*='option' i],[class*='answer' i],[data-testid*='option' i],[role='radio'],[role='option']");
                                if (isPollMetaLine(ownText) || (!semanticOption && /^\d+(?:\s+(?:votes?|голос(?:а|ов)?))?$/i.test(ownText))) return false;
                                if (!semanticOption && !/[^\s\d]/.test(ownText)) return false;
                                // Prefer the innermost option node when MAX nests label spans
                                // inside a clickable answer; this avoids parsing the same row twice.
                                return !Array.from(node.querySelectorAll(optionSelector)).some(child =>
                                    cleanPollLine(child.innerText || child.textContent) === ownText
                                );
                            });
                            explicitNodes.forEach(node => addOption(node.innerText || node.textContent, safeAttr(node,"data-votes") || safeAttr(node,"data-count") || safeAttr(node,"aria-label"), true));

                            const pollStateNodes = [poll, outerRow, ...Array.from(outerRow.querySelectorAll(
                                "[data-status],[data-state],[data-poll-status],[class*='closed' i],[class*='ended' i],[class*='finished' i]"
                            ))];
                            const pollStateMetadata = pollStateNodes.map(el => [
                                safeAttr(el,"data-status"), safeAttr(el,"data-state"),
                                safeAttr(el,"data-poll-status"), safeAttr(el,"class"),
                                safeAttr(el,"data-testid"), safeAttr(el,"aria-label"), safeAttr(el,"title")
                            ].join(" ")).join(" ");
                            // "Show results" is not a closed state; require an explicit end marker.
                            const closedText = /(?:poll|survey)\s+(?:is\s+)?(?:closed|ended|finished|completed)|(?:опрос\s+(?:закрыт|заверш[её]н)|голосование\s+(?:закрыто|завершено))/i
                                .test(`${rawPollText} ${outerRow.innerText || ""}`);
                            const closedState = /(?:^|[\s_-])(?:closed|ended|finished|completed|закрыт|закрыто|заверш[её]н|завершено)(?:$|[\s_-])|(?:is|poll)(?:closed|ended|finished|completed)/i
                                .test(pollStateMetadata);
                            const closedAttribute = pollStateNodes.some(el =>
                                ["data-closed","data-ended","data-finished","data-completed"].some(attr =>
                                    /^(?:true|1|yes)$/i.test(safeAttr(el, attr))
                                )
                            );
                            const isClosed = closedText || closedState || closedAttribute;
                            const rawLines = rawPollText.split(/\n+/).map(cleanPollLine).filter(Boolean);
                            let aggregateVotes = null;
                            for (const line of rawLines) {
                                // A flattened MAX result line contains every option. It is
                                // parsed as a whole below; never treat it as one option here.
                                if (/\d+\s*(?:votes?|голос(?:а|ов)?)\s*[,;]\s*\d+(?:[.,]\d+)?\s*%/iu.test(line)) continue;
                                if (/^\d+$/.test(line)) {
                                    const n=Number(line);
                                    if (n>=0 && n<=1000000) aggregateVotes=n;
                                }
                                if (/votes?|голос(?:а|ов)/i.test(line)) {
                                    const aggregateMatch=line.match(/^(\d+)\s*(?:votes?|голос(?:а|ов)?)$/i);
                                    if (aggregateMatch) {
                                        aggregateVotes=Number(aggregateMatch[1]);
                                    } else {
                                        const vm=line.match(/^(.*?)\s+(?:\d+\s+)?(\d+)\s*(?:votes?|голос(?:а|ов)?)$/i);
                                        if (vm) addOption(vm[1], vm[2]);
                                    }
                                } else if (/^(.*?)\s*:\s*\d+$/.test(line)) {
                                    addOption(line, line);
                                }
                            }
                            for (const a of ["data-total-votes","data-total-vote-count"]) {
                                const v=safeAttr(poll,a); const m=String(v).match(/\d+/);
                                if (m) aggregateVotes=Number(m[0]);
                            }
                            if (aggregateVotes == null) {
                                const aria=safeAttr(poll,"aria-label");
                                const m=aria.match(/(\d+)\s*(?:votes?|голос(?:а|ов)?)/i);
                                if (m) aggregateVotes=Number(m[1]);
                            }

                            // Название: data-question -> question-node -> первая осмысленная строка,
                            // причём чистое число и служебный UI никогда не становятся названием.
                            let question=cleanPollLine(poll.getAttribute("data-question") || "");
                            if (!question) {
                                const qnode=poll.querySelector("[class*='question' i],[class*='poll-question' i]");
                                if (qnode) question=cleanPollLine(qnode.textContent);
                            }
                            if (!question) {
                                const serviceMarker=rawPollText.match(/select\s+one\s+or\s+(?:multiple|more)\s+answers|select\s+multiple\s+answers|choose\s+one\s+or\s+(?:multiple|more)\s+answers|select\s+an\s+answer|choose\s+an\s+answer|выберите\s+один\s+или\s+несколько\s+(?:вариантов\s+)?ответов|выберите\s+(?:вариант\s+)?ответ(?:а)?/i);
                                if (serviceMarker) question=cleanPollLine(rawPollText.slice(0,serviceMarker.index));
                            }
                            const meaningful=rawLines.filter(line =>
                                !/^\d+$/.test(line) &&
                                !serviceOnly.test(line) && !isPollMetaLine(line) &&
                                !/^\d+\s*(?:votes?|голос(?:а|ов)?)$/i.test(line)
                            );
                            if (!question && meaningful.length) {
                                question=meaningful[0].replace(/\s*:\s*\d+\s*$/," ").trim();
                                question=question.replace(/\s+(?:\d+)\s*$/," ").trim();
                            }

                            // Когда отдельные option-node существуют, rawLines только дополняют их.
                            // Когда их нет, после названия остальные строки являются вариантами.
                            if (!options.length || (options.length===1 && question && String(options[0].text||"").toLowerCase()===question.toLowerCase())) {
                                const qIdx=meaningful.findIndex(line => question && line.toLowerCase()===question.toLowerCase());
                                meaningful.slice(qIdx>=0?qIdx+1:1).forEach(line => {
                                    if (/^\d+$/.test(line)) return;
                                    addOption(line, line);
                                });
                            }

                            // Иногда option-node ошибочно включает название. Удаляем точное совпадение.
                            if (question) {
                                for (let i=options.length-1;i>=0;i--) {
                                    if (!options[i].explicit && String(options[i].text||"").toLowerCase()===question.toLowerCase()) options.splice(i,1);
                                }
                            }
                            if (!question || /^\d+$/.test(question) || serviceOnly.test(question)) question="Опрос";

                            // MAX can expose a whole active poll's choices as one option node.
                            // Recover a flattened sequence of three single-word choices when MAX
                            // exposes them as one zero-vote option (for example "A B C: 0").
                            if (activePoll && options.length===1) {
                                const flatValue=cleanPollLine(options[0].text);
                                const flatTwoChoiceSequence=flatValue.match(/^([a-zа-яё][a-zа-яё0-9_-]*)\s+([a-zа-яё][a-zа-яё0-9_-]*)$/u);
                                const flatThreeZeroVoteChoices=flatValue.match(/^([a-zа-яё][a-zа-яё0-9_-]*)\s+([a-zа-яё][a-zа-яё0-9_-]*)\s+([a-zа-яё][a-zа-яё0-9_-]*)$/u);
                                const pollVoteCount=flatPollVotesMatch
                                    ? Number(flatPollVotesMatch[1])
                                    : (options[0].votes==null ? null : Number(options[0].votes));
                                let recoveredLabels=null;
                                let recoveredVotes=[];
                                if (pollVoteCount!=null && pollVoteCount>0 && flatTwoChoiceSequence) {
                                    recoveredLabels=flatTwoChoiceSequence.slice(1);
                                    recoveredVotes=[0,pollVoteCount];
                                } else if ((pollVoteCount==null || pollVoteCount===0) && flatThreeZeroVoteChoices) {
                                    recoveredLabels=flatThreeZeroVoteChoices.slice(1);
                                    recoveredVotes=recoveredLabels.map(()=>0);
                                }
                                if (recoveredLabels) {
                                    options.splice(0,1,...recoveredLabels.map((label,index)=>({
                                        text:label, votes:recoveredVotes[index], explicit:true,
                                    })));
                                }
                            }

                            // MAX can render every answer and its vote count inside one
                            // text node. Recover each "... N votes, P%" segment from that
                            // flattened text so zero-vote options are not lost.
                            const resultPattern=/(\d+)\s*(?:votes?|голос(?:а|ов)?)\s*[,;]\s*\d+(?:[.,]\d+)?\s*%/giu;
                            const serviceMarker=rawPollText.match(/select\s+one\s+or\s+(?:multiple|more)\s+answers|select\s+multiple\s+answers|choose\s+one\s+or\s+(?:multiple|more)\s+answers|select\s+an\s+answer|choose\s+an\s+answer|выберите\s+один\s+или\s+несколько\s+(?:вариантов\s+)?ответов|выберите\s+(?:вариант\s+)?ответ(?:а)?/i);
                            let segmentStart=serviceMarker
                                ? serviceMarker.index + serviceMarker[0].length
                                : (question!=="Опрос" ? Math.max(0,rawPollText.toLowerCase().indexOf(question.toLowerCase()) + question.length) : 0);
                            let previousEnd=segmentStart;
                            let previousVotes=null;
                            let resultMatch;
                            const resultOptionLabels=[];
                            while ((resultMatch=resultPattern.exec(rawPollText)) !== null) {
                                if (resultMatch.index < segmentStart) continue;
                                let label=rawPollText.slice(previousEnd,resultMatch.index);
                                label=label.replace(/(?:your choice|ваш выбор|you voted|вы проголосовали|selected)(?=$|[\s.,;:])/ig," ");
                                label=label.replace(/(?:winner|победитель)(?=$|[\s.,:;])\s*[.,:;]?\s*\d*/ig," ");
                                label=label.replace(/(?:select\s+an\s+answer|choose\s+an\s+answer|выберите\s+(?:вариант\s+)?ответ(?:а)?|выбор\s+сразу\s+отправит\s+голос)(?=$|[\s.,;:])/ig," ");
                                if (previousVotes !== null) {
                                    const leadingCount=label.match(/^[\s.,;:]*(\d+)\s+/);
                                    if (leadingCount && Number(leadingCount[1])===previousVotes) {
                                        label=label.slice(leadingCount[0].length);
                                    }
                                }
                                label=cleanPollLine(label).replace(/^[\s.,;:]+|[\s.,;:]+$/g,"").trim();
                                if (question!=="Опрос" && label.toLowerCase().startsWith(question.toLowerCase())) {
                                    label=label.slice(question.length).trim();
                                }
                                if (label) {
                                    addOption(label,resultMatch[1]);
                                    resultOptionLabels.push(label.toLowerCase());
                                }
                                previousVotes=Number(resultMatch[1]);
                                previousEnd=resultPattern.lastIndex;
                            }

                            // A generic MAX button can wrap several result labels into one
                            // pseudo-option. When the percentage rows split those labels,
                            // discard only that composite wrapper and keep each real answer.
                            if (resultOptionLabels.length > 1) {
                                for (let i=options.length-1;i>=0;i--) {
                                    const existing=cleanPollLine(options[i].text).toLowerCase();
                                    if (!resultOptionLabels.includes(existing) && resultOptionLabels.every(label=>existing.includes(label))) {
                                        options.splice(i,1);
                                    }
                                }
                            }

                            // Ключевой случай MAX: отдельное число сверху = общее число ответов.
                            // Если остался один реальный вариант без собственного счётчика, оно относится к нему.
                            if (options.length===1 && (options[0].votes==null || Number(options[0].votes)===0) && aggregateVotes!=null) {
                                options[0].votes=aggregateVotes;
                            }
                            const normalizedOptions=options
                                // A standalone number is a vote/count control in MAX's
                                // poll DOM, not an answer option (for example "1: 0").
                                .filter(item=>!/^[+-]?\d+(?:[.,]\d+)?$/.test(String(item.text||"").trim()))
                                .map(item=>({
                                    text:String(item.text||"").trim(),
                                    votes:Number.isFinite(Number(item.votes))?Math.max(0,Number(item.votes)):0,
                                    explicit:Boolean(item.explicit)
                                }));
                            const totalVotes=normalizedOptions.reduce((sum,item)=>sum+item.votes,0);
                            if (options.length || question!=="Опрос") {
                                result.poll={question:question.slice(0,255),options:normalizedOptions,total_votes:totalVotes,raw_text:cleanPollLine(rawPollText),is_closed:isClosed};
                            }
                        }
                    } catch(e) {}

                    // Контакт.
                    try {
                        const rowText = clean(outerRow.innerText);
                        const visibleContactText = clean(getOwnText(outerRow));
                        const phonePattern = /(?<!\w)\+?\d[\d\s().-]{8,}\d(?!\w)/;
                        const validPhoneText = value => {
                            const digitCount = String(value || "").replace(/\D/g, "").length;
                            return digitCount >= 10 && digitCount <= 15;
                        };
                        const contactSelector="[data-testid*='contact-card' i],[data-testid*='contact-message' i],[data-testid*='vcard' i],[class*='contact-card' i],[class*='contact-message' i],[class*='vcard' i],[data-contact],[data-vcard],[data-phone],[data-contact-phone],[data-contact-phone-number]";
                        const telLink = row.querySelector("a[href^='tel:' i],[href^='tel:' i]");
                        const contact = row.querySelector(contactSelector) || outerRow.querySelector(contactSelector) || telLink;
                        const explicitContactText = Boolean(contact);
                        // Номер в тексте, аватар или кнопка перехода не доказывают,
                        // что сообщение является контактом: у обычных карточек MAX
                        // встречаются длинные числовые ID.
                        if (!contact && !explicitContactText) {
                            // Обычное сообщение/имя — не контакт. Ничего не добавляем.
                        } else {
                        const scope = contact || row;
                        let phone = "";
                        const normalizePhone = (raw, allowBare=false) => {
                            const value=String(raw||"").replace(/%2B/ig,"+").trim();
                            const digits=value.replace(/\D/g,"");
                            if(digits.length<10 || digits.length>15) return "";
                            if(!allowBare && !value.startsWith("+") && !/[\s().-]/.test(value)) return "";
                            return (value.startsWith("+")?"+":"")+digits;
                        };
                        const phoneAttrs = ["data-phone","data-contact-phone","data-phone-number","data-user-phone","data-mobile","phone","tel","mobile","telephone","msisdn"];
                        for (const el of [scope, ...Array.from(scope.querySelectorAll("*")).slice(0,500)]) {
                            for (const a of phoneAttrs) {
                                const v = safeAttr(el,a);
                                if (v) { phone = normalizePhone(v,true); if(phone) break; }
                            }
                            if (phone) break;
                        }
                        if (!phone) {
                        const tel=scope.querySelector("a[href^='tel:' i],[href^='tel:' i]") ||
                            (scope.matches && scope.matches("a[href^='tel:' i],[href^='tel:' i]") ? scope : null);
                            if(tel) phone=normalizePhone((safeAttr(tel,"href")||"").replace(/^tel:/i,""),true);
                        }
                        if (!phone) {
                            const labeled=clean(scope.textContent).match(/(?:phone(?:\s*number)?|mobile(?:\s*phone)?|telephone|tel|msisdn|телефон|мобильный)\s*[:=]?\s*(\+?\d[\d\s().-]{8,}\d)/i);
                            if(labeled) phone=normalizePhone(labeled[1],true);
                        }
                        if (!phone) {
                            const visible=clean(scope.textContent);
                            const formatted=(visible.match(/(?<!\w)\+?\d[\d\s().-]{8,}\d(?!\w)/g) || []).find(validPhoneText);
                            if(formatted) phone=normalizePhone(formatted);
                        }
                        if (!phone) {
                            const vcard=String(safeAttr(scope,"data-vcard")||safeAttr(scope,"data-contact")||"");
                            const tel=vcard.match(/TEL(?:;[^:\r\n]*)?:\s*(?:tel:)?([+\d][\d ()+.-]{8,}\d)/i);
                            if(tel) phone=normalizePhone(tel[1],true);
                        }
                        let contactName = "";
                        if (visibleContactText) {
                            const cleanedVisible = visibleContactText.replace(/already in your contacts|уже в ваших контактах/ig," ").trim();
                            const nameVisible = phone ? cleanedVisible
                                .replace(phonePattern, " ")
                                .replace(/\b(?:phone(?:\s*number)?|mobile(?:\s*phone)?|telephone|tel|телефон|мобильный)\b\s*[:=]?/ig, " ")
                                .replace(/go to conversation|open chat|перейти к диалогу|перейти в чат|открыть чат/ig, " ")
                                .replace(/\s+/g, " ").trim() : cleanedVisible;
                            const lines = nameVisible.split(/\n+/).map(x=>x.trim()).filter(Boolean);
                            contactName = lines.find(x => !/\d{5,}/i.test(x)) || "";
                        }
                        if (!contactName && contact) {
                            const nameNode = scope.querySelector("[data-contact-name],[data-display-name],[class*='contact-name' i],[class*='display-name' i]");
                            if (nameNode) contactName = clean(nameNode.textContent);
                        }
                        if (!contactName) {
                            const lines = rowText.split(/\n+/).map(x=>x.trim()).filter(Boolean);
                            contactName = lines.find(x => !/already in your contacts|уже в ваших контактах|\d{5,}/i.test(x)) || "";
                        }
                        contactName = contactName.replace(/already in your contacts|уже в ваших контактах/ig,"").trim();
                        if (phone || contactName) result.contact = {phone: phone.slice(0,64), first_name: (contactName || "").slice(0,64), last_name: "", is_contact: true};
                        }
                    } catch(e) {}

                    return result;
                }

                rows.forEach((row, index) => {
                    try {
                        const domIndex = firstSelectedIndex + index;
                        const fullRowText = clean(row.innerText);
                        const isSystemEvent = /(?:изменил(?:а)?(?:\s+[^.!?]{0,80})?(?:название|имя)|добавил(?:а)?[^.!?]{0,80}(?:в чат|в группу)|удалил(?:а)?[^.!?]{0,80}(?:из чата|из группы)|исключил(?:а)?[^.!?]{0,80}(?:из чата|из группы)|пригласил(?:а)?[^.!?]{0,80}(?:в чат|в группу)|вошел(?:\s+в)?\s+чат|вошла(?:\s+в)?\s+чат|покинул(?:а)?\s+чат|создал(?:а)?\s+чат|вернулся(?:\s+в)?\s+чат|вернулась(?:\s+в)?\s+чат)/i.test(fullRowText);

                        const sourceId =
                            safeAttr(row, "data-message-id") ||
                            safeAttr(row, "data-mid") ||
                            safeAttr(row, "data-id") ||
                            safeAttr(row, "data-index") ||
                            String(domIndex);

                        if (isSystemEvent) {
                            results.push({
                                idx: domIndex,
                                source_id: String(sourceId),
                                source_id_is_index: !Boolean(
                                    safeAttr(row, "data-message-id") ||
                                    safeAttr(row, "data-mid")
                                ),
                                is_system_event: true,
                                name: "",
                                text: "",
                                time: "",
                                date: "",
                                images: [],
                                documents: [],
                                reply_text: ""
                            });
                            return;
                        }

                        const block = row.querySelector(".block");
                        if (!block) return;
                        const bubble = block.querySelector(".bubbleContent");
                        if (!bubble) return;

                        const directionMarker = [
                            safeAttr(row,"class"), safeAttr(row,"data-direction"),
                            safeAttr(row,"data-testid"),
                            ...Array.from(row.querySelectorAll(
                                "[class*='outgoing' i],[class*='sent' i],[class*='own' i],[data-direction='out']"
                            )).map(el=>safeAttr(el,"class"))
                        ].filter(Boolean).join(" ");
                        const bubbleRect = bubble.getBoundingClientRect();
                        const composerCandidates = Array.from(document.querySelectorAll(
                            'textarea,[contenteditable="true"],[role="textbox"]'
                        )).filter(el => {
                            const rect = el.getBoundingClientRect();
                            const style = getComputedStyle(el);
                            return rect.width > 150 && rect.height > 0 &&
                                rect.top > window.innerHeight * 0.55 &&
                                style.display !== "none" && style.visibility !== "hidden";
                        });
                        const chatComposer = composerCandidates.sort((a, b) =>
                            b.getBoundingClientRect().right - a.getBoundingClientRect().right
                        )[0];
                        const composerRect = chatComposer ? chatComposer.getBoundingClientRect() : null;
                        const centerInChatPane = composerRect
                            ? (bubbleRect.left + bubbleRect.width / 2 - composerRect.left) / composerRect.width
                            : -1;
                        const leftInChatPane = composerRect
                            ? (bubbleRect.left - composerRect.left) / composerRect.width
                            : -1;
                        // Bubble position alone is unreliable during rapid scrolling
                        // and in channels. Use explicit direction markers here;
                        // Telegram-origin echoes are matched separately by the bot.
                        const outgoingHint = /(?:^|[\s_:])(?:outgoing|sent|mine|own|is-out|my-message|message--out|out)(?:$|[\s_-])/i.test(directionMarker);

                        const name = getAuthor(row);
                        const role = getRole(row, name);
                        // Сначала получаем emoji из DOM, затем используем их как fallback
                        // для emoji-only сообщений. В v10 переменная emojiTexts объявлялась
                        // ПОСЛЕ первого обращения к ней, из-за чего каждый обычный .item
                        // падал с ReferenceError и в итоге парсер видел 0 сообщений.
                        const richContent = getOwnContent(row);
                        const emojiTexts = richContent.emojiTexts;
                        let text = richContent.text;
                        // Emoji-only сообщения часто не имеют отдельного .text в MAX.
                        // Сохраняем сами эмодзи, не превращая время/служебный текст в сообщение.
                        if (!text && emojiTexts.length) text = emojiTexts.join("");
                        const time = getTime(row);
                        const date = getDate(row);
                        const replyBlock = getReplyBlock(row);
                        const replyText = getReplyText(replyBlock);
                        const replyMediaBlock = getReplyMediaBlock(row);
                        // Media and special-card selectors are scoped to this message's bubble.
                        // The outer .item can also contain nested/replied cards and UI controls.
                        const images = getImageUrls(bubble, replyMediaBlock);
                        const imageUrlCandidates = images.candidateGroups || [];
                        const emojiImageUrls = getEmojiImageUrls(bubble, replyMediaBlock);
                        const imageCandidateCount = getImageCandidateCount(bubble, replyMediaBlock);
                        const richAttachments = getRichAttachments(bubble, replyMediaBlock);
                        // Infer photo/sticker from the actual visual node, not from
                        // any descendant in the bubble: MAX can keep sticker UI or
                        // reactions beside a regular photo and the old broad query
                        // then treated every image in that message as a sticker.
                        const visualSelector = "img,video,canvas,svg,[data-sticker],[data-testid*='sticker' i],[aria-label*='sticker' i],[aria-label*='стикер' i],[data-image-url],[data-photo-url],[data-media-url],[style*='background-image' i]";
                        const visualInfo = root => {
                            let visual = root;
                            if (!visual.matches("img,video,canvas,svg") && !visual.matches("[style*='background-image' i],[data-sticker],[data-image-url],[data-photo-url],[data-media-url]")) {
                                visual = visual.querySelector("img,video,canvas,svg");
                            }
                            if (!visual || isExcludedMessageMedia(visual, replyMediaBlock) || isLinkPreviewMedia(visual, bubble)) return null;
                            const rect = visual.getBoundingClientRect();
                            if (rect.width < 24 || rect.height < 24) return null;
                            let meta = "";
                            for (let node = visual, depth = 0; node && node !== bubble && depth < 5 && bubble.contains(node); depth++, node = node.parentElement) {
                                meta += ` ${safeAttr(node,"class")} ${safeAttr(node,"data-testid")} ${safeAttr(node,"aria-label")} ${safeAttr(node,"alt")} ${safeAttr(node,"title")} ${safeAttr(node,"data-type")}`;
                            }
                            const explicitPhoto = /photo|picture|gallery|фото|изображ|картин/i.test(meta);
                            const excludedVisual = /avatar|userpic|profile|favicon|emoji|animated.?emoji|эмодзи|emoticon|smiley/i.test(meta);
                            const sticker = /sticker|стикер/i.test(meta) && !explicitPhoto && !excludedVisual;
                            const visualTag = String(visual.tagName || "").toLowerCase();
                            const imageLike = /^(img|canvas|svg)$/.test(visualTag) ||
                                root.matches("[data-image-url],[data-photo-url],[data-media-url],[style*='background-image' i]");
                            const photo = !excludedVisual && !sticker &&
                                (explicitPhoto || (imageLike && !/video|voice|audio|круж|голос/i.test(meta)));
                            return {photo, sticker};
                        };
                        const visualNodes = Array.from(bubble.querySelectorAll(visualSelector));
                        const visualTypes = visualNodes.map(visualInfo).filter(Boolean);
                        const photoVisualHint = visualTypes.some(item => item.photo);
                        // This hint is message-level, so only classify the message
                        // as a sticker when it has no ordinary photo visual to preserve.
                        const stickerHint = !photoVisualHint && visualTypes.some(item => item.sticker);
                        const mediaMeta = (()=>{ try { return Array.from(bubble.querySelectorAll("video,audio,source,button,[role='button'],[aria-label],[data-testid]")).map(el=>`${safeAttr(el,'class')} ${safeAttr(el,'data-testid')} ${safeAttr(el,'aria-label')} ${safeAttr(el,'title')} ${safeAttr(el,'data-type')} ${el.tagName||''}`).join(' ').toLowerCase(); } catch(e) { return ''; } })();
                        const deepMediaMeta = (()=>{ try { return Array.from(bubble.querySelectorAll("*")).map(el=>`${safeAttr(el,'class')} ${safeAttr(el,'data-testid')} ${safeAttr(el,'aria-label')} ${safeAttr(el,'title')} ${safeAttr(el,'data-type')}`).join(' ').toLowerCase(); } catch(e) { return ''; } })();
                        const callLike = /звонок|вызов|call|calling|ringing|incoming call|outgoing call/.test(`${fullRowText} ${mediaMeta}`.toLowerCase());
                        const roundVideoHint = Array.from(bubble.querySelectorAll("video,canvas.videoCanvas,canvas")).some(video => {
                            try {
                                const rect = video.getBoundingClientRect();
                                if (!rect.width || !rect.height) return false;
                                const ratio = rect.width / rect.height;
                                if (ratio < 0.78 || ratio > 1.28) return false;
                                let circleStyle = false;
                                let marker = false;
                                for (let node = video, depth = 0; node && depth < 6; depth++, node = node.parentElement) {
                                    const style = getComputedStyle(node);
                                    const meta = `${safeAttr(node,"class")} ${safeAttr(node,"data-testid")} ${safeAttr(node,"aria-label")} ${safeAttr(node,"data-type")} ${safeAttr(node,"title")}`;
                                    if (/circle|round|video.?note|videonote|круж/i.test(meta)) marker = true;
                                    if (video.tagName === "CANVAS" && /videoCanvas|videoMessage|video-note|videonote|roundVideo|круж/i.test(meta)) marker = true;
                                    if (/circle\(/i.test(style.clipPath || style.webkitClipPath || "")) circleStyle = true;
                                    const radii = [style.borderTopLeftRadius,style.borderTopRightRadius,style.borderBottomLeftRadius,style.borderBottomRightRadius];
                                    if (radii.some(value => String(value).includes("%") && parseFloat(value) >= 40)) circleStyle = true;
                                    const pxRadius = Math.min(rect.width,rect.height) / 2 - 2;
                                    if (radii.some(value => !String(value).includes("%") && parseFloat(value) >= pxRadius)) circleStyle = true;
                                }
                                return video.tagName === "CANVAS" ? marker : (marker || circleStyle);
                            } catch(e) { return false; }
                        });
                        const animatedEmojiHint = Array.from(bubble.querySelectorAll(
                            "video,canvas,img,svg,[data-animated-emoji],[class*='emoji' i],[class*='animated' i],[data-custom-emoji],[data-emoji-id],[data-emoji-name],[data-emoji-code],[data-emoji-codepoint],[data-codepoint],[data-testid*='emoji' i],[data-type*='emoji' i],[aria-label*='emoji' i],[aria-label*='эмодзи' i]"
                        )).some(el => {
                            let meta = "";
                            let explicitAnimated = false;
                            for (let node = el, depth = 0; node && depth < 6; depth++, node = node.parentElement) {
                                meta += ` ${safeAttr(node,"class")} ${safeAttr(node,"data-testid")} ${safeAttr(node,"aria-label")} ${safeAttr(node,"alt")} ${safeAttr(node,"title")} ${safeAttr(node,"data-type")} ${safeAttr(node,"data-animated-emoji")} ${safeAttr(node,"data-custom-emoji")} ${safeAttr(node,"data-emoji-id")} ${safeAttr(node,"data-emoji-name")}`;
                                for (const attr of ["data-animated-emoji","data-custom-emoji","data-emoji-id","data-emoji-name"]) {
                                    if (node.hasAttribute?.(attr)) meta += ` ${attr}`;
                                }
                                if (["data-animated-emoji","data-custom-emoji","data-emoji-id"].some(attr => node.hasAttribute?.(attr)) || /animated.?emoji|lottie/i.test(String(node.className||"") + " " + safeAttr(node,"data-testid"))) explicitAnimated = true;
                            }
                            const glyphEmoji = emojiClusters(meta).length > 0;
                            if (/sticker|стикер/i.test(meta) || (!/emoji|эмодзи|emoticon|smiley/i.test(meta) && !glyphEmoji)) return false;
                            const tag = String(el.tagName||"").toLowerCase();
                            let src = String(el.currentSrc||el.src||safeAttr(el,"src")||safeAttr(el,"data-src")||safeAttr(el,"data-animation-url")||"");
                            try { if (!src) { const bg=getComputedStyle(el).backgroundImage||""; const match=bg.match(/url\(["']?(.*?)["']?\)/i); if(match) src=match[1]; } } catch(e) {}
                            let cssAnimated = false;
                            try { const style=getComputedStyle(el); cssAnimated=parseFloat(style.animationDuration||"0")>0 && style.animationName!=="none"; } catch(e) {}
                            const inlineSvgAnimated = tag==="svg" && Boolean(el.querySelector("animate,animateTransform,set"));
                            return tag==="video" || tag==="canvas" || explicitAnimated || cssAnimated || inlineSvgAnimated || (glyphEmoji && (/^blob:/i.test(src) || /^data:image\/(?:gif|webp)/i.test(src))) || /\.(?:gif|webp)(?:[?#]|$)/i.test(src);
                        });
                        // time в шапке .item — время сообщения, а не длительность
                        // вложения. Берём длительность только из самой bubbleContent.
                        const bubbleText = clean(bubble.innerText);
                        // Bubble text also contains the message timestamp (for example 11:12 PM).
                        // Only MAX's dedicated media duration nodes can mark audio/video.
                        const mediaDurationText = Array.from(bubble.querySelectorAll("[class~='duration'],[class~='time']"))
                            .map(el=>clean(el.textContent)).filter(value=>/^\d{1,2}:\d{2}$/.test(value)).join(" ");
                        const hasDuration = Boolean(mediaDurationText);
                        const durationMatch = mediaDurationText.match(/^(\d{1,2}):(\d{2})/);
                        const liveVideoDuration = Array.from(bubble.querySelectorAll("video"))
                            .map(el => Number.isFinite(el.duration) && el.duration > 0 ? el.duration : 0)
                            .find(value => value > 0) || 0;
                        const mediaDurationSeconds = (durationMatch ? Number(durationMatch[1])*60 + Number(durationMatch[2]) : 0) || liveVideoDuration;
                        let videoNoteHint = !callLike && (/video.?note|videonote|кружок|кружочек|round.?video|roundvideo/.test(mediaMeta) || richAttachments.some(a=>a.type==="video_note") || roundVideoHint);
                        let voiceHint = !videoNoteHint && !callLike && (/(?:voice|voice.?message|voice_message|attach.?audio|waveform|голосов(?:ое|ая|ым|ого)(?:\s+(?:сообщение|запись|файл))?|аудиосообщ)/.test(deepMediaMeta) || richAttachments.some(a=>a.type==="voice") || bubble.querySelector('audio')!=null || (hasDuration && /audio|attach.?audio|waveform|голосов(?:ое|ая)/.test(deepMediaMeta)));
                        const special = getSpecialContent(bubble, row);
                        // Vote controls include the Russian word "голосовать"; they must
                        // never turn a completed poll into a voice-message candidate.
                        if (special.poll) {
                            voiceHint = false;
                            videoNoteHint = false;
                        }
                        // На некоторых сборках MAX строка статуса контакта находится рядом
                        // с bubbleContent. Используем только точную системную фразу как маркер.
                        if (!special.contact && /already in your contacts|уже в ваших контактах/i.test(fullRowText)) {
                            const contactName = clean(text.replace(/already in your contacts|уже в ваших контактах/ig, " "));
                            if (contactName) special.contact = {phone:"", first_name:contactName.slice(0,64), last_name:"", is_contact:true};
                        }
                        const pollServiceOnly = !special.poll &&
                            /poll|survey|option|answer|vote|опрос|голос/i.test(`${safeAttr(row,"class")} ${safeAttr(row,"data-testid")} ${fullRowText}`) &&
                            /^(.*?)\s+\d+(?:\s+\d+)?\s+(?:votes?|голос(?:а|ов)?)$/i.test(fullRowText);
                        // Не выбрасываем такую строку здесь: Python объединит её с основным
                        // опросом и удалит после переноса количества голосов.
                        // Длительность кружка/голосового не является текстом сообщения.
                        if (videoNoteHint || voiceHint || bubble.querySelector("video") || richAttachments.some(a => a.type === "video" || a.type === "video_note" || a.type === "voice")) {
                            if (/^\s*\d{1,2}:\d{2}\s*$/.test(text)) text = "";
                        }
                        if (special.location) {
                            text = text.replace(/(?:open yandex maps|открыть yandex maps|открыть карту)/ig, "").trim();
                        }
                        if (special.contact) {
                            text = text.replace(/already in your contacts|уже в ваших контактах/ig, "").trim();
                        }
                        const documents = [];
                        const filenameHint = extractFilename(fullRowText);
                        const hasRichMediaSurface = Boolean(
                            bubble.querySelector("video,audio") ||
                            richAttachments.some(a => ["video", "video_note", "voice", "audio", "animation"].includes(a.type))
                        );
                        const richMediaUrls = new Set();
                        for (const attachment of richAttachments) {
                            for (const url of [attachment.url, ...(attachment.source_urls || [])]) {
                                try { if (url) richMediaUrls.add(new URL(url, location.href).href); } catch(e) {}
                            }
                        }

                        getFileNodes(bubble).forEach((el, nodeIndex) => {
                            try {
                                const href = getCandidateUrl(el);
                                const downloadAttr = safeAttr(el, "download");
                                const ownText = clean(el.textContent);
                                const aria = safeAttr(el, "aria-label");
                                const title = safeAttr(el, "title");
                                const className = typeof el.className === "string" ? el.className : "";
                                const dataTestId = safeAttr(el, "data-testid");
                                const dataType = safeAttr(el, "data-type");
                                const role = safeAttr(el, "role");
                                const tagName = String(el.tagName || "").toLowerCase();
                                const hint = [ownText, aria, title, className, dataTestId, dataType].join(" ");
                                const isCancelAction = /cancel|отменить|отмена|stop/i.test([ownText, aria, title, className].join(" "));
                                const hasDownloadAttribute = Boolean(el.hasAttribute && el.hasAttribute("download"));
                                const mailCloudSharePage = /^https?:\/\/(?:www\.)?cloud\.mail\.ru\/public(?:\/|$)/i.test(href || "");
                                const hasFileName = /\.(pdf|docx?|xlsx?|pptx?|zip|rar|txt|rtf|odt|ods|odp)(?:[?#\s]|$)/i.test(
                                    [href, downloadAttr, ownText, aria, title].join(" ")
                                );
                                const attachmentMeta = [aria, title, className, dataTestId, dataType].join(" ");
                                const hasAttachmentMeta = /file|document|attachment|файл|документ|вложен/i.test(attachmentMeta);
                                const explicitDownloadControl = /скачать|download/i.test(attachmentMeta) && (
                                    tagName === "button" || role === "button" || hasDownloadAttribute ||
                                    /download|file|document|attachment/i.test(attachmentMeta)
                                );
                                const downloadLinkLabel = tagName === "a" && /^(?:скачать|download)$/i.test(ownText);
                                const looksLikeFile = !isCancelAction && !mailCloudSharePage && (
                                    hasDownloadAttribute || hasFileName || hasAttachmentMeta ||
                                    explicitDownloadControl || downloadLinkLabel
                                );
                                if (!looksLikeFile) return;
                                let absoluteHref = "";
                                let pathName = "";
                                if (href) {
                                    try {
                                        const parsedHref = new URL(href, location.href);
                                        absoluteHref = parsedHref.href;
                                        pathName = decodeURIComponent(parsedHref.pathname.split("/").pop() || "");
                                    } catch(e) {}
                                }
                                if (absoluteHref && richMediaUrls.has(absoluteHref)) return;
                                if (hasRichMediaSurface && /\.(?:mp4|m4v|mov|webm|mkv|avi|mpeg|mpg|3gp|ts|m2ts|ogv)(?:[?#\s]|$)/i.test(`${pathName} ${downloadAttr}`)) return;
                                let filename = filenameHint || downloadAttr || "document.file";
                                if (pathName) {
                                    if (/\.(pdf|docx?|xlsx?|pptx?|zip|rar|txt|rtf|odt|ods|odp)$/i.test(pathName)) {
                                        filename = pathName;
                                    }
                                }
                                if (!href && !hasRichMediaSurface && !isCancelAction && /скачать|download/i.test(hint)) {
                                    const clickId = `max-parser-download-${domIndex}-${nodeIndex}`;
                                    try {
                                        el.setAttribute("data-max-parser-download-id", clickId);
                                    } catch (e) {}
                                }
                                if (href && !/\.(jpg|jpeg|png|gif|webp|svg|bmp)(?:[?#\s]|$)/i.test(href)) {
                                    if (!documents.some(doc => doc.url === href)) {
                                        documents.push({url: href, filename});
                                    }
                                }
                            } catch (e) {}
                        });

                        // Ключевой fallback: если у карточки нет URL, Python будет нажимать "Скачать".
                        let downloadClickId = "";
                        const clickControls = bubble.querySelectorAll(
                            "a, button, [role='button'], span, div"
                        );
                        for (let nodeIndex = 0; nodeIndex < clickControls.length; nodeIndex++) {
                            const el = clickControls[nodeIndex];
                            const ownText = clean(el.textContent);
                            const aria = safeAttr(el, "aria-label");
                            const title = safeAttr(el, "title");
                            const cls = typeof el.className === "string" ? el.className : "";
                            const controlHref = getCandidateUrl(el);
                            const mailCloudSharePage = /^https?:\/\/(?:www\.)?cloud\.mail\.ru\/public(?:\/|$)/i.test(controlHref);
                            const isCancelAction = /cancel|отменить|отмена|stop/i.test([ownText, aria, title, cls].join(" "));
                            if (
                                !mailCloudSharePage && !hasRichMediaSurface && !isCancelAction && (
                                    /^(скачать|download)$/i.test(ownText) ||
                                    /скачать|download/i.test(aria + " " + title + " " + cls)
                                )
                            ) {
                                downloadClickId = `max-parser-download-${domIndex}-final-${nodeIndex}`;
                                try {
                                    el.setAttribute("data-max-parser-download-id", downloadClickId);
                                } catch (e) {}
                                break;
                            }
                        }

                        const bareMediaCard = Boolean(bubble.querySelector("video,audio,canvas,[class*='voice' i],[class*='video-note' i],[class*='videonote' i],[class*='круж' i],[class*='голос' i]"));
                        const hasSomething = Boolean(text || emojiTexts.length || emojiImageUrls.length || images.length || documents.length || richAttachments.length || stickerHint || animatedEmojiHint || special.location || special.poll || special.contact || filenameHint || downloadClickId || bareMediaCard);
                        if (!hasSomething) return;

                        // Защита от ситуации, когда MAX случайно записал текст сообщения в поле имени.
                        let finalName = clean(name);
                        if (
                            !finalName ||
                            finalName.toLowerCase() === text.toLowerCase() ||
                            finalName.toLowerCase() === fullRowText.toLowerCase() ||
                            /^(сегодня|вчера|today|yesterday)\b/i.test(finalName) ||
                            /\b\d{1,2}:\d{2}\b/.test(finalName)
                        ) {
                            finalName = "";
                        }

                        results.push({
                            idx: domIndex,
                            dom_order_descending: descending,
                            source_id: String(sourceId),
                            data_message_id: safeAttr(row, "data-message-id"),
                            mid: safeAttr(row, "data-mid"),
                            data_id: safeAttr(row, "data-id"),
                            source_id_is_index: !Boolean(
                                safeAttr(row, "data-message-id") ||
                                safeAttr(row, "data-mid")
                            ),
                            dom_id: `max-parser-message-${domIndex}`,
                            download_click_id: downloadClickId,
                            download_click_filename: filenameHint,
                            name: finalName || "Аноним",
                            text,
                            inline_links: richContent.links,
                            time,
                            date,
                            date_source: safeAttr(row,"data-max-parser-date-source") || "unresolved",
                            images,
                            image_url_candidates: imageUrlCandidates,
                            emoji_image_urls: emojiImageUrls,
                            image_candidate_count: imageCandidateCount,
                            photo_visual_hint: photoVisualHint,
                            emoji_texts: emojiTexts,
                            animated_emoji_hint: animatedEmojiHint,
                            documents,
                            attachments: richAttachments,
                            sticker_hint: stickerHint,
                            location: special.location,
                            poll: special.poll,
                            contact: special.contact,
                            video_note_hint: Boolean(videoNoteHint),
                            is_outgoing: Boolean(outgoingHint),
                            voice_hint: Boolean(voiceHint),
                            media_duration_seconds: mediaDurationSeconds,
                            media_hint_debug: `${mediaDurationText} | ${mediaMeta}`.slice(0,500),
                            is_reply: Boolean(replyBlock),
                            reply_text: replyText,
                            is_system_event: isSystemEvent,
                            is_poll_service: Boolean(pollServiceOnly),
                        });

                        try {
                            row.setAttribute("data-max-parser-message-id", `max-parser-message-${domIndex}`);
                        } catch (e) {}

                    } catch (e) {
                        console.error("MAX Parser: ошибка обработки .item:", e);
                    }
                });

                return results;
            }
            """,
            limit,
        )
        if preview_record is not None:
            # Search only this chat, using the normal MAX extraction path.
            # Do not change the delivery cache or enqueue a normal forwarding job.
            selected = None
            stalled = 0
            deadline = time.monotonic() + 60
            for _ in range(60):
                raw_rows = extract_raw_messages(-200) or []
                selected = _find_max_preview_row(
                    _clean_max_message_rows(raw_rows, deduplicate=False), preview_record
                )
                if selected is not None:
                    break
                direction = "descending" if raw_rows and raw_rows[0].get("dom_order_descending") else "ascending"
                moved = _scroll_max_history_for_preview(page, direction)
                page.wait_for_timeout(500 if moved else 900)
                stalled = 0 if moved else stalled + 1
                if stalled >= 4 or time.monotonic() >= deadline:
                    break
            if selected is None:
                raise RuntimeError("MAX_PREVIEW_MESSAGE_NOT_FOUND")
            raw_messages = [selected]
        else:
            raw_messages = extract_raw_messages()
        if raw_messages is None:
            print(f"[{chat_id}] ⚠️ MAX не вернул список сообщений; считаю ленту пустой")
            raw_messages = []
        elif not isinstance(raw_messages, list):
            raise TypeError(
                f"MAX вернул неожиданный тип списка сообщений: {type(raw_messages).__name__}"
            )
        debug_logger.info(
            "MAX_DOM_EXTRACTED chat_id=%s raw_cards=%s max_messages=%s order_descending=%s",
            chat_id, len(raw_messages), MAX_MESSAGES_TO_PARSE,
            bool(raw_messages and raw_messages[0].get("dom_order_descending")),
        )
        if len(raw_messages) > MAX_MESSAGES_TO_PARSE:
            raise RuntimeError(
                f"MAX извлёк {len(raw_messages)} карточек при установленном лимите "
                f"{MAX_MESSAGES_TO_PARSE}; отправка остановлена"
            )

        # Системные события MAX (переименование чата, вход/выход участника и т.п.)
        # могут на мгновение перестроить DOM и изменить data-index у старых сообщений.
        # Ничего из этого цикла не отправляем. На следующем цикле сообщения будут
        # проверены по стабильной сигнатуре содержимого и уже отправленные не уйдут повторно.
        cleaned = _clean_max_message_rows(raw_messages)

        # Отделяем системные карточки и служебные строки перед финальной
        # фильтрацией и отправкой ограниченного окна сообщений.
        # Collapse only exact or visibly truncated copies of the same long row.
        all_messages = _collapse_duplicate_index_rows(cleaned)

        # MAX иногда выводит количество голосов отдельной соседней .item, например
        # "Название 1 1 vote". Это не отдельное сообщение — переносим его в poll.
        consumed_poll_service = set()
        for i, poll_msg in enumerate(all_messages):
            poll = poll_msg.get("poll") or {}
            if not poll:
                continue
            for j in range(i + 1, min(i + 6, len(all_messages))):
                if j in consumed_poll_service:
                    continue
                candidate = " ".join((all_messages[j].get("text") or "").split()).strip()
                m = re.match(r"^(.*?)\s+(\d+)\s+(?:votes?|голос(?:а|ов))$", candidate, re.I)
                if not m:
                    if j > i + 2:
                        break
                    continue
                label = re.sub(r"\s+\d+\s*$", "", m.group(1)).strip(" -–—")
                if not label or re.fullmatch(r"\d+", label):
                    continue
                votes = int(m.group(2))
                options = poll.setdefault("options", [])
                found = None
                for opt in options:
                    if isinstance(opt, dict) and str(opt.get("text") or "").casefold() == label.casefold():
                        found = opt
                        break
                if found is not None:
                    found["votes"] = votes
                else:
                    options.append({"text": label, "votes": votes})
                consumed_poll_service.add(j)
            poll["total_votes"] = sum(max(0, int(o.get("votes") or 0)) for o in poll.get("options", []) if isinstance(o, dict))
        all_messages = [m for idx, m in enumerate(all_messages) if idx not in consumed_poll_service]
        dom_order_descending = bool(
            all_messages and all_messages[0].get("dom_order_descending")
        )
        all_messages = _order_max_messages(all_messages)
        if preview_record is None:
            _refresh_ambiguous_forced_reparse_signatures(chat_id, all_messages)
        with MESSAGE_CACHE_LOCK:
            pending_reparse_tokens = set(forced_reparse_message_ids_by_chat.get(chat_id, set()))
        reparse_match_count = sum(
            1 for candidate in all_messages
            if _is_forced_reparse_message(candidate, chat_id)
        )
        if pending_reparse_tokens:
            debug_logger.info(
                "MAX_REPARSE_REQUEST_SCAN chat_id=%s pending_tokens=%s matching_rows=%s ambiguous_signatures=%s",
                chat_id, len(pending_reparse_tokens), reparse_match_count,
                len(ambiguous_forced_reparse_signatures_by_chat.get(chat_id, set())),
            )
            if reparse_match_count == 0:
                debug_logger.warning(
                    "MAX_REPARSE_REQUEST_UNMATCHED chat_id=%s pending_tokens=%s",
                    chat_id, len(pending_reparse_tokens),
                )
        current_generation = str(connection_generation or "").strip()
        baseline_state, generation_changed = _baseline_for_connection_generation(
            message_baseline_by_chat.get(chat_id) or {}, current_generation
        )
        if generation_changed:
            debug_logger.info(
                "MAX_CONNECTION_GENERATION_CHANGED chat_id=%s current=%s",
                chat_id, current_generation[:12],
            )
        elif preview_record is None and baseline_state.get("initialized") and current_generation:
            # Keep existing users' baseline when deploying this field for the
            # first time; only a later generation change starts a new catch-up.
            with MESSAGE_CACHE_LOCK:
                message_baseline_by_chat[chat_id] = baseline_state
        first_connection = not bool(baseline_state.get("initialized"))
        if preview_record is not None:
            if len(all_messages) != 1:
                raise RuntimeError("MAX_PREVIEW_MESSAGE_AMBIGUOUS")
        elif first_connection:
            # A new connection or renewed session may retain a delivery cache.
            # Only consider today and yesterday, and never replay known rows.
            # Keep the existing five-message limit for initial catch-up.
            initial_candidates, baseline_messages, migrated_known = _select_initial_max_messages(
                all_messages, chat_id
            )
            # Do not establish a boundary from an empty or not-yet-loaded feed.
            if all_messages:
                for baseline_msg in baseline_messages:
                    mark_message_seen(_message_cache_stub(baseline_msg), chat_id=chat_id)
                baseline_state = _build_message_baseline(all_messages, initial_candidates)
                if current_generation:
                    baseline_state["connection_generation"] = current_generation
                with MESSAGE_CACHE_LOCK:
                    message_baseline_by_chat[chat_id] = baseline_state
                save_message_cache()
            all_messages = initial_candidates
            debug_logger.info(
                "MAX_FIRST_CONNECTION_BASELINE chat_id=%s history_marked=%s known=%s "
                "initial_delivery=%s date_window=yesterday_today high_water_id=%s",
                chat_id, len(baseline_messages), migrated_known, len(all_messages),
                baseline_state.get("high_water_id"),
            )
        else:
            unprocessed = []
            prefiltered = 0
            history_marked = 0
            outside_catchup_window = 0
            initial_keys = set(baseline_state.get("initial_keys") or [])
            for candidate in all_messages:
                # A yesterday message selected during connection may be older
                # than 36 hours by the time a failed delivery is retried.
                selected_initial = (
                    _message_baseline_identity(candidate) in initial_keys
                    and _is_yesterday_or_today(candidate)
                )
                if not selected_initial and _is_older_than_uncached_window(candidate, chat_id=chat_id):
                    mark_message_seen(_message_cache_stub(candidate), chat_id=chat_id)
                    outside_catchup_window += 1
                    continue
                if _message_is_before_initial_boundary(candidate, baseline_state, chat_id):
                    mark_message_seen(_message_cache_stub(candidate), chat_id=chat_id)
                    history_marked += 1
                    continue
                if (
                    _message_can_be_prefiltered(candidate, chat_id)
                    and not is_new_message(_message_cache_stub(candidate), chat_id=chat_id)
                ):
                    prefiltered += 1
                    continue
                unprocessed.append(candidate)
            all_messages = unprocessed
            debug_logger.info(
                "MAX_ATTACHMENT_PREFILTER chat_id=%s scanned=%s known=%s history=%s stale=%s new=%s",
                chat_id, len(cleaned), prefiltered, history_marked,
                outside_catchup_window, len(all_messages),
            )
        print(f"[{chat_id}] После фильтрации: {len(all_messages)} сообщений (от старых к новым)")

        human_posts = []
        for msg in all_messages:
            if not (msg.get("emoji_texts") or "") and (
                bool(msg.get("emoji_image_urls")) or bool(msg.get("animated_emoji_hint"))
            ):
                refreshed_emoji = _refresh_emoji_texts(page, msg, chat_id=chat_id)
                if refreshed_emoji:
                    msg["emoji_texts"] = refreshed_emoji
                    if not str(msg.get("text") or "").strip():
                        msg["text"] = "".join(refreshed_emoji)
            if (msg.get("contact") or {}).get("is_contact"):
                contact_obj=msg.setdefault("contact", {})
                if not str(contact_obj.get("phone") or "").strip():
                    resolved_phone = _resolve_contact_phone_from_card(page, msg, chat_id=chat_id, group_url=group_url)
                    if resolved_phone:
                        contact_obj["phone"] = resolved_phone
                if not str(contact_obj.get("phone") or "").strip() and not str(contact_obj.get("url") or "").strip():
                    resolved_link = _resolve_contact_link_via_dialog(page, msg, group_url=group_url, chat_id=chat_id)
                    if resolved_link:
                        contact_obj["url"] = resolved_link
            media_files = []
            def has_expected_rich_media():
                if any(isinstance(media, dict) and media.get("oversized") for media in media_files):
                    return True
                if msg.get("video_note_hint") or msg.get("voice_hint"):
                    return any(_media_satisfies_hint(m, msg) for m in media_files)
                return any(m.get("type") in ("voice", "video_note", "video", "audio") for m in media_files)
            emoji_image_urls = {str(u).strip() for u in (msg.get("emoji_image_urls") or []) if str(u).strip()}
            image_candidate_groups = []
            raw_image_groups = msg.get("image_url_candidates") or []
            if isinstance(raw_image_groups, list):
                for group in raw_image_groups:
                    if isinstance(group, list):
                        candidates = []
                        for value in group:
                            url = str(value or "").strip()
                            if url and url not in candidates and url not in emoji_image_urls:
                                candidates.append(url)
                        if candidates:
                            image_candidate_groups.append(candidates[:16])
            if not image_candidate_groups:
                image_candidate_groups = [[str(value).strip()] for value in (msg.get("images") or [])
                                          if str(value or "").strip() not in emoji_image_urls]
            else:
                grouped_urls = {url for group in image_candidate_groups for url in group}
                for value in msg.get("images") or []:
                    url = str(value or "").strip()
                    if url and url not in emoji_image_urls and url not in grouped_urls:
                        image_candidate_groups.append([url])
                        grouped_urls.add(url)
            rich_media_types = {"voice", "audio", "video", "video_note", "animation", "emoji"}
            rich_media_urls = {
                str(a.get("url") or "").strip()
                for a in (msg.get("attachments") or [])
                if isinstance(a, dict) and a.get("type") in rich_media_types and str(a.get("url") or "").strip()
            }
            rich_media_hint = bool(rich_media_urls) or any(
                isinstance(a, dict) and a.get("type") in rich_media_types
                for a in (msg.get("attachments") or [])
            )
            rich_video_hint = any(
                isinstance(a, dict) and a.get("type") in {"video", "video_note"}
                for a in (msg.get("attachments") or [])
            )
            image_video_fallbacks = []
            # MAX emoji assets are inline glyphs, not standalone photo attachments.
            # Keep Unicode in the message text and omit assets whose glyph MAX hides.
            rich_url_overlaps = {
                url for group in image_candidate_groups for url in group if url in rich_media_urls
            }
            image_candidate_groups = [
                [url for url in group if url not in rich_media_urls]
                for group in image_candidate_groups
            ]
            image_candidate_groups = [group for group in image_candidate_groups if group]
            image_urls = [group[0] for group in image_candidate_groups]
            try:
                raw_candidate_count = max(0, int(msg.get("image_candidate_count") or 0))
            except Exception:
                raw_candidate_count = 0
            candidate_count = max(len(image_candidate_groups), max(0, raw_candidate_count - len(rich_url_overlaps)))
            photo_visual_hint = bool(msg.get("photo_visual_hint")) and not (
                rich_media_hint and not image_urls
            )

            # Captioned-photo is warmed up before reading its URL. A screenshot is a
            # fallback only: adding it alongside a successfully downloaded image creates
            # visually identical duplicates with different byte hashes.
            emoji_only = _is_emoji_only_message(msg.get("text") or "", msg.get("emoji_texts") or []) or bool(
                msg.get("animated_emoji_hint") and not str(msg.get("text") or "").strip()
            )
            has_captioned_photo_hint = bool((msg.get("text") or "").strip()) and bool(
                image_urls or (photo_visual_hint and not rich_media_hint)
            )
            if has_captioned_photo_hint and not rich_media_hint and not emoji_only and not (msg.get("contact") or {}).get("is_contact") and not msg.get("location") and not msg.get("poll"):
                _warmup_captioned_photo_card(page, msg, chat_id=chat_id)

            non_image_urls = set()
            # Sticker and video previews are handled by their own media paths.
            # The photo quality gate applies only to ordinary photos.
            is_regular_photo = not (
                msg.get("sticker_hint") or emoji_only or msg.get("voice_hint")
                or msg.get("video_note_hint") or rich_video_hint
            )
            if (is_regular_photo and photo_visual_hint and not image_candidate_groups
                    and not rich_media_hint and not msg.get("documents") and not msg.get("download_click_id")
                    and not msg.get("location") and not msg.get("poll")
                    and not (msg.get("contact") or {}).get("is_contact")):
                msg["_photo_quality_pending"] = True
                debug_logger.warning(
                    "MAX_PHOTO_ORIGINAL_PENDING chat_id=%s source_id=%s reason=no_photo_url",
                    chat_id, msg.get("source_id") or msg.get("idx") or "?",
                )
            for candidate_group in image_candidate_groups:
                best_image = None
                best_score = ()
                best_image_source = "card"
                candidate_renditions = []
                target_data = None

                def consider_image_candidate(img_url, preloaded_media=None, source="card"):
                    nonlocal best_image, best_score, best_image_source, target_data
                    if img_url in emoji_image_urls:
                        return
                    media = preloaded_media if preloaded_media is not None else get_media_bytes(
                        img_url, media_type="image", chat_id=chat_id, context=context, page=page,
                    )
                    if media and media.get("oversized"):
                        msg["_oversized_media"] = True
                        return
                    if not media or not media.get("bytes"):
                        return
                    detected_type = media.get("type")
                    if detected_type in {"video", "audio"}:
                        non_image_urls.add(img_url)
                        if detected_type == "video" and rich_video_hint:
                            image_video_fallbacks.append(media)
                        return
                    if detected_type != "image":
                        return
                    data = bytes(media.get("bytes") or b"")
                    if not _image_visual_hash(data):
                        return
                    if target_data and not _same_photo_rendition(target_data, data):
                        debug_logger.warning(
                            "MAX_IMAGE_RENDITION_REJECTED chat_id=%s source_id=%s reason=image_identity_mismatch",
                            chat_id, msg.get("source_id") or msg.get("idx") or "?",
                        )
                        return
                    if not target_data:
                        target_data = data
                    rank = _image_quality_rank(media)
                    candidate_renditions.append((source, rank[1], rank[2], rank[3]))
                    score = _photo_rendition_score(media, source)
                    if best_image is None or score > best_score:
                        best_image, best_score, best_image_source = media, score, source

                # Anchor every candidate to the image actually present in this
                # message. A neighboring chat or gallery slide is never a fallback.
                consider_image_candidate(candidate_group[0])
                if not target_data:
                    if is_regular_photo and candidate_group[0] not in non_image_urls:
                        msg["_photo_quality_pending"] = True
                    debug_logger.warning(
                        "MAX_IMAGE_ANCHOR_UNAVAILABLE chat_id=%s source_id=%s",
                        chat_id, msg.get("source_id") or msg.get("idx") or "?",
                    )
                    continue
                for img_url in candidate_group[1:16]:
                    consider_image_candidate(img_url)
                viewer_urls, viewer_opened, viewer_responses = (
                    _open_exact_photo_viewer_candidate_urls(
                        page, msg, str(candidate_group[0]), chat_id=chat_id,
                    ) if is_regular_photo else ([], False, [])
                )
                try:
                    # Responses are already in memory and may be the only
                    # source for a blob-backed viewer. Avoid fetching them twice.
                    response_urls = set()
                    for viewer_media in _photo_viewer_response_media(
                        viewer_responses, target_data, chat_id, msg.get("source_id") or msg.get("idx") or "?"
                    ):
                        response_urls.add(str(viewer_media.get("url") or ""))
                        consider_image_candidate("", preloaded_media=viewer_media, source="viewer")
                    for viewer_url in viewer_urls[:16]:
                        if viewer_url not in candidate_group and viewer_url not in emoji_image_urls and viewer_url not in response_urls:
                            consider_image_candidate(viewer_url, source="viewer")
                    if viewer_opened:
                        original = _download_open_photo_original(
                            page, target_data, chat_id, msg.get("source_id") or msg.get("idx") or "?"
                        )
                        if original:
                            consider_image_candidate("", preloaded_media=original, source="download")
                finally:
                    if viewer_opened:
                        _close_max_photo_viewer(page)
                if best_image:
                    _, width, height, _ = _image_quality_rank(best_image)
                    best_image["width"], best_image["height"] = width, height
                    if is_regular_photo and not _photo_resolution_sufficient(best_image):
                        msg["_photo_quality_pending"] = True
                        debug_logger.warning(
                            "MAX_PHOTO_ORIGINAL_PENDING chat_id=%s source_id=%s best=%sx%s min_short_side=%s",
                            chat_id, msg.get("source_id") or msg.get("idx") or "?",
                            width, height, MAX_MIN_PHOTO_SHORT_SIDE,
                        )
                        continue
                    best_image["filename"] = _media_filename(
                        best_image.get("filename") or "", str(best_image.get("url") or ""),
                        str(best_image.get("content_type") or ""),
                        bytes(best_image.get("bytes") or b""), "image",
                    )
                    media_files.append(best_image)
                    debug_logger.info(
                        "MAX_IMAGE_RENDITION_SELECTED chat_id=%s source_id=%s pixels=%sx%s bytes=%s selected_from=%s tried_renditions=%s",
                        chat_id, msg.get("source_id") or msg.get("idx") or "?",
                        width, height, len(best_image.get("bytes") or b""), best_image_source, candidate_renditions,
                    )
            if msg.get("_photo_quality_pending"):
                # Do not mark the message as sent or deliver its caption alone.
                # It will be retried on the next parsing cycle.
                if preview_record is not None:
                    raise RuntimeError("MAX_PHOTO_ORIGINAL_UNAVAILABLE")
                continue
            for doc in msg.get("documents", []):
                doc_url = (doc.get("url") or "").strip()
                if not doc_url:
                    continue
                media = _download_document_to_memory(
                    page=page,
                    context=context,
                    url=doc_url,
                    filename=doc.get("filename", ""),
                    chat_id=chat_id,
                )
                if media and media.get("oversized"):
                    msg["_oversized_media"] = True
                elif media and media.get("bytes"):
                    # MAX sometimes exposes a real MP4 through a generic download
                    # link. Treat it as video instead of uploading a numbered .mp4
                    # as an unrelated document.
                    payload_kind = _media_payload_kind(media)
                    if payload_kind in {"video", "audio"}:
                        media["type"] = (
                            "video_note" if payload_kind == "video" and msg.get("video_note_hint")
                            else "voice" if payload_kind == "audio" and msg.get("voice_hint")
                            else payload_kind
                        )
                        media["filename"] = _media_filename(
                            media.get("filename", ""), doc_url,
                            media.get("content_type", ""), media["bytes"], media["type"],
                        )
                    media_files.append(media)
            candidate_count = max(0, candidate_count - len(non_image_urls))
            if non_image_urls and candidate_count == 0:
                photo_visual_hint = False
                has_captioned_photo_hint = False
            downloaded_image_count = sum(1 for m in media_files if m.get("type") == "image")
            should_visual_fallback = (
                ((candidate_count and downloaded_image_count < candidate_count) or
                 (photo_visual_hint and downloaded_image_count == 0) or
                 (has_captioned_photo_hint and downloaded_image_count == 0))
                and not emoji_only and not msg.get("voice_hint") and not msg.get("video_note_hint")
            )
            if should_visual_fallback:
                debug_logger.warning(
                    "MAX_VISUAL_FALLBACK_SKIPPED chat_id=%s source_id=%s reason=screenshot_fallback_disabled",
                    chat_id, msg.get("source_id") or msg.get("idx"),
                )

            for attachment in msg.get("attachments", []) or []:
                att_url = (attachment.get("url") or "").strip()
                if not att_url or att_url in emoji_image_urls:
                    continue
                att_type = attachment.get("type") or "document"
                if att_type == "emoji":
                    continue
                if att_type == "video" and msg.get("video_note_hint"):
                    att_type = "video_note"
                elif att_type == "audio" and msg.get("voice_hint"):
                    att_type = "voice"
                source_urls = [att_url]
                if att_type in {"video", "video_note"}:
                    source_urls = []
                    for candidate_url in [att_url, *(attachment.get("source_urls") or [])]:
                        candidate_url = str(candidate_url or "").strip()
                        if candidate_url and candidate_url not in source_urls:
                            source_urls.append(candidate_url)
                    # Compare a few candidates from the same video so a low-quality
                    # player rendition is not selected just because it appeared first.
                    source_urls = source_urls[:3]
                downloaded_candidates = []
                oversized_candidates = []
                oversized_video_candidate = False
                for source_url in source_urls:
                    candidate_media = _download_document_to_memory(
                        page=page,
                        context=context,
                        url=source_url,
                        filename=attachment.get("filename", ""),
                        chat_id=chat_id,
                        media_type=att_type,
                    )
                    if candidate_media and candidate_media.get("oversized"):
                        oversized_candidates.append(candidate_media)
                        if att_type in {"video", "video_note"}:
                            # Do not silently replace a high-quality source with a
                            # smaller rendition if the preferred candidate is too large.
                            oversized_video_candidate = True
                            break
                        continue
                    if not candidate_media or not candidate_media.get("bytes"):
                        continue
                    media_kind = _media_payload_kind(candidate_media)
                    expected_type = (
                        "video" if att_type in {"video", "video_note"} or msg.get("video_note_hint")
                        else "audio" if msg.get("voice_hint") else ""
                    )
                    if expected_type and media_kind != expected_type:
                        debug_logger.warning(
                            "MAX_MEDIA_ATTACHMENT_KIND_MISMATCH chat_id=%s source_id=%s expected=%s detected=%s content_type=%s bytes=%s",
                            chat_id, msg.get("source_id") or msg.get("idx"), expected_type,
                            media_kind or "unknown", candidate_media.get("content_type") or "<none>",
                            len(candidate_media.get("bytes") or b""),
                        )
                        continue
                    if not expected_type and att_type in {"image", "sticker"} and media_kind == "video":
                        # MAX animated stickers can be exposed by a sticker card
                        # instead of a <video> node. Trust the downloaded container
                        # signature so WebM/MP4 reaches Telegram as a video.
                        att_type = "video"
                        candidate_media["filename"] = _media_filename(
                            candidate_media.get("filename", ""), source_url,
                            candidate_media.get("content_type", ""), candidate_media["bytes"], "video",
                        )
                    candidate_media["type"] = (
                        "video_note" if expected_type == "video" and msg.get("video_note_hint")
                        else "voice" if expected_type == "audio" else att_type
                    )
                    if att_type in {"video", "video_note"} and attachment.get("duration"):
                        try:
                            candidate_media["duration"] = float(attachment["duration"])
                        except (TypeError, ValueError):
                            pass
                    downloaded_candidates.append(candidate_media)

                if downloaded_candidates and not oversized_video_candidate:
                    if att_type in {"video", "video_note"}:
                        media = max(downloaded_candidates, key=lambda item: len(item.get("bytes") or b""))
                        debug_logger.info(
                            "MAX_VIDEO_SOURCE_SELECTED chat_id=%s source_id=%s candidates=%s candidate_bytes=%s selected_bytes=%s selected_type=%s",
                            chat_id, msg.get("source_id") or msg.get("idx"), len(downloaded_candidates),
                            sorted([len(item.get("bytes") or b"") for item in downloaded_candidates], reverse=True),
                            len(media.get("bytes") or b""), media.get("content_type") or "<none>",
                        )
                    else:
                        media = downloaded_candidates[0]
                    poster_url = str(attachment.get("poster") or "").strip()
                    if att_type == "video" and poster_url:
                        try:
                            poster_media = get_media_bytes(
                                poster_url,
                                media_type="image",
                                chat_id=chat_id,
                                context=context,
                                page=page,
                            )
                            if poster_media and poster_media.get("bytes") and poster_media.get("type") == "image":
                                media["thumbnail_bytes"] = poster_media["bytes"]
                        except Exception as exc:
                            debug_logger.info(
                                "MAX_VIDEO_POSTER_FETCH_FAILED chat_id=%s source_id=%s error=%s",
                                chat_id, msg.get("source_id") or msg.get("idx"), log_preview(exc, 160),
                            )
                    media_files.append(media)
                elif oversized_candidates or oversized_video_candidate:
                    msg["_oversized_media"] = True
            # Exact media element fallback: read bytes from the <audio>/<video>
            # belonging to this message card only. No page-wide resource scan.
            if not has_expected_rich_media():
                expected_direct = "video_note" if msg.get("video_note_hint") else "voice" if msg.get("voice_hint") else ""
                if expected_direct:
                    media_files.extend(_read_media_element_bytes(page, msg, expected_direct, chat_id=chat_id))
            if not has_expected_rich_media():
                media_files.extend(_extract_live_rich_media(page, msg, chat_id=chat_id))
            if not has_expected_rich_media() and (msg.get("voice_hint") or msg.get("video_note_hint")):
                expected_type = "video_note" if msg.get("video_note_hint") else "voice"
                media_files.extend(_take_preloaded_media(page, msg, expected_type, chat_id))
            if not has_expected_rich_media() and (
                bool(msg.get("voice_hint")) or bool(msg.get("video_note_hint")) or
                (re.search(r"^\d{1,2}:\d{2}$", str(msg.get("text") or "").strip()) and
                 (msg.get("attachments") or msg.get("voice_hint") or msg.get("video_note_hint")))
            ):
                expected_type = "video_note" if bool(msg.get("video_note_hint")) else "voice"
                clicked_media = _capture_media_after_click(page,msg,expected_type=expected_type,chat_id=chat_id)
                media_files.extend(clicked_media)
                _claim_preloaded_media(page, clicked_media)
                if not has_expected_rich_media():
                    _activate_media_card(page, msg, chat_id=chat_id)
                    page.wait_for_timeout(500)
                    media_files.extend(_extract_live_rich_media(page, msg, chat_id=chat_id))
                if msg.get("video_note_hint") and not has_expected_rich_media():
                    # Some MAX builds draw circular video messages into a canvas
                    # and expose no downloadable <video> URL. Record that exact
                    # card as a Telegram video note instead of dropping it.
                    media_files.extend(_capture_video_canvas(page, msg, chat_id=chat_id))
            if msg.get("download_click_id") and not media_files:
                click_type = msg.get("download_click_type") or "document"
                media = _download_document_from_message_card(
                    page=page,
                    context=context,
                    msg=msg,
                    chat_id=chat_id,
                    media_type=click_type,
                )
                if media and media.get("oversized"):
                    msg["_oversized_media"] = True
                elif media and media.get("bytes"):
                    media_files.append(media)
            if not any(m.get("type") == "document" for m in media_files):
                has_file_hint = bool(
                    re.search(
                        r"\.(?:pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|txt|rtf|odt|ods|odp)\b|скачать|download|\bpdf\b",
                        msg.get("text", "") or "",
                        re.I,
                    )
                    or msg.get("download_click_id")
                    or msg.get("download_click_filename")
                )
                # A message with an exact download control was already tried
                # above when it had no media. Don't click that same control a
                # second time after a failed attempt; when other media exists,
                # this remains the one attempt to fetch an additional file.
                if has_file_hint and (not msg.get("download_click_id") or media_files):
                    media = _download_document_from_message_card(
                        page=page,
                        context=context,
                        msg=msg,
                        chat_id=chat_id,
                    )
                    if media and media.get("oversized"):
                        msg["_oversized_media"] = True
                    elif media and media.get("bytes"):
                        media_files.append(media)
            if msg.get("animated_emoji_hint") and emoji_only and msg.get("emoji_texts"):
                # MAX animates some standalone glyphs as media. Preserve their Unicode
                # form so Telegram receives an ordinary emoji instead of a video/sticker.
                msg["text"] = "".join(str(value) for value in msg.get("emoji_texts") or [])
            elif msg.get("animated_emoji_hint") and emoji_only:
                has_animation_payload = any(media.get("type") in {"video", "animation"} for media in media_files)
                can_replace_still = not media_files or (
                    len(media_files) == 1 and media_files[0].get("type") in {"image", "sticker"}
                )
                if not has_animation_payload and can_replace_still:
                    animated_emoji = _capture_animated_sticker(
                        page, msg, chat_id=chat_id, media_kind="emoji"
                    )
                    if animated_emoji:
                        media_files = animated_emoji
                        msg["_captured_animated_emoji"] = True
            if msg.get("sticker_hint"):
                has_animation_payload = any(media.get("type") in {"video", "animation"} for media in media_files)
                can_replace_still = not media_files or (
                    len(media_files) == 1 and media_files[0].get("type") in {"image", "sticker"}
                )
                if not has_animation_payload and can_replace_still:
                    recorded_sticker = _capture_animated_sticker(page, msg, chat_id=chat_id)
                    if recorded_sticker:
                        media_files = recorded_sticker
            video_preview_omitted = bool(
                image_video_fallbacks
                and not any(_media_payload_kind(media) == "video" for media in media_files)
            )
            if video_preview_omitted:
                debug_logger.warning(
                    "MAX_VIDEO_PREVIEW_OMITTED chat_id=%s source_id=%s previews=%s",
                    chat_id, msg.get("source_id") or msg.get("idx"),
                    [(len(media.get("bytes") or b""), media.get("content_type") or "") for media in image_video_fallbacks],
                )
            unique_media = []
            seen_media_hashes = set()
            seen_direct_visual_hashes = []
            duplicate_media_count = 0
            visual_duplicate_count = 0
            if msg.get("sticker_hint"):
                for media in media_files:
                    if media.get("type") in {"image", "sticker"}:
                        media["_sticker_fallback"] = True
            if any(isinstance(media, dict) and media.get("oversized") for media in media_files):
                msg["_oversized_media"] = True
            for media in media_files:
                if media.get("type") == "image" and not media.get("_sticker_fallback"):
                    media["filename"] = _media_filename(
                        media.get("filename") or "",
                        str(media.get("url") or ""),
                        str(media.get("content_type") or ""),
                        bytes(media.get("bytes") or b""),
                        "image",
                    )
                if str(media.get("url") or "").strip() in emoji_image_urls:
                    debug_logger.info(
                        "MAX_EMOJI_MEDIA_SKIPPED chat_id=%s source_id=%s media_type=%s",
                        chat_id, msg.get("source_id") or msg.get("idx"), media.get("type"),
                    )
                    continue
                payload_kind = _media_payload_kind(media)
                if media.get("type") in {"document", "file", "unknown"} and payload_kind == "video":
                    # MAX can expose an MP4 through a generic download card, especially
                    # when the video element itself is lazy-loaded. Keep it as video so
                    # Telegram can play it inline and include it in a mixed album.
                    media["type"] = "video"
                    media["filename"] = _media_filename(
                        media.get("filename", ""), str(media.get("url") or ""),
                        media.get("content_type", ""), bytes(media.get("bytes") or b""), "video",
                    )
                    debug_logger.info(
                        "MAX_MEDIA_DOCUMENT_RECLASSIFIED chat_id=%s source_id=%s bytes=%s filename=%s",
                        chat_id, msg.get("source_id") or msg.get("idx"),
                        len(media.get("bytes") or b""), media.get("filename") or "<none>",
                    )
                elif media.get("type") in {"video", "video_note"}:
                    media["filename"] = _media_filename(
                        media.get("filename", ""), str(media.get("url") or ""),
                        media.get("content_type", ""), bytes(media.get("bytes") or b""), media["type"],
                    )
                if (msg.get("video_note_hint") or msg.get("voice_hint")) and not _media_satisfies_hint(media, msg):
                    debug_logger.warning(
                        "MAX_MEDIA_PAYLOAD_KIND_MISMATCH chat_id=%s source_id=%s expected=%s detected=%s content_type=%s bytes=%s",
                        chat_id, msg.get("source_id") or msg.get("idx"),
                        "video" if msg.get("video_note_hint") else "audio",
                        _media_payload_kind(media) or "unknown", media.get("content_type") or "<none>",
                        len(media.get("bytes") or b"")
                    )
                    continue
                if msg.get("video_note_hint") and media.get("type") == "video":
                    media["type"] = "video_note"
                elif msg.get("voice_hint") and media.get("type") == "audio":
                    media["type"] = "voice"
                if media.get("_sticker_fallback"):
                    media = _record_animated_image_as_video(media, chat_id=chat_id)
                    if media.get("type") in {"image", "sticker"}:
                        media = _prepare_static_sticker_image(media, chat_id=chat_id)
                else:
                    media = _record_animated_image_as_video(media, chat_id=chat_id)
                media = _prepare_video_note_for_telegram(media, chat_id=chat_id)
                data = media.get("bytes")
                if not isinstance(data, (bytes, bytearray)) or not data:
                    continue
                media_limit = MAX_MEDIA_DOWNLOAD_BYTES
                if len(data) > media_limit:
                    msg["_oversized_media"] = True
                    _media_size_limit_marker(
                        chat_id, str(media.get("url") or ""), media.get("type", "media"),
                        len(data), media_limit,
                    )
                    continue
                media_hash = get_media_hash(data=data)
                visual_hash = _image_visual_hash(bytes(data)) if media.get("type") == "image" else None
                visual_cache_hash = _visual_cache_key(visual_hash) if visual_hash else ""
                media_identity = (
                    visual_cache_hash
                    if media.get("visual_fallback") and visual_cache_hash
                    else str(media.get("dedupe_hash") or media_hash)
                )
                if media_identity in seen_media_hashes:
                    duplicate_media_count += 1
                    continue
                if media.get("visual_fallback") and visual_hash and any(
                    _similar_visual_image(visual_hash, previous_hash)
                    for previous_hash in seen_direct_visual_hashes
                ):
                    visual_duplicate_count += 1
                    continue
                seen_media_hashes.add(media_identity)
                media["hash"] = visual_cache_hash if media.get("visual_fallback") and visual_cache_hash else media_hash
                if visual_cache_hash:
                    media["visual_hash"] = visual_cache_hash
                    media["visual_color"] = _image_color_key(bytes(data))
                    media["photo_fingerprint"] = _photo_content_fingerprint(bytes(data))
                unique_media.append(media)
                if media.get("type") == "image" and visual_hash:
                    seen_direct_visual_hashes.append(visual_hash)
            message_text = "" if msg.get("_captured_animated_emoji") else msg.get("text", "")
            document_filename_hints = [msg.get("download_click_filename", "")]
            if msg.get("download_click_id"):
                document_filename_hints.append("__MAX_FILE_CARD__")
            document_filename_hints.extend(
                str(document.get("filename") or "")
                for document in (msg.get("documents") or [])
                if isinstance(document, dict)
            )
            document_filename_hints.extend(
                str(attachment.get("filename") or "")
                for attachment in (msg.get("attachments") or [])
                if isinstance(attachment, dict)
                and str(attachment.get("type") or "").casefold()
                in {"document", "file", "unknown"}
            )
            message_text = _strip_document_tile_metadata(
                message_text, unique_media, filename_hints=document_filename_hints
            )
            human_posts.append({
                "source_id": msg.get("source_id", ""),
                "source_id_is_index": bool(msg.get("source_id_is_index")),
                "row_identity": _message_baseline_identity(msg),
                "idx": msg.get("idx"),
                "data_message_id": msg.get("data_message_id", ""),
                "mid": msg.get("mid", ""),
                "data_id": msg.get("data_id", ""),
                "name": msg.get("name", "Аноним"),
                "text": message_text,
                "inline_links": msg.get("inline_links", []),
                "emoji_texts": [] if msg.get("_captured_animated_emoji") else msg.get("emoji_texts", []),
                "emoji_image_urls": sorted(emoji_image_urls),
                "time": msg.get("time", ""),
                "date": msg.get("date", ""),
                "date_source": msg.get("date_source", "unresolved"),
                "location": msg.get("location"),
                "poll": msg.get("poll"),
                "contact": msg.get("contact"),
                "special": {
                    "location": msg.get("location"),
                    "poll": msg.get("poll"),
                    "contact": msg.get("contact"),
                },
                "media_files": unique_media,
                "media_omitted": bool(msg.get("_oversized_media")),
                "video_preview_omitted": video_preview_omitted,
                "photo_visual_hint": bool(msg.get("photo_visual_hint")),
                "voice_hint": bool(msg.get("voice_hint")),
                "video_note_hint": bool(msg.get("video_note_hint")),
                "is_outgoing": bool(msg.get("is_outgoing")),
                "media_duration_seconds": float(msg.get("media_duration_seconds") or 0),

            })
            parsed_post = human_posts[-1]
            if preview_record is not None and not _preview_media_matches_record(parsed_post, preview_record, msg):
                raise RuntimeError("MAX_PREVIEW_MEDIA_NOT_VERIFIED")
            parsed_types = [m.get("type", "unknown") for m in unique_media]
            media_info = [
                (m.get("type"), len(m.get("bytes") or b""), m.get("content_type") or "",
                 m.get("filename") or "", (m.get("bytes") or b"")[:16].hex())
                for m in unique_media
            ]
            debug_logger.info(
                "MAX_PARSED chat_id=%s source_id=%s date=%s date_source=%s time=%s duration=%ss media=%s candidates=%s "
                "emoji=%s emoji_image_candidates=%s poll=%s contact=%s voice_hint=%s video_note_hint=%s hint_debug=%s text=%s",
                chat_id,
                parsed_post.get("source_id") or parsed_post.get("idx"),
                parsed_post.get("date") or "<missing>",
                parsed_post.get("date_source") or "unresolved",
                parsed_post.get("time") or "<missing>",
                parsed_post.get("media_duration_seconds") or 0,
                media_info,
                [
                    (a.get("type"), 1 + len(a.get("source_urls") or []), a.get("duration") or 0)
                    for a in (msg.get("attachments") or []) if isinstance(a, dict)
                ],
                log_preview("".join(str(x) for x in (parsed_post.get("emoji_texts") or [])), 80) or "<none>",
                len(msg.get("emoji_image_urls") or []),
                log_preview(json.dumps(parsed_post.get("poll"), ensure_ascii=False), 220) if parsed_post.get("poll") else "<none>",
                bool((parsed_post.get("contact") or {}).get("is_contact")),
                bool(parsed_post.get("voice_hint")),
                bool(parsed_post.get("video_note_hint")),
                log_preview(msg.get("media_hint_debug"), 200) or "<none>",
                log_preview(parsed_post.get("text")),
            )
            if not parsed_post.get("date"):
                debug_logger.warning(
                    "MAX_DATE_MISSING chat_id=%s source_id=%s source=%s time=%s text=%s",
                    chat_id, parsed_post.get("source_id") or parsed_post.get("idx"),
                    parsed_post.get("date_source") or "unresolved",
                    parsed_post.get("time") or "<missing>", log_preview(parsed_post.get("text"))
                )
            if msg.get("emoji_image_urls") and not parsed_post.get("emoji_texts"):
                debug_logger.warning(
                    "MAX_EMOJI_UNICODE_UNRESOLVED chat_id=%s source_id=%s image_candidates=%s text=%s",
                    chat_id, parsed_post.get("source_id") or parsed_post.get("idx"),
                    len(msg.get("emoji_image_urls") or []), log_preview(parsed_post.get("text")) or "<empty>"
                )
            if (parsed_post.get("voice_hint") or parsed_post.get("video_note_hint")) and not any(
                t in {"voice", "audio", "video", "video_note"} for t in parsed_types
            ):
                debug_logger.error(
                    "MAX_MEDIA_NOT_EXTRACTED chat_id=%s source_id=%s voice_hint=%s video_note_hint=%s",
                    chat_id, parsed_post.get("source_id") or parsed_post.get("idx"),
                    bool(parsed_post.get("voice_hint")), bool(parsed_post.get("video_note_hint"))
                )
            if parsed_post.get("poll") and not (parsed_post["poll"].get("options") or []):
                debug_logger.warning(
                    "MAX_POLL_WITHOUT_OPTIONS chat_id=%s source_id=%s question=%s raw=%s",
                    chat_id, parsed_post.get("source_id") or parsed_post.get("idx"),
                    log_preview(parsed_post["poll"].get("question")),
                    log_preview(parsed_post["poll"].get("raw_text"))
                )
            if (parsed_post.get("contact") or {}).get("is_contact") and not (parsed_post["contact"].get("phone") or "").strip():
                debug_logger.warning(
                    "MAX_CONTACT_PHONE_MISSING chat_id=%s source_id=%s name=%s",
                    chat_id, parsed_post.get("source_id") or parsed_post.get("idx"),
                    log_preview(parsed_post["contact"].get("first_name"))
                )
            if duplicate_media_count or visual_duplicate_count:
                debug_logger.warning(
                    "MAX_DUPLICATE_MEDIA_REMOVED chat_id=%s source_id=%s exact=%s visual_fallback=%s",
                    chat_id, parsed_post.get("source_id") or parsed_post.get("idx"),
                    duplicate_media_count, visual_duplicate_count
                )
            for media in unique_media:
                spool_path = _spool_media_payload(
                    media, chat_id, parsed_post.get("source_id") or parsed_post.get("idx") or "?"
                )
                if spool_path:
                    media_spool_paths.append(spool_path)
                elif media.pop("spool_failed", False):
                    parsed_post["media_omitted"] = True
                    try:
                        parsed_post["media_files"].remove(media)
                    except ValueError:
                        pass
            if post_callback is not None:
                post_callback(parsed_post)

        if len(human_posts) > MAX_MESSAGES_TO_PARSE:
            debug_logger.error(
                "MAX_OUTPUT_LIMIT_ENFORCED chat_id=%s parsed_posts=%s max_messages=%s",
                chat_id, len(human_posts), MAX_MESSAGES_TO_PARSE,
            )
            human_posts = human_posts[-MAX_MESSAGES_TO_PARSE:] if MAX_MESSAGES_TO_PARSE else []

        if preview_record is None:
            recent_post_hashes_by_chat[chat_id] = {
                _get_post_content_signature(post) for post in human_posts
            }

        media_counts = {}
        for post in human_posts:
            for media in post.get("media_files", []) or []:
                media_type = str(media.get("type") or "unknown")
                media_counts[media_type] = media_counts.get(media_type, 0) + 1
        debug_logger.info(
            "MAX_PARSE_COMPLETE chat_id=%s posts=%s media=%s missing_dates=%s voice_hints=%s circle_hints=%s polls=%s closed_polls=%s contacts=%s",
            chat_id, len(human_posts), media_counts,
            sum(not bool(post.get("date")) for post in human_posts),
            sum(bool(post.get("voice_hint")) for post in human_posts),
            sum(bool(post.get("video_note_hint")) for post in human_posts),
            sum(bool(post.get("poll")) for post in human_posts),
            sum(bool((post.get("poll") or {}).get("is_closed")) for post in human_posts),
            sum(bool((post.get("contact") or {}).get("is_contact")) for post in human_posts),
        )

        parse_completed = True
        return human_posts

    except Exception as exc:
        debug_logger.exception("MAX_PARSE_FAILED chat_id=%s error=%s", chat_id, log_preview(exc, 300))
        print(f"[{chat_id}] ❌ Внутренняя ошибка парсера MAX; traceback:")
        traceback.print_exc()
        raise
    finally:
        if not parse_completed:
            for path in media_spool_paths:
                try:
                    os.remove(path)
                except OSError:
                    pass
        try:
            if page and getattr(page, "_max_media_response_listener", None):
                page.remove_listener("response", page._max_media_response_listener)
        except Exception:
            pass
        try:
            if context:
                context.close()
        except Exception:
            pass
        try:
            if browser:
                browser.close()
        except Exception:
            pass
        try:
            if pw:
                pw.stop()
        except Exception:
            pass


def _normalize_max_photo_upload(item: dict, chat_id: int) -> dict:
    """Re-encode Telegram's photo variant as a plain JPEG/PNG for MAX's uploader."""
    raw = item.get("bytes")
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        return item
    try:
        from PIL import Image, ImageOps
        with Image.open(io.BytesIO(bytes(raw))) as opened:
            if max(opened.size or (0, 0)) > 20000:
                raise ValueError("image dimensions exceed safe upload limit")
            opened.load()
            image = ImageOps.exif_transpose(opened)
            resampling = getattr(getattr(Image, "Resampling", Image), "LANCZOS", 1)
            image.thumbnail((4096, 4096), resampling)
            has_alpha = "A" in image.getbands() or "transparency" in image.info
            output = io.BytesIO()
            if has_alpha:
                image.convert("RGBA").save(output, format="PNG", optimize=True)
                item["filename"] = "photo.png"
                item["mime_type"] = "image/png"
            else:
                image.convert("RGB").save(
                    output, format="JPEG", quality=92, optimize=True, progressive=False
                )
                item["filename"] = "photo.jpg"
                item["mime_type"] = "image/jpeg"
            item["bytes"] = output.getvalue()
        debug_logger.info(
            "MAX_PHOTO_NORMALIZED chat_id=%s bytes_before=%s bytes_after=%s type=%s",
            chat_id, len(raw), len(item["bytes"]), item["mime_type"],
        )
    except Exception as error:
        # Keep the original if Pillow cannot decode an uncommon but valid image.
        debug_logger.warning(
            "MAX_PHOTO_NORMALIZE_SKIPPED chat_id=%s error_type=%s detail=%s",
            chat_id, type(error).__name__, log_preview(error, 160),
        )
    return item


def _select_max_composer_upload(page, upload_payload, expected_count: int) -> str:
    """Attach files through MAX's visible composer control or its own wrapper."""
    payload_items = upload_payload if isinstance(upload_payload, (list, tuple)) else [upload_payload]
    mime_types = [str(item.get("mimeType") or "").lower() for item in payload_items if isinstance(item, dict)]
    if any(mime.startswith(("image/", "video/")) for mime in mime_types):
        menu_kind = "photo_video"
    elif any(mime.startswith("audio/") for mime in mime_types):
        menu_kind = "audio"
    else:
        menu_kind = "file"

    def choose_from_open_upload_menu() -> bool:
        """Handle MAX variants where Upload file first opens a small media menu."""
        try:
            menus = page.locator('[role="menu"], [role="dialog"], [data-state="open"]')
            for menu_index in range(min(menus.count(), 8)):
                menu = menus.nth(menu_index)
                try:
                    if not menu.is_visible(timeout=150):
                        continue
                except Exception:
                    continue
                entries = menu.locator(
                    '[role="menuitem"], [role="option"], button, [role="button"], li'
                )
                candidates = []
                for entry_index in range(min(entries.count(), 12)):
                    entry = entries.nth(entry_index)
                    try:
                        if not entry.is_visible(timeout=150):
                            continue
                        label = " ".join((entry.inner_text(timeout=200) or "").split())
                        if not label:
                            continue
                        if menu_kind == "photo_video":
                            score = 100 if re.search(r"photo|video|gallery|camera|фото|видео|галере|камера", label, re.I) else 0
                            if re.search(r"file|document|файл|документ", label, re.I):
                                score -= 80
                        elif menu_kind == "audio":
                            score = 100 if re.search(r"audio|voice|music|голос|аудио|музык", label, re.I) else 0
                            if re.search(r"photo|video|image|фото|видео|изображ", label, re.I):
                                score -= 80
                        else:
                            score = 100 if re.search(r"file|document|файл|документ", label, re.I) else 0
                        if score <= 0:
                            continue
                        candidates.append((score, entry_index, entry))
                    except Exception:
                        continue
                for _, entry_index, entry in sorted(candidates, key=lambda row: (-row[0], row[1])):
                    try:
                        with page.expect_file_chooser(timeout=2500) as chooser_info:
                            entry.click(timeout=1000)
                        chooser_info.value.set_files(upload_payload, timeout=8000)
                        return True
                    except Exception:
                        continue
        except Exception:
            pass
        return False

    upload_button = page.get_by_role(
        "button", name=re.compile(r"upload file|загрузить файл", re.I)
    )
    upload_button_count = upload_button.count()
    for index in range(min(upload_button_count, 3)):
        candidate = upload_button.nth(index)
        click_error = None
        try:
            if not candidate.is_visible(timeout=300) or not candidate.is_enabled(timeout=300):
                continue
            with page.expect_file_chooser(timeout=1500) as chooser_info:
                try:
                    candidate.click(timeout=1000)
                except Exception as error:
                    click_error = error
                    raise
            chooser_info.value.set_files(upload_payload, timeout=8000)
            return f"composer-upload-button:{index}"
        except Exception as error:
            # MAX can leave an overlay above the toolbar or open a media menu
            # instead of a native chooser. Handle that menu before retrying via DOM.
            if click_error is None and choose_from_open_upload_menu():
                return f"composer-upload-menu:{index}"
        try:
            with page.expect_file_chooser(timeout=3000) as chooser_info:
                candidate.evaluate("el => el.click()", timeout=800)
            chooser_info.value.set_files(upload_payload, timeout=8000)
            return f"composer-upload-button-js:{index}"
        except Exception:
            if choose_from_open_upload_menu():
                return f"composer-upload-menu:{index}"

    # Some MAX builds expose only an icon/title, or expose a named button which
    # does not open the chooser directly. Inspect composer-local controls too.
    button_order = page.evaluate("""() => {
            const visible = el => {
                const r=el.getBoundingClientRect(), s=getComputedStyle(el);
                return r.width>0&&r.height>0&&s.display!=='none'&&
                    s.visibility!=='hidden'&&Number(s.opacity||1)>0;
            };
            const composer=document.querySelector('[data-max-parser-send-composer="true"]');
            if(!composer)return [];
            const cr=composer.getBoundingClientRect();
            return [...document.querySelectorAll('button,[role="button"],[aria-label],[title]')]
                .map((el,index)=>{
                    if(!visible(el))return null;
                    const r=el.getBoundingClientRect();
                    const label=[el.innerText,el.getAttribute('aria-label'),el.title,
                        el.getAttribute('data-testid'),el.className].filter(Boolean).join(' ').toLowerCase();
                    if(!/(attach|file|media|photo|image|upload|прикреп|влож|файл|медиа|фото|изображ|скрепк)/i.test(label))return null;
                    if(r.top<window.innerHeight*.45||Math.abs(r.top-cr.top)>180)return null;
                    return {index,score:100-Math.min(Math.abs((r.left+r.width/2)-cr.left),100)};
                }).filter(Boolean).sort((a,b)=>b.score-a.score).slice(0,4).map(x=>x.index);
        }""")
    controls = page.locator('button,[role="button"],[aria-label],[title]')
    for index in button_order:
        candidate = controls.nth(int(index))
        click_error = None
        try:
            with page.expect_file_chooser(timeout=2500) as chooser_info:
                try:
                    candidate.click(timeout=1000)
                except Exception as error:
                    click_error = error
                    raise
            chooser_info.value.set_files(upload_payload, timeout=8000)
            return f"composer-control:{int(index)}"
        except Exception:
            if click_error is None and choose_from_open_upload_menu():
                return f"composer-control-menu:{int(index)}"
        try:
            with page.expect_file_chooser(timeout=3000) as chooser_info:
                candidate.evaluate("el => el.click()", timeout=800)
            chooser_info.value.set_files(upload_payload, timeout=8000)
            return f"composer-control-js:{int(index)}"
        except Exception:
            if choose_from_open_upload_menu():
                return f"composer-control-menu:{int(index)}"

    file_order = page.evaluate("""() => {
        const inputs=[...document.querySelectorAll('input[type="file"]')];
        const composer=document.querySelector('[data-max-parser-send-composer="true"]');
        if(!composer)return inputs.map((_,index)=>index);
        const cr=composer.getBoundingClientRect();
        return inputs.map((el,index)=>{
            const r=el.getBoundingClientRect();
            const accept=(el.getAttribute('accept')||'').toLowerCase();
            const trigger=el.closest('.btn,[role="button"],button,label')||el.parentElement;
            const meta=[el.getAttribute('aria-label'),el.title,el.className,
                el.getAttribute('data-testid'),trigger?.innerText,trigger?.getAttribute('aria-label'),
                trigger?.title,trigger?.className].filter(Boolean).join(' ').toLowerCase();
            let score=0;
            if(/image|video|audio|application|\\*/.test(accept))score+=35;
            if(/attach|file|media|photo|upload|влож|файл|медиа|фото/i.test(meta))score+=45;
            if(/upload file|загрузить файл|прикрепить файл/i.test(meta))score+=80;
            if(r.top>window.innerHeight*.45)score+=12;
            if(Math.abs(r.top-cr.top)<220)score+=20;
            const parent=el.closest('form,[class*="composer" i],[class*="message" i]');
            if(parent&&parent.contains(composer))score+=60;
            return {index,score};
        }).sort((a,b)=>b.score-a.score).slice(0,12).map(x=>x.index);
    }""")
    file_inputs = page.locator('input[type="file"]')
    for index in file_order:
        try:
            candidate = file_inputs.nth(int(index))
            trigger = candidate.locator("xpath=..")
            try:
                with page.expect_file_chooser(timeout=1600) as chooser_info:
                    trigger.click(timeout=1000, force=True)
                chooser_info.value.set_files(upload_payload, timeout=8000)
                return f"chooser-input-parent:{int(index)}"
            except Exception:
                # Keep the wrapper's UI state, then dispatch Playwright's normal
                # input/change events on this associated composer input.
                candidate.set_input_files(upload_payload, timeout=8000)
                received_count = candidate.evaluate(
                    "el => el.files ? el.files.length : 0", timeout=1000
                )
                if int(received_count or 0) == expected_count:
                    return f"wrapper-input-change:{int(index)}"
        except Exception:
            continue
    raise RuntimeError("MAX_UPLOAD_CONTROL_NOT_FOUND")


def _click_live_max_send_control(page, send_control, upload_payload, before_tail, tail_snapshot):
    """Click the pinned live composer control, reranking only after a DOM refresh."""
    try:
        send_control.click(timeout=1400)
        return ""
    except Exception as click_error:
        if not upload_payload:
            raise
        if tail_snapshot() != before_tail:
            # The click may have submitted the attachment before Playwright
            # timed out. Do not click again; the caller verifies the new media row.
            return "click-timeout-tail-changed"
        clicked = page.evaluate("""() => {
            const composer=document.querySelector('[data-max-parser-send-composer="true"]');
            if(!composer)return null;
            const c=composer.getBoundingClientRect();
            const shell=composer.closest('form,[class*="composer" i],[class*="message" i]')||composer.parentElement?.parentElement;
            const visible=el=>{
                const r=el.getBoundingClientRect(),s=getComputedStyle(el);
                return r.width>0&&r.height>0&&s.display!=='none'&&s.visibility!=='hidden'&&
                    Number(s.opacity||1)>0&&!el.disabled&&el.getAttribute('aria-disabled')!=='true';
            };
            const controls=[...document.querySelectorAll('button,[role="button"],input[type="submit"]')]
                .filter(el=>visible(el)&&!el.closest('[data-testid="popoverPortal"],.popoverPortal,[role="presentation"],[class*="backdrop" i],.item'));
            const forbidden=/(attach|file|media|photo|image|upload|emoji|sticker|gif|voice|audio|microphone|record|call|camera|прикреп|влож|файл|медиа|фото|смайл|стикер|голос|запис|звон|камера)/i;
            const label=el=>[el.innerText,el.getAttribute('aria-label'),el.title,el.getAttribute('data-testid'),el.className,el.type].filter(Boolean).join(' ').toLowerCase();
            const primary=controls.map(el=>{
                const r=el.getBoundingClientRect(),l=label(el);
                if(!/(отправ|send|submit)/i.test(l))return null;
                const inShell=Boolean(shell&&shell.contains(el));
                const inDialog=Boolean(el.closest('[role="dialog"],[class*="modal" i],[class*="preview" i]'));
                const dy=Math.abs((r.top+r.height/2)-(c.top+c.height/2));
                if((!inShell&&!inDialog)||(inShell&&(dy>150||r.left<c.left+c.width*.4)))return null;
                return {el,score:(inDialog?200:0)+(inShell?50:0)+(el.type==='submit'?80:0)-dy};
            }).filter(Boolean).sort((a,b)=>b.score-a.score);
            let target=primary[0]?.el;
            if(!target){
                target=controls.filter(el=>{
                    const r=el.getBoundingClientRect(),l=label(el);
                    const dy=Math.abs((r.top+r.height/2)-(c.top+c.height/2));
                    return !el.hasAttribute('aria-haspopup')&&!forbidden.test(l)&&dy<=100&&
                        r.top>=window.innerHeight*.55&&r.left+r.width/2>=c.left+c.width*.45;
                }).sort((a,b)=>b.getBoundingClientRect().left-a.getBoundingClientRect().left)[0]||null;
            }
            if(!target)return null;
            const r=target.getBoundingClientRect();
            const info=[target.tagName,String(target.className||'').slice(0,70),
                String(target.getAttribute('aria-label')||target.title||'').slice(0,50),
                Math.round(r.left),Math.round(r.top)].join(':');
            target.click();
            return info;
        }""")
        if not clicked:
            raise RuntimeError(
                "MAX_SEND_CONTROL_NOT_FOUND_AFTER_RERENDER: "
                + log_preview(click_error, 180)
            ) from click_error
        return f"js-rerender-fallback:{clicked}"


def _pin_live_max_send_control(page, upload_payload=False):
    """Find and pin the send button in one DOM pass; never reuse a global nth index."""
    token = f"max-parser-send-{time.time_ns()}"
    selected = page.evaluate("""([token, hasUpload]) => {
        const composer=document.querySelector('[data-max-parser-send-composer="true"]');
        if(!composer)return null;
        const c=composer.getBoundingClientRect();
        const shell=composer.closest('form,[class*="composer" i],[class*="message" i]')||composer.parentElement?.parentElement;
        const visible=el=>{
            const r=el.getBoundingClientRect(),s=getComputedStyle(el);
            return r.width>0&&r.height>0&&s.display!=='none'&&s.visibility!=='hidden'&&
                Number(s.opacity||1)>0&&!el.disabled&&el.getAttribute('aria-disabled')!=='true';
        };
        const forbidden=/(attach|file|media|photo|image|upload|emoji|sticker|gif|voice|audio|microphone|record|call|camera|прикреп|влож|файл|медиа|фото|смайл|стикер|голос|запис|звон|камера)/i;
        const label=el=>[el.innerText,el.getAttribute('aria-label'),el.title,
            el.getAttribute('data-testid'),el.className,el.type].filter(Boolean).join(' ').toLowerCase();
        const controls=[...document.querySelectorAll('button,[role="button"],input[type="submit"]')]
            .filter(el=>visible(el)&&!el.closest('[data-testid="popoverPortal"],.popoverPortal,[role="presentation"],[class*="backdrop" i],.item'));
        const candidates=controls.map(el=>{
            const r=el.getBoundingClientRect(),l=label(el);
            const inShell=Boolean(shell&&shell.contains(el));
            const inDialog=Boolean(el.closest('[role="dialog"],[class*="modal" i],[class*="preview" i]'));
            const dy=Math.abs((r.top+r.height/2)-(c.top+c.height/2));
            const namedSend=/(отправ|send|submit)/i.test(l);
            if(hasUpload){
                if((!inShell&&!inDialog)||(inShell&&(dy>150||r.left<c.left+c.width*.4)))return null;
                if(!namedSend&&forbidden.test(l))return null;
                if(!namedSend&&(dy>100||r.top<window.innerHeight*.55||r.left+r.width/2<c.left+c.width*.45))return null;
            }else{
                if(!namedSend||(!inShell&&!inDialog))return null;
            }
            const score=(namedSend?10000:0)+(inDialog?500:0)+(inShell?300:0)+
                (el.type==='submit'?150:0)-dy+r.left*.01;
            return {el,score};
        }).filter(Boolean).sort((a,b)=>b.score-a.score);
        const target=candidates[0]?.el;
        if(!target)return null;
        target.setAttribute('data-max-parser-send-control',token);
        const r=target.getBoundingClientRect();
        return [target.tagName,String(target.className||'').slice(0,60),
            String(target.getAttribute('aria-label')||target.title||target.innerText||'').slice(0,40),
            Math.round(r.left),Math.round(r.top)].join(':');
    }""", [token, bool(upload_payload)])
    if not selected:
        return None, ""
    locator = page.locator(f'[data-max-parser-send-control="{token}"]').first
    try:
        if locator.is_visible(timeout=150) and locator.is_enabled(timeout=150):
            return locator, str(selected)
    except Exception:
        pass
    return None, str(selected)


def _new_max_upload_rows(rows, before_ids, before_signatures,
                         expected_kinds=(), require_outgoing=False):
    """Return newly rendered attachment rows, optionally requiring evidence they are ours."""
    expected_kinds = {str(kind or "").casefold() for kind in expected_kinds if kind}
    candidates = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        row_id = str(row.get("id") or "")
        signature = str(row.get("signature") or "")
        if not row.get("media"):
            continue
        # A stable ID takes precedence. A changed DOM signature must not make
        # an old message look new when MAX updates its time or attachment markup.
        is_new = row_id not in before_ids if row_id else bool(
            signature and signature not in before_signatures
        )
        if not is_new:
            continue
        matching_outgoing_media = bool(
            row.get("outgoing")
            and (not expected_kinds or str(row.get("media_kind") or "").casefold() in expected_kinds)
        )
        if require_outgoing and not matching_outgoing_media:
            continue
        candidates.append(row)
    return candidates


def _max_upload_state_is_ready(state: dict, expected_count: int) -> bool:
    """Accept MAX's rendered filename preview even when its file input is empty."""
    state = state if isinstance(state, dict) else {}
    return bool(
        int(state.get("composerPreview") or 0) > 0
        or int(state.get("nearComposerMedia") or 0) > 0
        or len(state.get("composerUploadNames") or []) >= max(1, int(expected_count or 1))
        or int(state.get("selectedFiles") or 0) >= max(1, int(expected_count or 1))
    )


def send_message_to_max(
    group_url: str,
    text: str,
    chat_id: int,
    session_path: str = None,
    on_before_send=None,
    on_send_confirmed=None,
    media: dict = None,
    source_type_callback=None,
    bold_first_line: bool = True,
    bold_sender_name: str = "",
) -> None:
    """Send one user-approved text or single attachment through the authenticated MAX UI."""
    session_file = session_path or f"{SESSIONS_DIR}/{chat_id}.json"
    if not os.path.exists(session_file):
        raise RuntimeError("NO_SESSION")
    if not str(group_url or "").strip() or (not str(text or "").strip() and not media):
        raise ValueError("MAX_URL_OR_MESSAGE_EMPTY")
    upload_payload = None
    has_photo_upload = False
    normalized_media_hashes = []
    upload_media_kinds = []
    upload_route = ""
    if media:
        media_items = media if isinstance(media, (list, tuple)) else [media]
        upload_payload = []
        for item in media_items:
            item = dict(item)
            raw_data = item.get("bytes")
            if not isinstance(raw_data, (bytes, bytearray)) or not raw_data:
                raise ValueError("MAX_MEDIA_EMPTY")
            if item.get("kind") == "photo":
                item = _normalize_max_photo_upload(item, int(chat_id))
                raw_data = item.get("bytes")
                has_photo_upload = True
                if len(raw_data) > 20 * 1024 * 1024:
                    raise RuntimeError("TELEGRAM_FILE_TOO_LARGE")
            upload_payload.append({
                "name": str(item.get("filename") or "attachment.bin")[:180],
                "mimeType": str(item.get("mime_type") or "application/octet-stream")[:120],
                "buffer": bytes(raw_data),
            })
            upload_media_kinds.append(str(item.get("kind") or "").casefold())
            normalized_media_hashes.append(get_media_hash(data=raw_data))
        if len(upload_payload) == 1:
            upload_payload = upload_payload[0]

    pw = browser = context = page = None
    try:
        pw = sync_playwright().start()
        browser = pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-blink-features=AutomationControlled"],
        )
        context = browser.new_context(
            storage_state=session_file,
            viewport={"width": 1280, "height": 800},
            timezone_id=MAX_TIMEZONE_ID,
        )
        page = context.new_page()
        _goto_max_with_retry(page, "https://web.max.ru", chat_id, "главная страница MAX")
        page.wait_for_timeout(1000)
        logged_in = False
        for auth_check in range(3):
            if _is_logged_in(page):
                logged_in = True
                break
            if auth_check < 2:
                page.wait_for_timeout(800)
        if not logged_in:
            raise RuntimeError("SESSION_EXPIRED")

        _goto_max_with_retry(page, group_url, chat_id, "переход в чат MAX")
        page.wait_for_timeout(1800)
        _accept_max_invite_if_available(page, group_url, chat_id)
        current_url = page.url
        if not _max_chat_route_is_open(group_url, current_url):
            _goto_max_with_retry(
                page, group_url, chat_id, "повторный переход в чат MAX",
                timeout=20000, max_attempts=2,
            )
            page.wait_for_timeout(1200)
            _accept_max_invite_if_available(page, group_url, chat_id)
            current_url = page.url
        if not _max_chat_route_is_open(group_url, current_url):
            if not _is_logged_in(page):
                raise RuntimeError("SESSION_EXPIRED")
            raise RuntimeError("WRONG_MAX_CHAT")
        if len(page.content()) < 1000:
            raise RuntimeError("MAX_CHAT_NOT_LOADED")

        detected_source_type = _detect_max_chat_source_type(page)
        if detected_source_type and source_type_callback:
            source_type_callback(detected_source_type)
        if detected_source_type == "channel":
            raise RuntimeError("MAX_SOURCE_IS_CHANNEL")

        def detect_composer():
            return page.evaluate("""() => {
            const visible = el => {
                const r = el.getBoundingClientRect();
                const s = getComputedStyle(el);
                return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
            };
            const candidates = [...document.querySelectorAll(
                'textarea, [contenteditable="true"], [role="textbox"]'
            )].filter(el => visible(el) && !el.disabled && el.getAttribute('aria-disabled') !== 'true');
            let best = null;
            let bestScore = -1000;
            for (const el of candidates) {
                const label = [el.getAttribute('aria-label'), el.getAttribute('placeholder'),
                    el.getAttribute('data-placeholder'), el.getAttribute('title'),
                    el.innerText].filter(Boolean).join(' ').toLowerCase();
                const rect = el.getBoundingClientRect();
                let score = el.isContentEditable ? 2 : 0;
                if (el.tagName === 'TEXTAREA') score += 3;
                if (rect.top > window.innerHeight * 0.55) score += 5;
                if (/сообщ|message|написать|write|ответить|reply/.test(label)) score += 20;
                if (/поиск|search|найти/.test(label)) score -= 50;
                if (score > bestScore) { best = el; bestScore = score; }
            }
            if (!best || bestScore < 0) return false;
            best.setAttribute('data-max-parser-send-composer', 'true');
            return true;
        }""")
        composer_found = False
        for composer_attempt in range(10):
            composer_found = detect_composer()
            if composer_found:
                break
            if composer_attempt < 9:
                page.wait_for_timeout(400)
        if not composer_found:
            raise RuntimeError("MAX_COMPOSER_NOT_FOUND")

        composer = page.locator('[data-max-parser-send-composer="true"]').first

        def media_upload_error():
            if not upload_payload:
                return False
            try:
                return page.evaluate("""() => {
                    const pattern = /не получилось отправить|не удалось отправить|не удалось загрузить|ошибка загрузки|could not send|failed to upload|upload failed|не получилось загрузить/i;
                    const selectors = '[role="alert"],[aria-live],[class*="toast" i],[class*="notification" i],[class*="error" i]';
                    return [...document.querySelectorAll(selectors)].map(el => {
                        const r = el.getBoundingClientRect(), s = getComputedStyle(el);
                        if (!r.width || !r.height || s.display === 'none' || s.visibility === 'hidden') return '';
                        const text=String(el.innerText || el.textContent || '').trim();
                        return pattern.test(text) ? text.slice(0,240) : '';
                    }).find(Boolean) || '';
                }""")
            except Exception:
                return False

        def chat_tail_snapshot():
            try:
                return tuple(page.evaluate("""() => {
                    let rows=[...document.querySelectorAll('.item')];
                    if (!rows.length) rows=[...document.querySelectorAll('[data-message-id],[data-mid]')];
                    const visibleRows=rows.length>10 ? [...rows.slice(0,5),...rows.slice(-5)] : rows;
                    return visibleRows.map(row=>{
                        const id=row.getAttribute('data-message-id')||row.getAttribute('data-mid')||row.getAttribute('data-id')||row.getAttribute('data-index')||'';
                        const text=String(row.innerText||row.textContent||'').replace(/\\s+/g,' ').trim().slice(0,240);
                        const hasLargeImage=[...row.querySelectorAll('img')].some(img=>{
                            const r=img.getBoundingClientRect();
                            return Math.max(img.naturalWidth||0,r.width)>=80 &&
                                Math.max(img.naturalHeight||0,r.height)>=80;
                        });
                        const hasAttachment=Boolean(row.querySelector(
                            'video,audio,[class*="attachment" i],[class*="file" i],' +
                            '[data-testid*="attachment" i],[data-testid*="media" i]'
                        ));
                        const mediaStructure=[...row.querySelectorAll(
                            'img,video,audio,canvas,source,[class*="attachment" i],' +
                            '[class*="file" i],[data-testid*="media" i]'
                        )].map(el=>{
                            const r=el.getBoundingClientRect();
                            return `${el.tagName}:${String(el.className||'').slice(0,80)}:${Math.round(r.width)}x${Math.round(r.height)}`;
                        }).join(',').slice(0,500);
                        const media=hasLargeImage||hasAttachment?1:0;
                        return `${id}|${text}|${media}|${mediaStructure}`;
                    });
                }"""))
            except Exception:
                return ()

        def chat_tail_source_ids():
            """Return stable MAX message IDs currently present in the chat DOM."""
            try:
                values = page.evaluate("""() => {
                    let rows=[...document.querySelectorAll('.item')];
                    if (!rows.length) rows=[...document.querySelectorAll(
                        '[data-message-id],[data-mid],[data-id]'
                    )];
                    return rows.map(row=>row.getAttribute('data-message-id')||
                        row.getAttribute('data-mid')||row.getAttribute('data-id')||'')
                        .filter(Boolean);
                }""")
                return {str(value) for value in values or []}
            except Exception:
                return set()

        def chat_tail_source_rows():
            """Return stable identity, attachment evidence, and direction for recent MAX rows."""
            try:
                rows = page.evaluate("""() => {
                    let items = Array.from(document.querySelectorAll('.item'));
                    if (!items.length) items = Array.from(document.querySelectorAll('[data-message-id],[data-mid],[data-id]'));
                    const mediaSelector = 'video,audio,canvas,source,a[download],'+
                        '[class*="attachment"],[class*="document"],[class*="file"],'+
                        '[class*="media"],[class*="voice"],[class*="audio"],[class*="video"],'+
                        '[data-testid*="file"],[data-testid*="document"],[data-testid*="audio"],'+
                        '[data-testid*="video"],[data-testid*="media"]';
                    const composer=document.querySelector('[data-max-parser-send-composer="true"]');
                    const composerRect=composer?composer.getBoundingClientRect():null;
                    const paneLeft=composerRect?.left||0;
                    const paneWidth=composerRect?.width||0;
                    return items.map(row => {
                        // data-index is only a position in the rendered list,
                        // not a stable message ID; never use it to confirm sends.
                        const id = row.getAttribute('data-message-id') || row.getAttribute('data-mid') ||
                            row.getAttribute('data-id') || '';
                        const text = String(row.innerText || row.textContent || '').trim();
                        const timeNode = row.querySelector(
                            '.bubbleContent .meta .text,.bubbleContent .meta time,.meta .text,.meta time,time[datetime]'
                        );
                        const time = timeNode ? String(timeNode.textContent || timeNode.getAttribute('datetime') || '').trim() : '';
                        const images = Array.from(row.querySelectorAll('img')).filter(el => {
                            if (el.closest('[class*="avatar"],[class*="profile"],[class*="userpic"]')) return false;
                            const rect = el.getBoundingClientRect();
                            return rect.width >= 80 && rect.height >= 80;
                        });
                        const nodes = Array.from(row.querySelectorAll(mediaSelector)).concat(images);
                        const filename = nodes.map(el => [el.getAttribute('download'), el.getAttribute('title'),
                            el.getAttribute('aria-label'), el.getAttribute('data-filename'), el.getAttribute('href')]
                            .filter(Boolean).join(' ')).join(' ');
                        const marker = [row.className, row.getAttribute('data-direction'), row.getAttribute('data-testid'),
                            ...Array.from(row.querySelectorAll('[class*="outgoing"],[class*="sent"],[class*="own"],[data-direction="out"]'))
                                .map(el => el.className)].filter(Boolean).join(' ');
                        const bubble = row.querySelector('[class*="bubble"],[class*="message-content"],[data-testid*="message"]') || row;
                        const rect = bubble.getBoundingClientRect();
                        const centerInChatPane = paneWidth > 0
                            ? (rect.left + rect.width / 2 - paneLeft) / paneWidth
                            : -1;
                        const leftInChatPane = paneWidth > 0
                            ? (rect.left - paneLeft) / paneWidth
                            : -1;
                        const outgoing = /(outgoing|sent|mine|own|is-out|my-message|message--out)/i.test(marker) ||
                            (rect.width > 0 && paneWidth > 0 && rect.width < paneWidth * 0.9 &&
                                centerInChatPane > 0.56 && leftInChatPane > 0.12);
                        let mediaKind = '';
                        if (nodes.some(el => el.tagName === 'VIDEO' || /video|videonote|круж/i.test(String(el.className || '')))) mediaKind = 'video';
                        else if (nodes.some(el => el.tagName === 'AUDIO' || /voice|audio|голос/i.test(String(el.className || '')))) mediaKind = 'audio';
                        else if (images.length || nodes.some(el => el.tagName === 'CANVAS' || /photo|image|sticker|изображ/i.test(String(el.className || '')))) mediaKind = 'image';
                        else if (nodes.length) mediaKind = 'document';
                        // Do not use the row's array index as identity: a new
                        // message can shift old rows and falsely look like a send.
                        const signature = String(id || '') + '|' + time + '|' + text + '|' + filename + '|' + mediaKind;
                        const stableId = row.getAttribute('data-message-id') || row.getAttribute('data-mid') || '';
                        return {id: String(id), stableId: String(stableId), text, time, filename, media: nodes.length > 0, mediaKind, outgoing, signature};
                    });
                }""")
                payload_items = upload_payload if isinstance(upload_payload, (list, tuple)) else [upload_payload]
                expected_names = [
                    os.path.basename(str(item.get("name") or "")).casefold()
                    for item in payload_items if isinstance(item, dict) and item.get("name")
                ]
                result = []
                for row in rows or []:
                    text = str(row.get("text") or "")
                    filename = str(row.get("filename") or "")
                    has_named_upload = any(
                        name in (text + " " + filename).casefold()
                        for name in expected_names
                    )
                    result.append({
                        "id": str(row.get("id") or ""), "stable_id": str(row.get("stableId") or ""), "text": text,
                        "time": str(row.get("time") or ""),
                        "filename": filename,
                        "media": bool(row.get("media") or has_named_upload),
                        "media_kind": str(row.get("mediaKind") or ""),
                        "outgoing": bool(row.get("outgoing")),
                        "signature": str(row.get("signature") or "")
                    })
                return result
            except Exception:
                return []

        # Let MAX finish rendering its existing history before taking the
        # baseline. Otherwise a delayed old outgoing video can look like the
        # attachment we just selected and trigger a false success.
        def source_row_baseline():
            rows = chat_tail_source_rows()
            ids = tuple(sorted(str(row.get("id") or "") for row in rows if row.get("id")))
            signatures = tuple(sorted(
                str(row.get("signature") or "") for row in rows if row.get("signature")
            ))
            return ids, signatures

        previous_baseline = source_row_baseline()
        stable_samples = 0
        for _ in range(12):
            page.wait_for_timeout(250)
            current_baseline = source_row_baseline()
            if current_baseline == previous_baseline:
                stable_samples += 1
                if stable_samples >= 3:
                    break
            else:
                stable_samples = 0
                previous_baseline = current_baseline

        before_tail = chat_tail_snapshot()
        before_source_ids = chat_tail_source_ids()
        before_row_signatures = {row["signature"] for row in chat_tail_source_rows() if row.get("signature")}

        def new_upload_media_rows(require_outgoing=False):
            rows = chat_tail_source_rows()
            payload_items = upload_payload if isinstance(upload_payload, (list, tuple)) else [upload_payload]
            expected_kinds = set()
            for item_index, item in enumerate(payload_items):
                if not isinstance(item, dict):
                    continue
                mime = str(item.get("mimeType") or "").lower()
                declared_kind = (
                    upload_media_kinds[item_index]
                    if item_index < len(upload_media_kinds)
                    else ""
                )
                kind_aliases = {
                    "photo": "image", "sticker": "image", "sticker_image": "image",
                    "video_note": "video", "voice": "audio",
                    "file": "document",
                }
                if declared_kind:
                    expected_kinds.add(kind_aliases.get(declared_kind, declared_kind))
                else:
                    expected_kinds.add(
                        "image" if mime.startswith("image/") else
                        "video" if mime.startswith("video/") else
                        "audio" if mime.startswith("audio/") else "document"
                    )
            return _new_max_upload_rows(
                rows, before_source_ids, before_row_signatures, expected_kinds,
                require_outgoing=require_outgoing,
            )

        def confirm_stable_outgoing_media_rows(initial_rows):
            def row_key(row):
                row_id = str(row.get("id") or "")
                signature = str(row.get("signature") or "")
                return f"id:{row_id}" if row_id else f"sig:{signature}"

            def semantic_key(row):
                kind = str(row.get("media_kind") or "").casefold()
                filename = os.path.basename(str(row.get("filename") or "")).casefold().strip()
                row_text = re.sub(r"\s+", " ", str(row.get("text") or "")).strip().casefold()
                if filename:
                    return f"{kind}|file:{filename}"
                if row_text:
                    return f"{kind}|text:{row_text}"
                return f"{kind}|time:{str(row.get('time') or '').strip()}"

            initial_keys = {row_key(row) for row in initial_rows if row_key(row) not in {"id:", "sig:"}}
            initial_semantics = {semantic_key(row) for row in initial_rows if semantic_key(row)}
            if not initial_keys and not initial_semantics:
                raise RuntimeError("MAX_SEND_NOT_CONFIRMED: outgoing media has no stable identity")

            previous_keys = None
            previous_semantics = None
            stable_samples = 0
            empty_composer_samples = 0
            stable_rows = []
            for _ in range(16):
                page.wait_for_timeout(250)
                upload_error = media_upload_error()
                if upload_error:
                    raise RuntimeError(
                        "MAX_PHOTO_UPLOAD_FAILED" if has_photo_upload
                        else f"MAX_MEDIA_UPLOAD_FAILED: {upload_error}"
                    )
                candidates = new_upload_media_rows(require_outgoing=True)
                current_rows = [
                    row for row in candidates
                    if row_key(row) in initial_keys or semantic_key(row) in initial_semantics
                ]
                current_keys = tuple(sorted(row_key(row) for row in current_rows))
                current_semantics = tuple(sorted(semantic_key(row) for row in current_rows))
                if current_keys and current_keys == previous_keys:
                    stable_samples += 1
                    if stable_samples >= 7:
                        return current_rows
                elif current_semantics and current_semantics == previous_semantics:
                    stable_samples += 1
                    if stable_samples >= 7:
                        return current_rows
                else:
                    stable_samples = 0
                    stable_rows = current_rows
                previous_keys = current_keys
                previous_semantics = current_semantics

                if not current_rows and initial_rows:
                    state = send_debug_state()
                    no_preview = (
                        int(state.get("selectedFiles") or 0) == 0
                        and int(state.get("composerPreview") or 0) == 0
                        and int(state.get("nearComposerMedia") or 0) == 0
                        and len(state.get("composerUploadNames") or []) == 0
                    )
                    empty_composer_samples = empty_composer_samples + 1 if no_preview else 0
                    if empty_composer_samples >= 7:
                        debug_logger.info(
                            "MAX_OUTGOING_MEDIA_ROW_TRANSIENT_CONFIRMED initial=%s",
                            len(initial_rows),
                        )
                        return initial_rows

            raise RuntimeError(
                "MAX_SEND_NOT_CONFIRMED: outgoing media row did not remain stable "
                f"(initial={len(initial_keys)}, current={len(stable_rows)})"
            )

        def new_outgoing_text_rows(expected_text):
            expected = re.sub(r"\s+", " ", str(expected_text or "")).strip().casefold()
            if not expected:
                return []
            needle = expected[:80]
            result = []
            for row in chat_tail_source_rows():
                row_id = str(row.get("id") or "")
                signature = str(row.get("signature") or "")
                is_new = row_id not in before_source_ids if row_id else bool(
                    signature and signature not in before_row_signatures
                )
                row_text = re.sub(r"\s+", " ", str(row.get("text") or "")).strip().casefold()
                if is_new and row.get("outgoing") and needle in row_text:
                    result.append(row)
            return result

        def chat_tail_source_ids_matching_text(expected_text):
            expected = re.sub(r"\s+", " ", str(expected_text or "")).strip().casefold()
            if len(expected) < 3:
                return set()
            needle = expected[:80]
            try:
                rows = page.evaluate("""() => {
                    let items=[...document.querySelectorAll('.item')];
                    if (!items.length) items=[...document.querySelectorAll(
                        '[data-message-id],[data-mid],[data-id]'
                    )];
                    return items.map(row=>({
                        id:row.getAttribute('data-message-id')||row.getAttribute('data-mid')||
                            row.getAttribute('data-id')||'',
                        text:String(row.innerText||row.textContent||'')
                    })).filter(row=>row.id);
                }""")
            except Exception:
                return set()
            matches = set()
            for row in rows or []:
                row_text = re.sub(r"\s+", " ", str(row.get("text") or "")).strip().casefold()
                if needle in row_text:
                    matches.add(str(row.get("id")))
            return matches

        def send_debug_state():
            try:
                payload_items = upload_payload if isinstance(upload_payload, (list, tuple)) else [upload_payload]
                expected_names = [
                    os.path.basename(str(item.get("name") or "")).strip()
                    for item in payload_items
                    if isinstance(item, dict) and str(item.get("name") or "").strip()
                ]
                return page.evaluate("""({expectedNames}) => {
                    const c=document.querySelector('[data-max-parser-send-composer="true"]');
                    const visible=el=>{
                        const r=el.getBoundingClientRect(),s=getComputedStyle(el);
                        return r.width>0&&r.height>0&&s.display!=='none'&&s.visibility!=='hidden';
                    };
                    const cr=c?c.getBoundingClientRect():null;
                    const shell=c&&(c.closest('form,[class*="composer" i],[class*="message" i]')||c.parentElement);
                    const nearby=c?[...document.querySelectorAll(
                        'button,[role="button"],input[type="submit"],[aria-label],[title],[data-testid]'
                    )]
                        .filter(el=>visible(el)&&!el.closest('[data-testid="popoverPortal"],.popoverPortal,[role="presentation"]'))
                        .map(el=>{
                            const r=el.getBoundingClientRect();
                            return {el,r,dy:Math.abs((r.top+r.height/2)-(cr.top+cr.height/2))};
                        }).filter(x=>x.dy<110&&x.r.top>window.innerHeight*.5)
                        .sort((a,b)=>a.r.left-b.r.left).slice(-4).map(x=>({
                            cls:String(x.el.className||'').slice(0,18),
                            label:String(x.el.getAttribute('aria-label')||x.el.title||x.el.innerText||'').slice(0,18),
                            disabled:Boolean(x.el.disabled)||x.el.getAttribute('aria-disabled')==='true',
                            x:Math.round(x.r.left)
                        })) : [];
                    const inputs=[...document.querySelectorAll('input[type="file"]')].slice(0,3).map(el=>({
                        accept:el.getAttribute('accept')||'',cls:String(el.className||'').slice(0,16),
                        parent:String(el.parentElement?.className||'').slice(0,18),
                        related:Boolean(shell&&shell.contains(el)),
                        files:el.files?.length||0,
                        fileName:el.files?.[0]?.name||'',fileSize:el.files?.[0]?.size||0,
                        fileType:el.files?.[0]?.type||''
                    }));
                    const rows=[...document.querySelectorAll('.item')];
                    const globalPreview=[...document.querySelectorAll(
                        'img,video,audio,canvas,[class*="attachment" i],[class*="preview" i],[data-testid*="media" i],[data-testid*="attachment" i]'
                    )].filter(visible).length;
                    let composerRoot=c.closest('form,[class*="composer" i],[data-testid*="composer" i]')||c;
                    if(composerRoot===c) for(let i=0;i<4&&composerRoot?.parentElement;i++) composerRoot=composerRoot.parentElement;
                    const previewSelector='img,video,audio,canvas,[class*="attachment" i],[class*="preview" i],[data-testid*="media" i],[data-testid*="attachment" i]';
                    const composerPreview=composerRoot?[...composerRoot.querySelectorAll(previewSelector)]
                        .filter(el=>visible(el)&&!el.closest('.item')).filter(el=>{
                            const r=el.getBoundingClientRect();
                            return r.bottom>cr.top-420&&r.top<cr.bottom+20&&
                                r.right>=cr.left-40&&r.left<=cr.right+240;
                        }).length:0;
                    const expected=[...new Set((expectedNames||[]).map(x=>String(x||'').trim()).filter(Boolean))];
                    const composerText=String(composerRoot?.innerText||composerRoot?.textContent||'').toLowerCase();
                    const nearbyFileNodes=[...document.querySelectorAll(
                        '[class*="attach" i],[class*="file" i],[class*="attachment" i],[data-testid*="file" i],[data-testid*="attachment" i]'
                    )].filter(el=>visible(el)&&!el.closest('.item')).filter(el=>{
                        const r=el.getBoundingClientRect();
                        return c&&r.top>cr.top-420&&r.top<window.innerHeight&&
                            r.right>=cr.left-40&&r.left<=cr.right+240;
                    });
                    const composerUploadNames=expected.filter(name=>{
                        const needle=name.toLowerCase();
                        if(composerText.includes(needle))return true;
                        return nearbyFileNodes.some(el=>[
                            el.innerText,el.textContent,el.getAttribute('aria-label'),el.title,
                            el.getAttribute('download'),el.getAttribute('data-filename')
                        ].filter(Boolean).join(' ').toLowerCase().includes(needle));
                    });
                    const nearComposerMedia=c?[...document.querySelectorAll(previewSelector)]
                        .filter(el=>visible(el)&&!el.closest('.item')).filter(el=>{
                            const r=el.getBoundingClientRect();
                            return r.top>cr.top-420&&r.top<window.innerHeight&&
                                r.right>=cr.left-40&&r.left<=cr.right+240;
                        }).length:0;
                    return {
                        composerFound:Boolean(c),composerChars:c?String(c.innerText||c.value||'').length:-1,
                        composerBox:cr?[Math.round(cr.x),Math.round(cr.y),Math.round(cr.width),Math.round(cr.height)]:null,
                        focused:Boolean(c&&c===document.activeElement),
                        globalPreview,composerPreview,nearComposerMedia,
                        composerUploadNames,
                        selectedFiles:inputs.reduce((n,x)=>n+x.files,0),inputs,
                        chatRows:rows.length,lastRowMedia:rows.length?rows[rows.length-1].querySelectorAll('img,video,audio,canvas').length:0,
                        nearby
                    };
                }""", {"expectedNames": expected_names})
            except Exception as error:
                return {"diagnostic_error": type(error).__name__}

        # Prepare the caption before selecting the attachment. Some MAX Web
        # upload routes send files immediately after selection; pre-filling lets
        # MAX include the text in the same message whenever that route supports it.
        def fill_composer_text():
            if not str(text or "").strip():
                return
            composer.fill(str(text), timeout=5000)
            try:
                supports_rich_text = bool(composer.evaluate("el => el.isContentEditable"))
            except Exception:
                supports_rich_text = False
            if supports_rich_text and str(bold_sender_name or "").strip():
                try:
                    selected_name = composer.evaluate("""(el, name) => {
                        const first = document.createTreeWalker(el, NodeFilter.SHOW_TEXT).nextNode();
                        name=String(name||'');
                        if (!first || !name || !first.data.startsWith(name)) return false;
                        const range=document.createRange();
                        range.setStart(first,0);
                        range.setEnd(first,name.length);
                        const selection=window.getSelection();
                        selection.removeAllRanges();
                        selection.addRange(range);
                        return true;
                    }""", str(bold_sender_name), timeout=1000)
                    if selected_name:
                        composer.press("Control+B", timeout=1500)
                        composer.press("Control+End", timeout=1500)
                except Exception:
                    pass
            elif supports_rich_text and bold_first_line:
                try:
                    composer.press("Control+Home", timeout=1500)
                    composer.press("Shift+End", timeout=1500)
                    composer.press("Control+B", timeout=1500)
                    composer.press("Control+End", timeout=1500)
                except Exception:
                    pass

        fill_composer_text()

        upload_auto_sent_rows = []
        outbound_echo_armed = False
        media_auto_sent_confirmed = False
        if upload_payload:
            expected_count = len(upload_payload) if isinstance(upload_payload, list) else 1
            upload_route = _select_max_composer_upload(
                page, upload_payload, expected_count
            )
            page.wait_for_timeout(250)
            upload_ready = False
            upload_state = {}
            for _ in range(60):
                upload_error = media_upload_error()
                if upload_error:
                    raise RuntimeError(
                        "MAX_PHOTO_UPLOAD_FAILED" if has_photo_upload
                        else f"MAX_MEDIA_UPLOAD_FAILED: {upload_error}"
                    )
                upload_auto_sent_rows = new_upload_media_rows(require_outgoing=True)
                if upload_auto_sent_rows:
                    upload_ready = True
                    break
                upload_state = send_debug_state()
                if _max_upload_state_is_ready(upload_state, expected_count):
                    upload_ready = True
                    break
                page.wait_for_timeout(250)
            if not upload_ready:
                diagnostic = {
                    "upload": upload_route[:120],
                    "method": "attachment-preview-not-ready",
                    "state": upload_state,
                    "new_media_rows": len(new_upload_media_rows()),
                    "matching_outgoing_rows": len(new_upload_media_rows(require_outgoing=True)),
                }
                raise RuntimeError(
                    "MAX_UPLOAD_NOT_READY: " +
                    json.dumps(diagnostic, ensure_ascii=False, separators=(",", ":"))[:850]
                )
            upload_error = media_upload_error()
            if upload_error:
                raise RuntimeError(
                    "MAX_PHOTO_UPLOAD_FAILED" if has_photo_upload
                    else f"MAX_MEDIA_UPLOAD_FAILED: {upload_error}"
                )
            if upload_auto_sent_rows:
                if on_before_send and not outbound_echo_armed:
                    try:
                        on_before_send(normalized_media_hashes)
                        outbound_echo_armed = True
                    except Exception as error:
                        outbound_echo_armed = True
                        debug_logger.warning(
                            "MAX_OUTBOUND_ECHO_ARM_FAILED after_auto_upload error_type=%s",
                            type(error).__name__,
                        )
                upload_auto_sent_rows = confirm_stable_outgoing_media_rows(upload_auto_sent_rows)
                media_auto_sent_confirmed = True
                if on_send_confirmed:
                    for row in upload_auto_sent_rows:
                        if row.get("id") or row.get("media"):
                            try:
                                on_send_confirmed(row.get("id"), row)
                            except Exception as error:
                                debug_logger.warning(
                                    "MAX_OUTBOUND_SOURCE_REMEMBER_FAILED after_auto_upload error_type=%s",
                                    type(error).__name__,
                                )
                expected_caption = re.sub(r"\s+", " ", str(text or "")).strip().casefold()
                caption_is_attached = bool(
                    len(expected_caption) >= 3
                    and any(
                        expected_caption[:80] in re.sub(
                            r"\s+", " ", str(row.get("text") or "")
                        ).strip().casefold()
                        for row in upload_auto_sent_rows
                    )
                )
                if caption_is_attached:
                    return
                before_tail = chat_tail_snapshot()
                before_source_ids = chat_tail_source_ids()
                before_row_signatures = {
                    row["signature"] for row in chat_tail_source_rows()
                    if row.get("signature")
                }
                upload_payload = None
                if not str(text or "").strip():
                    return
                fill_composer_text()

        send_button = None
        send_control_info = ""
        attempts = 80 if upload_payload else 1
        if upload_payload:
            try:
                composer.click(timeout=1200)
            except Exception:
                pass
            try:
                backdrops = page.locator(
                    '[data-testid="popoverPortal"] [role="presentation"], '
                    '.popoverPortal [role="presentation"]'
                )
                for _ in range(2):
                    visible_backdrop = any(
                        backdrops.nth(index).is_visible(timeout=120)
                        for index in range(min(backdrops.count(), 4))
                    )
                    if not visible_backdrop:
                        break
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(150)
            except Exception:
                pass

        for _ in range(attempts):
            upload_error = media_upload_error()
            if upload_error:
                raise RuntimeError(
                    "MAX_PHOTO_UPLOAD_FAILED" if has_photo_upload
                    else f"MAX_MEDIA_UPLOAD_FAILED: {upload_error}"
                )
            send_button, send_control_info = _pin_live_max_send_control(
                page, upload_payload=bool(upload_payload)
            )
            if send_button is not None or not upload_payload:
                break
            page.wait_for_timeout(250)

        send_mode = "button" if send_button is not None else "enter"
        if upload_payload and send_button is None:
            diagnostic = {
                "upload": upload_route[:120],
                "method": "no-send-control",
                "state": send_debug_state(),
            }
            raise RuntimeError(
                "MAX_SEND_CONTROL_NOT_FOUND: " +
                json.dumps(diagnostic, ensure_ascii=False, separators=(",", ":"))[:850]
            )
        if on_before_send and not outbound_echo_armed:
            on_before_send(normalized_media_hashes)
            outbound_echo_armed = True
        if send_button is not None:
            try:
                send_control_info = send_button.evaluate("""el => {
                    const r=el.getBoundingClientRect();
                    return [el.tagName,String(el.className||'').slice(0,70),
                        String(el.getAttribute('aria-label')||el.title||'').slice(0,50),
                        Math.round(r.left),Math.round(r.top)].join(':');
                }""", timeout=500)
            except Exception:
                pass
            send_control_info = _click_live_max_send_control(
                page, send_button, upload_payload, before_tail, chat_tail_snapshot
            ) or send_control_info
        else:
            # Enter is only a fallback for text-only messages. Media messages
            # must use an actual send control, or this can insert a newline.
            composer.press("Enter", timeout=2500)

        send_confirmed = False
        send_confirmed_media_rows = []
        for _ in range(48):
            upload_error = media_upload_error()
            if upload_error:
                raise RuntimeError("MAX_PHOTO_UPLOAD_FAILED" if has_photo_upload else f"MAX_MEDIA_UPLOAD_FAILED: {upload_error}")
            try:
                remaining = composer.input_value(timeout=300) if composer.evaluate("el => el.tagName === 'TEXTAREA' || el.tagName === 'INPUT'") else composer.inner_text(timeout=300)
            except Exception:
                remaining = ""
            if not str(remaining or "").strip():
                if not upload_payload:
                    if media_auto_sent_confirmed:
                        if new_outgoing_text_rows(text):
                            send_confirmed = True
                            break
                    elif chat_tail_snapshot() != before_tail:
                        send_confirmed = True
                        break
                if upload_payload:
                    send_confirmed_media_rows = new_upload_media_rows(require_outgoing=True)
                    if send_confirmed_media_rows:
                        send_confirmed = True
                        break
            page.wait_for_timeout(250)
        if not send_confirmed:
            upload_error = media_upload_error()
            if upload_error:
                raise RuntimeError("MAX_PHOTO_UPLOAD_FAILED" if has_photo_upload else f"MAX_MEDIA_UPLOAD_FAILED: {upload_error}")
            try:
                send_state = page.evaluate("""() => {
                    const c=document.querySelector('[data-max-parser-send-composer="true"]');
                    const visible=el=>{
                        const r=el.getBoundingClientRect(),s=getComputedStyle(el);
                        return r.width>0&&r.height>0&&s.display!=='none'&&s.visibility!=='hidden';
                    };
                    const cr=c?c.getBoundingClientRect():null;
                    const nearby=c?[...document.querySelectorAll(
                        'button,[role="button"],input[type="submit"],[aria-label],[title],[data-testid]'
                    )]
                        .filter(el=>visible(el)&&!el.closest('[data-testid="popoverPortal"],.popoverPortal,[role="presentation"]'))
                        .map(el=>{
                            const r=el.getBoundingClientRect();
                            return {el,r,dy:Math.abs((r.top+r.height/2)-(cr.top+cr.height/2))};
                        }).filter(x=>x.dy<110&&x.r.top>window.innerHeight*.5)
                        .sort((a,b)=>a.r.left-b.r.left).slice(-6).map(x=>({
                            tag:x.el.tagName,cls:String(x.el.className||'').slice(0,55),
                            label:String(x.el.getAttribute('aria-label')||x.el.title||'').slice(0,35),
                            disabled:Boolean(x.el.disabled)||x.el.getAttribute('aria-disabled')==='true',
                            x:Math.round(x.r.left),y:Math.round(x.r.top)
                        })):[];
                    let root=c;
                    for(let i=0;i<3&&root?.parentElement;i++) root=root.parentElement;
                    const preview=root?[...root.querySelectorAll(
                        'img,video,audio,canvas,[class*="attachment" i],[class*="preview" i],[data-testid*="media" i]'
                    )].filter(visible).length:0;
                    const rows=[...document.querySelectorAll('.item')];
                    const inputs=[...document.querySelectorAll('input[type="file"]')];
                    return {
                        composerFound:Boolean(c),composerChars:c?String(c.innerText||c.value||'').length:-1,
                        composerFocused:Boolean(c&&c===document.activeElement),previewNodes:preview,
                        selectedFiles:inputs.reduce((n,x)=>n+(x.files?.length||0),0),
                        chatRows:rows.length,lastRowMedia:rows.length?rows[rows.length-1].querySelectorAll('img,video,audio,canvas').length:0,
                        nearby
                    };
                }""")
            except Exception as diagnostic_error:
                send_state = {"diagnostic_error": type(diagnostic_error).__name__}
            diagnostic = {
                "upload": upload_route[:120],
                "method": send_mode,
                "control": send_control_info[:180],
                "composer_empty": not bool(str(remaining or "").strip()),
                "tail_changed": chat_tail_snapshot() != before_tail,
                "state": send_state,
            }
            raise RuntimeError(
                "MAX_SEND_NOT_CONFIRMED: " +
                json.dumps(diagnostic, ensure_ascii=False, separators=(",", ":"))[:850]
            )
        # MAX may clear the composer optimistically before reporting an upload
        # failure. Allow the asynchronous error toast to arrive before success.
        if upload_payload:
            send_confirmed_media_rows = confirm_stable_outgoing_media_rows(send_confirmed_media_rows)
        if on_send_confirmed:
            try:
                new_rows = [
                    row for row in chat_tail_source_rows()
                    if (
                        str(row.get("id") or "") not in before_source_ids
                        if row.get("id")
                        else bool(
                            row.get("signature")
                            and row["signature"] not in before_row_signatures
                        )
                    )
                ]
                expected = re.sub(r"\s+", " ", str(text or "")).strip().casefold()
                matching_rows = [
                    row for row in new_rows
                    if len(expected) >= 3
                    and expected[:80] in re.sub(
                        r"\s+", " ", row["text"]
                    ).strip().casefold()
                ]
                if matching_rows:
                    source_rows_to_remember = matching_rows
                elif upload_payload:
                    media_rows = new_upload_media_rows(require_outgoing=True)
                    source_rows_to_remember = [row for row in media_rows if row.get("id") or row.get("media")]
                elif len(new_rows) == 1:
                    source_rows_to_remember = [new_rows[0]]
                else:
                    source_rows_to_remember = []
                for row in source_rows_to_remember:
                    on_send_confirmed(row.get("id"), row)
            except Exception:
                # Content and media fingerprints remain the fallback if MAX
                # does not expose a stable ID for the newly sent message.
                pass
        return
    except Exception as error:
        if isinstance(error, RuntimeError):
            raise
        raise RuntimeError(f"MAX_SEND_FAILED: {type(error).__name__}: {error}") from error
    finally:
        try:
            if context:
                context.close()
        except Exception:
            pass
        try:
            if browser:
                browser.close()
        except Exception:
            pass
        try:
            if pw:
                pw.stop()
        except Exception:
            pass
