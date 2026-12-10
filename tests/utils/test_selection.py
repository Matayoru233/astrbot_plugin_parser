"""Test isolation between numbered search selections."""

from unittest.mock import Mock

from data.plugins.astrbot_plugin_parser.core.utils.selection import (
    SearchSelectionFilter,
)


def test_search_selection_filter_is_limited_to_requesting_sender():
    selection_filter = SearchSelectionFilter(
        Mock(unified_msg_origin="session", get_sender_id=Mock(return_value="sender")),
        "selection",
    )
    matching_event = Mock(
        unified_msg_origin="session",
        get_sender_id=Mock(return_value="sender"),
    )
    other_sender = Mock(
        unified_msg_origin="session",
        get_sender_id=Mock(return_value="other"),
    )

    assert selection_filter.filter(matching_event) == (
        "parser-search:session:selection"
    )
    assert selection_filter.filter(other_sender) == "parser-search-inactive:selection"

    selection_filter.active = False
    assert selection_filter.filter(matching_event) == "parser-search-inactive:selection"
