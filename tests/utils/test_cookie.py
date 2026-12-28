"""Test that cookie updates do not expose credentials in debug logs."""

import logging
from datetime import UTC

from data.plugins.astrbot_plugin_parser.core.downloaders import YtDlpDownloader
from data.plugins.astrbot_plugin_parser.core.utils.cookie import CookieJar
from data.plugins.astrbot_plugin_parser.core.utils import cookie as cookie_module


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


def test_set_cookie_domain_without_dot_replaces_manual_cookie(make_parser_config):
    config = make_parser_config("qzone", cookies="uin=OLD")
    jar = CookieJar(config, config.parser.qzone, domain="qq.com")

    jar.update_from_response(["uin=NEW; Domain=qq.com; Path=/; Secure"])

    assert jar.get_cookie_header_for_url("https://y.qq.com/") == "uin=NEW"
    cookies = [cookie for cookie in jar.cookies if cookie.name == "uin"]
    assert len(cookies) == 1
    assert cookies[0].domain == ".qq.com"


def test_netscape_host_only_cookie_does_not_match_subdomains(make_parser_config):
    raw = (
        "qq.com\tFALSE\t/\tFALSE\t\thostonly\tYES\n"
        ".qq.com\tTRUE\t/\tFALSE\t\tdomain\tALL"
    )
    config = make_parser_config("qzone", cookies=raw)
    jar = CookieJar(config, config.parser.qzone, domain="qq.com")

    assert jar.get_cookie_header_for_url("https://qq.com/") == "hostonly=YES; domain=ALL"
    assert jar.get_cookie_header_for_url("https://y.qq.com/") == "domain=ALL"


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


def test_set_cookie_max_age_updates_and_deletes_with_utc_expiration(
    make_parser_config, monkeypatch
):
    config = make_parser_config("youtube", cookies="SID=old")
    jar = CookieJar(config, config.parser.youtube, domain="youtube.com")
    monkeypatch.setattr(cookie_module.time, "time", lambda: 1_700_000_000)

    jar.update_from_response(["SID=new; Max-Age=60; Path=/"])
    assert jar.cookies[0].expires == 1_700_000_060
    assert jar.cookies_str == "SID=new"

    jar.update_from_response(["SID=; Max-Age=0; Path=/"])
    assert jar.cookies_str == ""
    assert jar.cookies == []


def test_set_cookie_expires_uses_timezone_aware_gmt(make_parser_config):
    config = make_parser_config("youtube")
    jar = CookieJar(config, config.parser.youtube, domain="youtube.com")

    jar.update_from_response(["SID=value; Expires=Wed, 01 Jan 2030 00:00:00 GMT; Path=/"])

    assert jar.cookies[0].expires == int(
        __import__("datetime").datetime(2030, 1, 1, tzinfo=UTC).timestamp()
    )
