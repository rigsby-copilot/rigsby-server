from rigsby_server.agent import safety
from rigsby_core.models.action import parse_action
from rigsby_core.models.observation import Observation
from tests.fakes import tree


def obs_with(*nodes):
    return Observation(1080, 2400, None, 1080, 2400, tree(*nodes))


def test_commit_buttons_need_confirmation():
    obs = obs_with({"index": 3, "class": "Button", "bounds": [0, 2000, 1080, 2200], "text": "Place Order ₹45"})
    assert safety.confirmation_reason(parse_action({"type": "tap_element", "element": 3}), obs)
    assert safety.confirmation_reason(parse_action({"type": "tap", "x": 500, "y": 2100}), obs)


def test_navigation_does_not_need_confirmation():
    obs = obs_with(
        {"index": 1, "class": "Button", "bounds": [0, 0, 500, 100], "text": "Add to cart"},
        {"index": 2, "class": "Button", "bounds": [0, 200, 500, 300], "text": "Sign in"},
        {"index": 3, "class": "Button", "bounds": [0, 400, 500, 500], "text": "View cart"},
    )
    for index in (1, 2, 3):
        assert safety.confirmation_reason(parse_action({"type": "tap_element", "element": index}), obs) is None


def test_password_fields_are_blocked():
    obs = obs_with({"index": 0, "class": "EditText", "bounds": [0, 0, 500, 100], "editable": True,
                    "focused": True, "password": True})
    assert safety.blocked_reason(parse_action({"type": "type_text", "text": "1234"}), obs)
