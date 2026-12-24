"""Unit tests for monitor_news.py.

All external I/O (HTTP, filesystem, Google Translate) is mocked so the
tests run fully offline without real credentials.
"""

import json
from unittest.mock import MagicMock, patch

import pytest
import requests
from deep_translator.exceptions import (
    RequestError,
    TooManyRequests,
    TranslationNotFound,
)

import monitor_news


# ---------------------------------------------------------------------------
# is_new
# ---------------------------------------------------------------------------


def test_is_new_empty_last_seen():
    assert monitor_news.is_new({"title": "News"}, {}) is True


def test_is_new_same_item():
    item = {"title": "News", "snippet": "Hello"}
    assert monitor_news.is_new(item, item.copy()) is False


def test_is_new_changed_title():
    assert (
        monitor_news.is_new(
            {"title": "B", "snippet": "x"}, {"title": "A", "snippet": "x"}
        )
        is True
    )


def test_is_new_changed_snippet():
    assert (
        monitor_news.is_new(
            {"title": "A", "snippet": "new"}, {"title": "A", "snippet": "old"}
        )
        is True
    )


# ---------------------------------------------------------------------------
# load_last_seen / save_last_seen
# ---------------------------------------------------------------------------


def test_load_last_seen_missing_file(tmp_path, monkeypatch):
    monkeypatch.setattr(monitor_news, "LAST_SEEN_FILE", tmp_path / "last_seen.json")
    assert monitor_news.load_last_seen() == {}


def test_load_last_seen_reads_file(tmp_path, monkeypatch):
    f = tmp_path / "last_seen.json"
    f.write_text('{"title": "T", "snippet": "S"}', encoding="utf-8")
    monkeypatch.setattr(monitor_news, "LAST_SEEN_FILE", f)
    assert monitor_news.load_last_seen() == {"title": "T", "snippet": "S"}


def test_load_last_seen_corrupt_file(tmp_path, monkeypatch):
    f = tmp_path / "last_seen.json"
    f.write_text("not json", encoding="utf-8")
    monkeypatch.setattr(monitor_news, "LAST_SEEN_FILE", f)
    assert monitor_news.load_last_seen() == {}


def test_save_and_reload(tmp_path, monkeypatch):
    f = tmp_path / "last_seen.json"
    monkeypatch.setattr(monitor_news, "LAST_SEEN_FILE", f)
    item = {"title": "T", "snippet": "S", "link": "https://example.com"}
    monitor_news.save_last_seen(item)
    assert json.loads(f.read_text(encoding="utf-8")) == item
    assert monitor_news.load_last_seen() == item


# ---------------------------------------------------------------------------
# translate_to_english
# ---------------------------------------------------------------------------


def test_translate_empty_string():
    assert monitor_news.translate_to_english("") == ""


def test_translate_success():
    with patch("monitor_news.GoogleTranslator") as mock_cls:
        mock_cls.return_value.translate.return_value = "Hello"
        result = monitor_news.translate_to_english("Hallo")
    assert result == "Hello"


@pytest.mark.parametrize(
    "error", [TranslationNotFound("x"), RequestError(), TooManyRequests()]
)
def test_translate_uses_alternate_endpoint_on_failure(error):
    response = MagicMock()
    response.json.return_value = [[["Hello ", "Hallo "], ["world", "Welt"]]]
    with (
        patch("monitor_news.GoogleTranslator") as mock_cls,
        patch("monitor_news.requests.get", return_value=response) as mock_get,
    ):
        mock_cls.return_value.translate.side_effect = error
        assert monitor_news.translate_to_english("Hallo Welt") == "Hello world"
    mock_get.assert_called_once_with(
        monitor_news.GOOGLE_TRANSLATE_API_URL,
        params={"client": "gtx", "sl": "de", "tl": "en", "dt": "t", "q": "Hallo Welt"},
        timeout=monitor_news.REQUEST_TIMEOUT,
    )


def test_translate_uses_alternate_endpoint_for_empty_result():
    response = MagicMock()
    response.json.return_value = [[["08.11.2026", "08.11.2026"]]]
    with (
        patch("monitor_news.GoogleTranslator") as mock_cls,
        patch("monitor_news.requests.get", return_value=response),
    ):
        mock_cls.return_value.translate.return_value = None
        assert monitor_news.translate_to_english("08.11.2026") == "08.11.2026"


