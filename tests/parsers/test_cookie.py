"""Test that cookie updates do not expose credentials in debug logs."""

import logging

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
