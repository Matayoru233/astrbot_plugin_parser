"""Test that cookie updates do not expose credentials in debug logs."""

import logging

from data.plugins.astrbot_plugin_parser.core.downloaders import YtDlpDownloader
from data.plugins.astrbot_plugin_parser.core.utils.cookie import CookieJar


def test_debug_logs_omit_cookie_values(make_parser_config, caplog):
    config = make_parser_config("douyin")
    jar = CookieJar(config, config.parser.douyin, domain="douyin.com")
    with caplog.at_level(logging.DEBUG, logger="astrbot"):
        jar.update_from_response(["test_cookie=secret-before; Path=/"])
        jar.update_from_response(["test_cookie=secret-after; Path=/"])

    assert jar.cookies_str == "test_cookie=secret-after"
    assert caplog.records
    assert "secret-before" not in caplog.text
    assert "secret-after" not in caplog.text


def test_cookie_file_follows_configuration(make_parser_config):
    raw = ".youtube.com\tTRUE\t/watch\tTRUE\t\tSID\tfirst"
    config = make_parser_config("youtube", cookies=raw)
    jar = CookieJar(config, config.parser.youtube, domain="youtube.com")
    path = jar.cookie_file
    assert path is not None
    assert ".youtube.com\tTRUE\t/watch\tTRUE" in path.read_text(encoding="utf-8")
    assert (
        jar.get_cookie_header_for_url("https://www.youtube.com/watch?v=1")
        == "SID=first"
    )
    assert not jar.get_cookie_header_for_url("https://www.youtube.com/shorts/1")

    config.set_cookies("youtube", path.read_text(encoding="utf-8"))
    assert jar.get_cookie_header_for_url("https://www.youtube.com/watch") == "SID=first"

    config.set_cookies("youtube", "SID=second")
    assert jar.cookie_file == path
    original = path.read_text(encoding="utf-8")
    assert "second" in original and "first" not in original
    with YtDlpDownloader.client({"cookiefile": str(path), "quiet": True}) as client:
        assert (
            client.cookiejar.get_cookie_header("https://www.youtube.com/")
            == "SID=second"
        )
    assert path.read_text(encoding="utf-8") == original

    config.set_cookies("youtube", "")
    assert jar.cookie_file is None
    assert not path.exists()