@pytest.mark.parametrize("data", [[], [None], [[[]]], [[[""]]]])
def test_translate_rejects_invalid_alternate_response(data):
    response = MagicMock()
    response.json.return_value = data
    with (
        patch("monitor_news.GoogleTranslator") as mock_cls,
        patch("monitor_news.requests.get", return_value=response),
    ):
        mock_cls.return_value.translate.side_effect = TooManyRequests()
        with pytest.raises(monitor_news.TranslationError):
            monitor_news.translate_to_english("Hallo")


def test_translate_reports_alternate_request_failure():
    with (
        patch("monitor_news.GoogleTranslator") as mock_cls,
        patch("monitor_news.requests.get", side_effect=requests.Timeout()),
        patch(
            "monitor_news._translate_with_mymemory",
            side_effect=monitor_news.TranslationError("MyMemory failed"),
        ),
    ):
        mock_cls.return_value.translate.side_effect = TooManyRequests()
        with pytest.raises(monitor_news.TranslationError):
            monitor_news.translate_to_english("Hallo")


def test_translate_falls_back_to_mymemory_when_google_is_rate_limited():
    response = MagicMock()
    response.json.return_value = {
        "responseStatus": 200,
        "responseData": {"translatedText": "Hello &amp; welcome"},
    }
    with (
        patch("monitor_news.GoogleTranslator") as mock_cls,
        patch(
            "monitor_news.requests.get",
            side_effect=[_make_http_error(429), response],
        ) as mock_get,
    ):
        mock_cls.return_value.translate.side_effect = TooManyRequests()
        assert monitor_news.translate_to_english("Hallo & willkommen") == (
            "Hello & welcome"
        )
    assert mock_get.call_args_list[1].kwargs["params"] == {
        "q": "Hallo & willkommen",
        "langpair": "de|en",
    }


def test_mymemory_splits_long_multibyte_text_and_preserves_whitespace():
    text = ("  Grüße Welt\n\n" * 100) + ("ä" * 300)
    queries = []

    def get_translation(url, *, params, timeout):
        assert url == monitor_news.MYMEMORY_API_URL
        assert timeout == monitor_news.REQUEST_TIMEOUT
        query = params["q"]
        assert len(query.encode("utf-8")) <= monitor_news.MYMEMORY_MAX_BYTES
        queries.append(query)
        response = MagicMock()
        response.json.return_value = {
            "responseStatus": 200,
            "responseData": {"translatedText": query},
        }
        return response

    with patch("monitor_news.requests.get", side_effect=get_translation):
        assert monitor_news._translate_with_mymemory(text) == text
    assert len(queries) > 1


@pytest.mark.parametrize(
    "data",
    [
        {"responseStatus": 429, "responseData": {"translatedText": "quota exceeded"}},
        {"responseStatus": 200, "responseData": {"translatedText": ""}},
        {"responseStatus": 200},
    ],
)
def test_mymemory_rejects_error_and_invalid_responses(data):
    response = MagicMock()
    response.json.return_value = data
    with patch("monitor_news.requests.get", return_value=response):
        with pytest.raises(monitor_news.TranslationError):
            monitor_news._translate_with_mymemory("Hallo")


# ---------------------------------------------------------------------------
# translate_long_text
# ---------------------------------------------------------------------------


def test_translate_long_text_short_text():
    """Short text should use regular translation without chunking."""
    with patch(
        "monitor_news.translate_to_english", return_value="Hello"
    ) as mock_translate:
        result = monitor_news.translate_long_text("Hallo")
    assert result == "Hello"
    mock_translate.assert_called_once_with("Hallo")


def test_translate_long_text_chunks_long_text():
    """Long text should be chunked and translated separately."""
    # Create text > 4500 chars with multiple paragraphs
    long_text = "\n\n".join(["Para " + str(i) + " " + "x" * 1000 for i in range(6)])

    with patch(
        "monitor_news.translate_to_english", side_effect=lambda t: t.upper()
    ) as mock_translate:
        result = monitor_news.translate_long_text(long_text)

    # Should have called translate multiple times (chunked)
    assert mock_translate.call_count > 1
    # Result should be uppercase (our fake translation)
    assert "PARA" in result


# ---------------------------------------------------------------------------
# _split_message_into_chunks
# ---------------------------------------------------------------------------


def test_split_message_short_message():
    """Short message should not be split."""
    msg = "Short message"
    chunks = monitor_news._split_message_into_chunks(msg, "Title")
    assert len(chunks) == 1
    assert chunks[0] == msg


def test_split_message_long_message():
    """Long message should be split with headers."""
    # Create a message > 4000 chars
    msg = "Line\n" * 500  # 2500 chars
    chunks = monitor_news._split_message_into_chunks(msg, "Test Title", max_length=1000)

    assert len(chunks) > 1
    # First chunk should not have header added
    assert chunks[0].startswith("Line")
    # Subsequent chunks should have headers
    for i in range(1, len(chunks)):
        assert f"Test Title - part {i + 1}" in chunks[i]


