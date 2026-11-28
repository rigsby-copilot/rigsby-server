import pytest

from rigsby_server.agent.planner import parse_decision
from rigsby_core.models.action import ActionValidationError, parse_action


def test_valid_tap_element():
    action = parse_action({"type": "tap_element", "element": "12", "text": "ignored"})
    assert action.type == "tap_element"
    assert action.params == {"element": 12}


@pytest.mark.parametrize(
    "raw",
    [
        {"type": "explode"},
        {"type": "tap", "x": 1},
        {"type": "tap", "x": -5, "y": 10},
        {"type": "scroll", "direction": "sideways"},
        {"type": "swipe", "x": 1, "y": 1, "x2": 2, "y2": 2, "duration_ms": 999999},
        {"type": "wait", "seconds": 120},
        {"type": "done", "summary": "   "},
        "tap",
    ],
)
def test_invalid_actions(raw):
    with pytest.raises(ActionValidationError):
        parse_action(raw)


def test_decision_parsing():
    decision = parse_decision(
        {"screen_summary": "Home", "progress": "open app", "action": {"type": "launch_app", "app": "Blinkit"},
         "sensitive": False}
    )
    assert decision.action.params == {"app": "Blinkit"}
    assert decision.sensitive_reason is None


def test_find_app_query_is_optional():
    assert parse_action({"type": "find_app"}).params == {}
    assert parse_action({"type": "find_app", "query": " auth "}).params == {"query": "auth"}


def test_wait_for_user_needs_reason():
    with pytest.raises(ActionValidationError):
        parse_action({"type": "wait_for_user", "reason": " "})
    assert parse_action({"type": "wait_for_user", "reason": "approve"}).params == {"reason": "approve"}
