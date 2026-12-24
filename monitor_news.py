"""
Pitztal Ice News Monitor
Fetches the latest news from the Alpine Adventure website, detects new items,
translates them from German to English, and sends a Telegram notification.
"""

import argparse
import html
import json
import logging
import os
import re
import sys
import time
from datetime import date
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup, Tag
from deep_translator import GoogleTranslator
from deep_translator.exceptions import (
    RequestError,
    TooManyRequests,
    TranslationNotFound,
)

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional dependency for local testing
    load_dotenv = None

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

if load_dotenv:
    load_dotenv()

NEWS_URL = (
    "https://www.alpine-adventure.at/de/alpine-adventure/alpine-adventure/news.html"
)
LAST_SEEN_FILE = Path(__file__).parent / "data" / "last_seen.json"

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

TELEGRAM_API_URL = "https://api.telegram.org/bot{token}/sendMessage"

REQUEST_TIMEOUT = 30  # seconds
MAX_RETRIES = 3  # maximum number of fetch attempts
RETRY_DELAY = 2  # seconds to wait between retries

NEWS_REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7",
}

# HTTP status codes for permanent client errors that should not be retried.
_NO_RETRY_STATUS_CODES = {400, 401, 403, 404, 405, 410}
GOOGLE_TRANSLATE_API_URL = "https://translate.googleapis.com/translate_a/single"
MYMEMORY_API_URL = "https://api.mymemory.translated.net/get"
MYMEMORY_MAX_BYTES = 500

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Scraping
# ---------------------------------------------------------------------------


def _clean_header_text(text: str) -> str:
    """Normalize accordion header text by removing icon labels."""
    if not text:
        return ""
    cleaned = re.sub(r"\b(keyboard_arrow_right|terrain)\b", "", text)
    return re.sub(r"\s+", " ", cleaned).strip()


def _extract_date_from_title(title: str) -> date | None:
    """Parse a date from a header like 'Ice News 22.02.2026'."""
    if not title:
        return None
    match = re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{2,4})", title)
    if not match:
        return None
    day, month, year = (int(part) for part in match.groups())
    if year < 100:
        year += 2000
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _extract_collapsible_items(root: Tag, base_url: str) -> list[dict]:
    """Extract items from the first accordion-style news list."""
    accordion = None
    for heading in root.find_all(["h2", "h3"]):
        heading_text = heading.get_text(" ", strip=True)
        if heading_text.lower().startswith("ice news"):
            accordion = heading.find_next("ul", class_="collapsible")
            if accordion:
                break

    if not accordion:
        accordion = root.find("ul", class_="collapsible")

    if not accordion:
        return []

    items = []
    for entry in accordion.find_all("li", recursive=False):
        header = entry.select_one(".collapsible-header")
        body = entry.select_one(".collapsible-body")

        title = _clean_header_text(header.get_text(" ", strip=True)) if header else ""
        paragraphs = []
        if body:
            for para in body.find_all("p"):
                text = para.get_text(" ", strip=True)
                if text:
                    paragraphs.append(text)
        snippet = "\n\n".join(paragraphs).strip()

        item_date = _extract_date_from_title(title)
        item = {"title": title, "snippet": snippet, "link": base_url, "date": item_date}
        if item["title"] or item["snippet"]:
            items.append(item)

    items.sort(key=lambda item: item.get("date") or date.min, reverse=True)
    for item in items:
        item.pop("date", None)
    return items