# ---------------------------------------------------------------------------
# build_message
# ---------------------------------------------------------------------------


def test_build_message_contains_header():
    with (
        patch("monitor_news.translate_to_english", side_effect=lambda t: t),
        patch("monitor_news.translate_long_text", side_effect=lambda t: t),
    ):
        msg = monitor_news.build_message(
            {"title": "T", "snippet": "S", "link": "https://x.com"}
        )
    assert "Pitztal Ice" in msg
    assert "<b>T</b>" in msg
    assert "S" in msg
    assert '<a href="https://x.com">Read more</a>' in msg


def test_build_message_shows_original_when_translated():
    def fake_translate(text):
        return "English" if text == "Deutsch" else text

    with (
        patch("monitor_news.translate_to_english", side_effect=fake_translate),
        patch("monitor_news.translate_long_text", side_effect=lambda t: t),
    ):
        msg = monitor_news.build_message(
            {"title": "Deutsch", "snippet": "", "link": ""}
        )
    assert "<b>English</b>" in msg
    assert "<i>(Original: Deutsch)</i>" in msg


def test_build_message_no_original_when_same():
    with (
        patch("monitor_news.translate_to_english", side_effect=lambda t: t),
        patch("monitor_news.translate_long_text", side_effect=lambda t: t),
    ):
        msg = monitor_news.build_message({"title": "Same", "snippet": "", "link": ""})
    assert "(Original:" not in msg


def test_build_message_empty_item():
    with (
        patch("monitor_news.translate_to_english", side_effect=lambda t: t),
        patch("monitor_news.translate_long_text", side_effect=lambda t: t),
    ):
        msg = monitor_news.build_message({})
    assert "Pitztal Ice" in msg


# ---------------------------------------------------------------------------
# fetch_news
# ---------------------------------------------------------------------------

_SAMPLE_HTML = """
<html><body>
  <article>
    <h2>Breaking News</h2>
    <p>Something happened.</p>
    <a href="/news/1">Read</a>
  </article>
  <article>
    <h2>Old News</h2>
    <p>Old stuff.</p>
    <a href="https://example.com/2">Link</a>
  </article>
</body></html>
"""

_COLLAPSIBLE_HTML = """
<html><body>
    <h2>Ice News 2025/26</h2>
    <ul class="collapsible">
        <li>
            <div class="collapsible-header"><h3><i class="material-icons left">keyboard_arrow_right</i>Ice News 22.02.2026</h3></div>
            <div class="collapsible-body">
                <p>Hallo Leute,</p>
                <p>Die Strassensperre wird aufgehoben.</p>
            </div>
        </li>
        <li>
            <div class="collapsible-header"><h3>Ice News 01.11.2025</h3></div>
            <div class="collapsible-body"><p>Older update.</p></div>
        </li>
    </ul>
</body></html>
"""


def test_fetch_news_parses_articles():
    mock_resp = MagicMock()
    mock_resp.text = _SAMPLE_HTML
    mock_resp.raise_for_status.return_value = None

    with patch("monitor_news.requests.get", return_value=mock_resp) as mock_get:
        items = monitor_news.fetch_news("https://example.com/news")

    mock_get.assert_called_once_with(
        "https://example.com/news",
        headers=monitor_news.NEWS_REQUEST_HEADERS,
        timeout=monitor_news.REQUEST_TIMEOUT,
    )
    assert len(items) == 2
    assert items[0]["title"] == "Breaking News"
    assert items[0]["snippet"] == "Something happened."
    assert items[0]["link"] == "https://example.com/news/1"
    assert items[1]["link"] == "https://example.com/2"


def test_fetch_news_parses_collapsible_list():
    mock_resp = MagicMock()
    mock_resp.text = _COLLAPSIBLE_HTML
    mock_resp.raise_for_status.return_value = None

    with patch("monitor_news.requests.get", return_value=mock_resp):
        items = monitor_news.fetch_news("https://example.com/news")

    assert len(items) == 2
    assert items[0]["title"] == "Ice News 22.02.2026"
    assert "Hallo Leute" in items[0]["snippet"]
    assert items[1]["title"] == "Ice News 01.11.2025"


def test_fetch_news_preserves_full_title_with_multiple_dates():
    """Test that full accordion header text is preserved, including complex titles."""
    html = """
    <html><body>
      <ul class="collapsible">
        <li>
          <div class="collapsible-header">30.12.2025 Aktualisierung 01.01.2026</div>
          <div class="collapsible-body">
            <p>News content here.</p>
          </div>
        </li>
      </ul>
    </body></html>
    """
    mock_resp = MagicMock()
    mock_resp.text = html
    mock_resp.raise_for_status.return_value = None

    with patch("monitor_news.requests.get", return_value=mock_resp):
        items = monitor_news.fetch_news("https://example.com/news")

    assert len(items) == 1
    # Verify full title is preserved (not just the first date)
    assert items[0]["title"] == "30.12.2025 Aktualisierung 01.01.2026"
    assert items[0]["snippet"] == "News content here."


def test_fetch_news_empty_page():
    mock_resp = MagicMock()
    mock_resp.text = "<html><body></body></html>"
    mock_resp.raise_for_status.return_value = None

    with patch("monitor_news.requests.get", return_value=mock_resp):
        items = monitor_news.fetch_news("https://example.com/news")

    assert items == []


# ---------------------------------------------------------------------------
# fetch_news – retry logic
# ---------------------------------------------------------------------------


def _make_http_error(status_code: int) -> requests.HTTPError:
    """Create a requests.HTTPError with a mock response for the given status code."""
    mock_resp = MagicMock()
    mock_resp.status_code = status_code
    exc = requests.HTTPError(response=mock_resp)
    return exc


def test_fetch_news_retries_on_transient_http_error():
    """Fetch should succeed on the third attempt after two retryable HTTP errors."""
    success_resp = MagicMock()
    success_resp.text = _SAMPLE_HTML
    success_resp.raise_for_status.return_value = None

    side_effects = [
        _make_http_error(406),
        _make_http_error(503),
        success_resp,
    ]

    with (
        patch("monitor_news.requests.get", side_effect=side_effects) as mock_get,
        patch("monitor_news.time.sleep") as mock_sleep,
    ):
        items = monitor_news.fetch_news("https://example.com/news")

    assert mock_get.call_count == 3
    assert mock_sleep.call_count == 2
    mock_sleep.assert_called_with(monitor_news.RETRY_DELAY)
    assert len(items) == 2


def test_fetch_news_does_not_retry_on_404():
    """Fetch should raise immediately on a 404 without retrying."""
    with (
        patch(
            "monitor_news.requests.get",
            side_effect=_make_http_error(404),
        ) as mock_get,
        patch("monitor_news.time.sleep") as mock_sleep,
    ):
        try:
            monitor_news.fetch_news("https://example.com/news")
        except requests.HTTPError:
            pass

    assert mock_get.call_count == 1
    mock_sleep.assert_not_called()


def test_fetch_news_retries_on_network_error():
    """Fetch should retry on connection errors and succeed on the second attempt."""
    success_resp = MagicMock()
    success_resp.text = _SAMPLE_HTML
    success_resp.raise_for_status.return_value = None

    side_effects = [
        requests.ConnectionError("timeout"),
        success_resp,
    ]

    with (
        patch("monitor_news.requests.get", side_effect=side_effects) as mock_get,
        patch("monitor_news.time.sleep") as mock_sleep,
    ):
        items = monitor_news.fetch_news("https://example.com/news")

    assert mock_get.call_count == 2
    assert mock_sleep.call_count == 1
    assert len(items) == 2


def test_fetch_news_raises_after_all_retries_exhausted_http():
    """Fetch should raise after MAX_RETRIES retryable HTTP errors."""
    with (
        patch(
            "monitor_news.requests.get",
            side_effect=_make_http_error(503),
        ) as mock_get,
        patch("monitor_news.time.sleep"),
    ):
        try:
            monitor_news.fetch_news("https://example.com/news")
            assert False, "Expected HTTPError"
        except requests.HTTPError:
            pass

    assert mock_get.call_count == monitor_news.MAX_RETRIES


def test_fetch_news_raises_after_all_retries_exhausted_network():
    """Fetch should raise after MAX_RETRIES network errors."""
    with (
        patch(
            "monitor_news.requests.get",
            side_effect=requests.ConnectionError("down"),
        ) as mock_get,
        patch("monitor_news.time.sleep"),
    ):
        try:
            monitor_news.fetch_news("https://example.com/news")
            assert False, "Expected RequestException"
        except requests.RequestException:
            pass

    assert mock_get.call_count == monitor_news.MAX_RETRIES


# ---------------------------------------------------------------------------
# main (integration-style with all I/O mocked)
# ---------------------------------------------------------------------------