def fetch_news(url: str = NEWS_URL) -> list[dict]:
    """Fetch and parse news items from the Alpine Adventure news page.

    Retries up to MAX_RETRIES times on transient network or HTTP errors.
    Permanent client errors (e.g. 404 Not Found) are not retried.

    Returns a list of dicts with keys: title, snippet, link.
    The list is ordered newest-first as they appear on the page.
    """
    logger.info("Fetching news from %s", url)
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = requests.get(
                url,
                headers=NEWS_REQUEST_HEADERS,
                timeout=REQUEST_TIMEOUT,
            )
            response.raise_for_status()
            break
        except requests.HTTPError as exc:
            status_code = exc.response.status_code if exc.response is not None else None
            if status_code in _NO_RETRY_STATUS_CODES:
                logger.error("HTTP %s error (not retrying): %s", status_code, exc)
                raise
            if attempt < MAX_RETRIES:
                logger.warning(
                    "HTTP error on attempt %d/%d: %s – retrying in %d s…",
                    attempt,
                    MAX_RETRIES,
                    exc,
                    RETRY_DELAY,
                )
                time.sleep(RETRY_DELAY)
            else:
                logger.error("HTTP error after %d attempts: %s", MAX_RETRIES, exc)
                raise
        except requests.RequestException as exc:
            if attempt < MAX_RETRIES:
                logger.warning(
                    "Network error on attempt %d/%d: %s – retrying in %d s…",
                    attempt,
                    MAX_RETRIES,
                    exc,
                    RETRY_DELAY,
                )
                time.sleep(RETRY_DELAY)
            else:
                logger.error("Network error after %d attempts: %s", MAX_RETRIES, exc)
                raise

    soup = BeautifulSoup(response.text, "html.parser")

    root: Tag = soup
    collapsible_items = _extract_collapsible_items(root, url)
    if collapsible_items:
        return collapsible_items

    items = []

    # The page uses <article> elements or generic news-list containers.
    # We try several common selectors in order of preference.
    candidates = (
        soup.select("article.news-item")
        or soup.select("article")
        or soup.select(".news-list-item")
        or soup.select(".news-item")
        or soup.select(".teaser")
    )

    for article in candidates:
        title_tag = article.find(["h1", "h2", "h3", "h4"]) or article.find(
            class_=lambda c: c and "title" in c.lower()
        )
        title = title_tag.get_text(strip=True) if title_tag else ""

        snippet_tag = article.find("p") or article.find(
            class_=lambda c: c and ("teaser" in c.lower() or "summary" in c.lower())
        )
        snippet = snippet_tag.get_text(strip=True) if snippet_tag else ""

        link_tag = article.find("a", href=True)
        href = link_tag["href"] if link_tag else ""
        if href and not href.startswith("http"):
            href = urljoin(url, href)

        if title or snippet:
            items.append({"title": title, "snippet": snippet, "link": href})

    if not items:
        logger.warning("No news items found – the page structure may have changed.")

    return items


# ---------------------------------------------------------------------------
# Change detection
# ---------------------------------------------------------------------------


def load_last_seen() -> dict:
    """Load the last-seen news item from disk."""
    if LAST_SEEN_FILE.exists():
        try:
            with LAST_SEEN_FILE.open("r", encoding="utf-8") as fh:
                return json.load(fh)
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning("Could not read %s: %s", LAST_SEEN_FILE, exc)
    return {}


def save_last_seen(item: dict) -> None:
    """Persist the most-recently-seen news item to disk."""
    LAST_SEEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LAST_SEEN_FILE.open("w", encoding="utf-8") as fh:
        json.dump(item, fh, ensure_ascii=False, indent=2)
    logger.info("Saved last-seen item to %s", LAST_SEEN_FILE)


def is_new(item: dict, last_seen: dict) -> bool:
    """Return True when *item* differs from the stored *last_seen* entry."""
    return (item.get("title") != last_seen.get("title")) or (
        item.get("snippet") != last_seen.get("snippet")
    )


# ---------------------------------------------------------------------------
# Translation
# ---------------------------------------------------------------------------


class TranslationError(Exception):
    """Raised when a translation cannot be obtained."""


def _translate_with_mymemory(text: str) -> str:
    """Translate using MyMemory, respecting its 500-byte query limit."""
    parts = []
    while text:
        chunk = text.encode("utf-8")[:MYMEMORY_MAX_BYTES].decode(
            "utf-8", errors="ignore"
        )
        if len(chunk) < len(text):
            spaces = list(re.finditer(r"\s+", chunk))
            if spaces and spaces[-1].start() > 0:
                chunk = chunk[: spaces[-1].start()]
        text = text[len(chunk) :]
        match = re.fullmatch(r"(\s*)(.*?)(\s*)", chunk, re.DOTALL)
        assert match is not None
        leading, content, trailing = match.groups()
        if not content:
            parts.append(chunk)
            continue

        try:
            response = requests.get(
                MYMEMORY_API_URL,
                params={"q": content, "langpair": "de|en"},
                timeout=REQUEST_TIMEOUT,
            )
            response.raise_for_status()
            data = response.json()
            if data["responseStatus"] != 200:
                raise ValueError(f"MyMemory response status: {data['responseStatus']}")
            translation = data["responseData"]["translatedText"]
            if not isinstance(translation, str) or not translation.strip():
                raise ValueError("Empty or invalid translation")
        except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
            raise TranslationError("MyMemory translation failed") from exc
        parts.append(leading + html.unescape(translation) + trailing)
    return "".join(parts)