def test_main_prints_preview_for_latest_item(capsys):
    item = {"title": "New", "snippet": "Snip", "link": "https://x.com"}

    with (
        patch("monitor_news.fetch_news", return_value=[item]),
        patch("monitor_news.translate_to_english", side_effect=lambda t: t),
        patch("monitor_news.translate_long_text", side_effect=lambda t: t),
        patch("monitor_news.load_last_seen", return_value={}),
        patch("monitor_news.send_telegram_messages"),
        patch("monitor_news.save_last_seen"),
    ):
        monitor_news.main()

    captured = capsys.readouterr()
    assert "New" in captured.out
    assert "Snip" in captured.out
    assert "<b>" not in captured.out


def test_main_no_items(tmp_path, monkeypatch):
    monkeypatch.setattr(monitor_news, "LAST_SEEN_FILE", tmp_path / "last_seen.json")
    with (
        patch("monitor_news.fetch_news", return_value=[]),
    ):
        monitor_news.main()


def test_main_new_item_sends_and_saves(tmp_path, monkeypatch, capsys):
    """Test that a new item triggers notification and gets saved."""
    monkeypatch.setattr(monitor_news, "LAST_SEEN_FILE", tmp_path / "last_seen.json")
    item = {"title": "New News", "snippet": "Fresh content", "link": "https://x.com"}
    last_seen = {"title": "Old News", "snippet": "Old content", "link": "https://x.com"}

    with (
        patch("monitor_news.fetch_news", return_value=[item]),
        patch("monitor_news.translate_to_english", side_effect=lambda t: t),
        patch("monitor_news.translate_long_text", side_effect=lambda t: t),
        patch("monitor_news.load_last_seen", return_value=last_seen),
        patch("monitor_news.send_telegram_messages") as mock_telegram,
        patch("monitor_news.save_last_seen") as mock_save,
    ):
        monitor_news.main(preview=True, telegram=True)

    # Should send telegram and save
    mock_telegram.assert_called_once()
    mock_save.assert_called_once_with(item)

    # Should show preview
    captured = capsys.readouterr()
    assert "New News" in captured.out


def test_main_already_pulled_skips_notification(tmp_path, monkeypatch, capsys):
    """Test that an already-seen item does not trigger notification."""
    monkeypatch.setattr(monitor_news, "LAST_SEEN_FILE", tmp_path / "last_seen.json")
    item = {"title": "Same News", "snippet": "Same content", "link": "https://x.com"}

    with (
        patch("monitor_news.fetch_news", return_value=[item]),
        patch("monitor_news.load_last_seen", return_value=item),
        patch("monitor_news.send_telegram_messages") as mock_telegram,
        patch("monitor_news.save_last_seen") as mock_save,
    ):
        monitor_news.main(preview=True, telegram=True)

    # Should NOT send telegram or save
    mock_telegram.assert_not_called()
    mock_save.assert_not_called()


def test_main_does_not_send_or_save_when_translation_fails():
    item = {"title": "Nachricht", "snippet": "Hallo", "link": "https://x.com"}
    with (
        patch("monitor_news.fetch_news", return_value=[item]),
        patch("monitor_news.load_last_seen", return_value={}),
        patch("monitor_news.GoogleTranslator") as mock_cls,
        patch("monitor_news.requests.get", side_effect=requests.Timeout()),
        patch("monitor_news.send_telegram_messages") as mock_telegram,
        patch("monitor_news.save_last_seen") as mock_save,
    ):
        mock_cls.return_value.translate.side_effect = ["News", TooManyRequests()]
        with pytest.raises(monitor_news.TranslationError):
            monitor_news.main()
    mock_telegram.assert_not_called()
    mock_save.assert_not_called()


def test_main_sends_and_saves_when_google_is_rate_limited():
    item = {"title": "Nachricht", "snippet": "Hallo", "link": "https://x.com"}
    response = MagicMock()
    response.json.return_value = {
        "responseStatus": 200,
        "responseData": {"translatedText": "English"},
    }

    def get_translation(url, **kwargs):
        if url == monitor_news.GOOGLE_TRANSLATE_API_URL:
            raise _make_http_error(429)
        assert url == monitor_news.MYMEMORY_API_URL
        return response

    with (
        patch("monitor_news.fetch_news", return_value=[item]),
        patch("monitor_news.load_last_seen", return_value={}),
        patch("monitor_news.GoogleTranslator") as mock_cls,
        patch("monitor_news.requests.get", side_effect=get_translation),
        patch("monitor_news.send_telegram_messages") as mock_telegram,
        patch("monitor_news.save_last_seen") as mock_save,
    ):
        mock_cls.return_value.translate.side_effect = TooManyRequests()
        monitor_news.main(preview=False)

    assert "English" in mock_telegram.call_args.args[1]
    mock_save.assert_called_once_with(item)