def translate_to_english(text: str) -> str:
    """Translate *text* from German to English, falling back to MyMemory."""
    if not text:
        return text
    try:
        translated = GoogleTranslator(source="de", target="en").translate(text)
        if translated:
            return translated
        logger.warning(
            "Google Translate returned an empty result; trying alternate endpoint."
        )
    except (
        TranslationNotFound,
        TooManyRequests,
        RequestError,
        requests.RequestException,
    ) as exc:
        logger.warning("Google Translate failed: %s; trying alternate endpoint.", exc)

    try:
        response = requests.get(
            GOOGLE_TRANSLATE_API_URL,
            params={"client": "gtx", "sl": "de", "tl": "en", "dt": "t", "q": text},
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()
        segments = data[0]
        if not isinstance(segments, list) or not segments:
            raise ValueError("Missing translation segments")
        if not all(
            isinstance(segment, list) and segment and isinstance(segment[0], str)
            for segment in segments
        ):
            raise ValueError("Invalid translation segments")
        translated = "".join(segment[0] for segment in segments)
        if not translated.strip():
            raise ValueError("Empty translation")
        return translated
    except (
        requests.RequestException,
        ValueError,
        TypeError,
        IndexError,
        KeyError,
    ) as exc:
        logger.warning(
            "Google Translate alternate endpoint failed: %s; trying MyMemory.", exc
        )
        return _translate_with_mymemory(text)


def translate_long_text(text: str, max_chunk_size: int = 4500) -> str:
    """Translate long text by splitting into chunks to avoid length limits.

    Splits text by paragraphs and translates each chunk separately.
    """
    if not text:
        return text

    if len(text) <= max_chunk_size:
        return translate_to_english(text)

    paragraphs = text.split("\n\n")
    translated: list[str] = []
    current_chunk: list[str] = []
    current_size = 0

    for para in paragraphs:
        para_size = len(para)
        if current_size + para_size > max_chunk_size and current_chunk:
            chunk_text = "\n\n".join(current_chunk)
            translated.append(translate_to_english(chunk_text))
            current_chunk = [para]
            current_size = para_size
        else:
            current_chunk.append(para)
            current_size += para_size + 2

    if current_chunk:
        chunk_text = "\n\n".join(current_chunk)
        translated.append(translate_to_english(chunk_text))

    return "\n\n".join(translated)


# ---------------------------------------------------------------------------
# Telegram notification
# ---------------------------------------------------------------------------


def send_telegram_message(message: str) -> None:
    """Send a message to the configured Telegram chat.

    Args:
        message: HTML-formatted text to send.

    Raises:
        requests.HTTPError: If the Telegram API returns an error.
    """
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        logger.error(
            "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not set. "
            "Skipping Telegram notification."
        )
        return

    url = TELEGRAM_API_URL.format(token=TELEGRAM_BOT_TOKEN)
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    response = requests.post(url, json=payload, timeout=REQUEST_TIMEOUT)
    try:
        response.raise_for_status()
    except requests.HTTPError:
        logger.error("Telegram API error response: %s", response.text)
        raise


def _split_message_into_chunks(
    message: str, title: str, max_length: int = 4000
) -> list[str]:
    """Split a message into Telegram-sized chunks with headers.

    Each chunk after the first will be prefixed with "TITLE - part N".
    """
    if len(message) <= max_length:
        return [message]

    chunks: list[str] = []
    lines = message.split("\n")
    current_chunk: list[str] = []
    current_length = 0

    for line in lines:
        line_length = len(line) + 1
        if current_length + line_length > max_length and current_chunk:
            chunks.append("\n".join(current_chunk))
            current_chunk = [line]
            current_length = line_length
        else:
            current_chunk.append(line)
            current_length += line_length

    if current_chunk:
        chunks.append("\n".join(current_chunk))

    for i in range(1, len(chunks)):
        header = f"<b>{html.escape(title)} - part {i + 1}</b>\n\n"
        chunks[i] = header + chunks[i]

    return chunks


def send_telegram_messages(item: dict, message: str) -> None:
    """Send message to Telegram, splitting into multiple messages if needed."""
    title = item.get("title", "News Update")
    chunks = _split_message_into_chunks(message, title)

    for i, chunk in enumerate(chunks):
        send_telegram_message(chunk)
        if i < len(chunks) - 1:
            # Small delay between messages to maintain order
            time.sleep(0.5)

    if len(chunks) > 1:
        logger.info("Telegram notification sent successfully (%d parts).", len(chunks))
    else:
        logger.info("Telegram notification sent successfully.")


def build_message(item: dict) -> str:
    """Format a Telegram notification message for a news item.

    Translates the title and snippet, applies HTML escaping, and formats
    the message with icons, bold text, and a link.

    Args:
        item: Dictionary with keys 'title', 'snippet', and 'link'.

    Returns:
        HTML-formatted notification message string.
    """
    title_de = item.get("title", "")
    snippet_de = item.get("snippet", "")
    link = item.get("link", "")

    title_en = translate_to_english(title_de)
    snippet_en = translate_long_text(snippet_de)

    title_de_safe = html.escape(title_de)
    title_en_safe = html.escape(title_en)
    snippet_en_safe = html.escape(snippet_en)

    lines = ["🏔 <b>Pitztal Ice – New Update!</b>", ""]
    if title_en_safe:
        lines.append(f"<b>{title_en_safe}</b>")
        if title_de_safe and title_de_safe != title_en_safe:
            lines.append(f"<i>(Original: {title_de_safe})</i>")
        lines.append("")
    if snippet_en_safe:
        lines.append(snippet_en_safe)
        lines.append("")
    if link:
        lines.append(f'<a href="{link}">Read more</a>')

    return "\n".join(lines).strip()


def _strip_html(text: str) -> str:
    """Remove HTML tags for plain-text terminal output."""
    return re.sub(r"<[^>]+>", "", text)


def print_preview(message: str) -> None:
    """Print a plain-text preview of *message* to the terminal."""
    separator = "-" * 60
    print(separator)
    print(_strip_html(message))
    print(separator)


# ---------------------------------------------------------------------------
# Main entry-point
# ---------------------------------------------------------------------------


def main(preview: bool = True, telegram: bool = True) -> None:
    """Fetch news, detect changes, and send notifications.

    Args:
        preview: If True, print translated preview to terminal.
        telegram: If True, send notification via Telegram.
    """
    items = fetch_news()
    if not items:
        logger.info("No news items retrieved. Nothing to do.")
        return

    latest = items[0]
    last_seen = load_last_seen()

    if not is_new(latest, last_seen):
        logger.info("Latest news already pulled. No new updates available.")
        return

    logger.info("New update detected!")
    message = build_message(latest)
    if preview:
        print_preview(message)
    if telegram:
        send_telegram_messages(latest, message)

    save_last_seen(latest)


def _parse_args() -> argparse.Namespace:
    """Parse command-line arguments.

    Returns:
        Namespace with 'preview' and 'telegram' boolean flags.
    """
    parser = argparse.ArgumentParser(description="Pitztal Ice News Monitor")
    parser.add_argument(
        "--preview",
        dest="preview",
        action="store_true",
        default=True,
        help="Print translated preview to the terminal (default).",
    )
    parser.add_argument(
        "--no-preview",
        dest="preview",
        action="store_false",
        help="Disable terminal preview output.",
    )
    parser.add_argument(
        "--telegram",
        dest="telegram",
        action="store_true",
        default=True,
        help="Send Telegram notification when configured (default).",
    )
    parser.add_argument(
        "--no-telegram",
        dest="telegram",
        action="store_false",
        help="Disable Telegram notification sending.",
    )
    return parser.parse_args()


if __name__ == "__main__":
    try:
        args = _parse_args()
        main(preview=args.preview, telegram=args.telegram)
    except requests.HTTPError as exc:
        logger.error("HTTP error: %s", exc)
        sys.exit(1)
    except requests.RequestException as exc:
        logger.error("Network error: %s", exc)
        sys.exit(1)
    except TranslationError as exc:
        logger.error("Translation error: %s: %s", exc, exc.__cause__)
        sys.exit(1)
