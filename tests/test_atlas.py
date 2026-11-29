import json

import httpx
import pytest

from rigsby_server.connectors.atlas import Atlas, AtlasClient, AtlasSetup
from rigsby_server.agent.orchestrator import Orchestrator
from rigsby_server.agent.planner import DECISION_SCHEMA, system_prompt
from rigsby_core.models.action import ActionValidationError, parse_action
from rigsby_core.models.task import TaskStatus
from tests.fakes import AutoUI, FakePhone, ScriptedReasoner
from tests.test_slack import UntouchablePhone


# --- fakes ----------------------------------------------------------------------------------

class FakeCity:
    """A tiny in-memory Atlas serving the endpoints Rigsby reads."""

    def __init__(self, latest: dict | None = None, ride_active: bool = False):
        self.latest = latest
        self.ride_active = ride_active
        self.requests: list[tuple[str, str]] = []
        self.navigation: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer tok"
        path, method = request.url.path, request.method
        self.requests.append((method, path))
        body = json.loads(request.content or b"{}") if method == "POST" else {}
        if path == "/location/latest":
            return httpx.Response(200, json={"fix": self.latest, "ride_active": self.ride_active,
                                             "active_ride_id": "phone-x" if self.ride_active else None})
        if path == "/stats":
            return httpx.Response(200, json={
                "rides": 3, "edge_traversals": 120, "well_known_edges": 4, "routes": 2, "familiar_routes": 1,
                "coverage": {"explored_road_km": 42.5, "total_road_km": 12962.3, "explored_fraction": 0.00328,
                             "by_road_type": {"residential": {"explored_fraction": 0.002}}}})
        if path == "/routes":
            return httpx.Response(200, json={"routes": [{
                "id": "abc123", "name": "Home to office", "length_m": 6020, "traversal_count": 5, "familiar": True,
                "origin": {"lat": 12.9784, "lon": 77.6408}, "destination": {"lat": 12.9352, "lon": 77.6245}}]})
        if path == "/navigation/start":
            self.navigation.append(body)
            return httpx.Response(200, json={"session": {
                "session_id": "s" * 32, "mode": body["mode"], "ride_id": "phone-x", "route_length_m": 6020,
                "route_id": body.get("route_id"), "state": "FOLLOWING_FAMILIAR_ROUTE"}})
        if path == "/routing/compare":
            self.navigation.append({"compare": body})
            return httpx.Response(200, json={m: {"length_m": 6000, "travel_time_s": 840, "unexplored_fraction": 0.1}
                                              for m in ("familiar", "balanced", "exploration", "normal")})
        return httpx.Response(404, json={"detail": f"no route {path}"})


def client_for(fake: FakeCity) -> AtlasClient:
    return AtlasClient(AtlasSetup(url="http://ce", token="tok"), transport=httpx.MockTransport(fake.handler))


# --- actions --------------------------------------------------------------------------------

def decision(action):
    return {"screen_summary": "", "progress": "next", "action": action, "sensitive": False, "see_screen_next": False}


def test_action_validation():
    assert parse_action({"type": "atlas_area", "lat": "12.97", "lon": 77.64}).params == {"lat": 12.97, "lon": 77.64}
    with pytest.raises(ActionValidationError):
        parse_action({"type": "atlas_area", "lat": 120, "lon": 77})
    with pytest.raises(ActionValidationError):
        parse_action({"type": "atlas_navigate", "mode": "teleport", "route_id": "abc"})
    with pytest.raises(ActionValidationError):
        parse_action({"type": "atlas_navigate", "mode": "familiar"})  # needs a route or destination
    with pytest.raises(ActionValidationError):
        parse_action({"type": "atlas_plan", "lat": 12.9, "lon": 77.6, "origin_lat": 12.9})
    with pytest.raises(ActionValidationError):
        parse_action({"type": "atlas_navigate", "mode": "familiar", "route_id": "../../etc"})


def test_schema_and_prompt():
    props = DECISION_SCHEMA["properties"]["action"]["properties"]
    assert "atlas_navigate" in props["type"]["enum"] and props["mode"]["enum"]
    assert "atlas_stats" in system_prompt(atlas=True) and "atlas_stats" not in system_prompt()


def city(fake=None):
    fake = fake or FakeCity()
    return Atlas(AtlasSetup(url="http://ce", token="tok"), client=client_for(fake)), fake


def test_exploration_question_runs_without_the_phone():
    tool, fake = city()
    reasoner = ScriptedReasoner([decision({"type": "atlas_stats"}), decision({"type": "done", "summary": "0.33%"})])
    task = Orchestrator(UntouchablePhone(), reasoner, AutoUI(), atlas=tool).run("how much of the city have I explored?")
    assert task.status == TaskStatus.COMPLETED
    assert "42.5 of 12962.3 km" in task.steps[0].result.message
    assert "atlas_stats" in reasoner.system_prompts[0]


def test_navigate_a_named_route():
    tool, fake = city()
    reasoner = ScriptedReasoner([
        decision({"type": "atlas_routes"}),
        decision({"type": "atlas_navigate", "mode": "familiar", "route_id": "abc123"}),
        decision({"type": "done", "summary": "Navigating home"}),
    ])
    task = Orchestrator(UntouchablePhone(), reasoner, AutoUI(), atlas=tool).run("take me to the office on my usual route")
    assert task.status == TaskStatus.COMPLETED
    assert fake.navigation == [{"mode": "familiar", "route_id": "abc123"}]
    assert "Home to office" in task.steps[0].result.message


def test_plan_uses_atlas_latest_fix_as_origin():
    tool, fake = city(FakeCity(latest={"latitude": 12.97, "longitude": 77.64, "age_s": 30.0}))
    reasoner = ScriptedReasoner([decision({"type": "atlas_plan", "lat": 12.93, "lon": 77.62}),
                                 decision({"type": "done", "summary": "ok"})])
    task = Orchestrator(UntouchablePhone(), reasoner, AutoUI(), atlas=tool).run("compare routes to Koramangala")
    assert task.steps[0].result.ok
    assert fake.navigation[0]["compare"]["origin"] == {"lat": 12.97, "lon": 77.64}


def test_plan_trusts_an_old_fix_only_during_a_ride():
    old = {"latitude": 12.97, "longitude": 77.64, "age_s": 3 * 3600.0}
    tool, fake = city(FakeCity(latest=old))
    reasoner = ScriptedReasoner([decision({"type": "atlas_plan", "lat": 12.93, "lon": 77.62}),
                                 decision({"type": "done", "summary": "x"})])
    task = Orchestrator(UntouchablePhone(), reasoner, AutoUI(), atlas=tool).run("routes to Koramangala")
    assert not task.steps[0].result.ok and "3.0 h old" in task.steps[0].result.message
    assert fake.navigation == []

    tool, fake = city(FakeCity(latest=old, ride_active=True))
    reasoner = ScriptedReasoner([decision({"type": "atlas_plan", "lat": 12.93, "lon": 77.62}),
                                 decision({"type": "done", "summary": "ok"})])
    Orchestrator(UntouchablePhone(), reasoner, AutoUI(), atlas=tool).run("routes to Koramangala")
    assert fake.navigation[0]["compare"]["origin"] == {"lat": 12.97, "lon": 77.64}


def test_plan_without_any_fix_asks_for_an_origin():
    tool, _ = city()
    reasoner = ScriptedReasoner([decision({"type": "atlas_plan", "lat": 12.93, "lon": 77.62}),
                                 decision({"type": "done", "summary": "x"})])
    task = Orchestrator(UntouchablePhone(), reasoner, AutoUI(), atlas=tool).run("routes to Koramangala")
    assert "no GPS fixes yet" in task.steps[0].result.message


def test_explicit_origin_skips_the_position_lookup():
    tool, fake = city()
    reasoner = ScriptedReasoner([
        decision({"type": "atlas_plan", "lat": 12.93, "lon": 77.62, "origin_lat": 12.98, "origin_lon": 77.64}),
        decision({"type": "done", "summary": "ok"})])
    Orchestrator(UntouchablePhone(), reasoner, AutoUI(), atlas=tool).run("routes from Indiranagar to Koramangala")
    assert ("GET", "/location/latest") not in fake.requests


def test_ride_recording_actions_are_gone():
    for gone in ("city_ride_start", "city_ride_stop", "city_sync"):
        with pytest.raises(ActionValidationError):
            parse_action({"type": gone})
    assert "city_ride_start" not in system_prompt(atlas=True)
    assert "Atlas app" in system_prompt(atlas=True)


def test_without_setup_atlas_actions_fail_cleanly():
    reasoner = ScriptedReasoner([decision({"type": "atlas_stats"}), decision({"type": "fail", "summary": "x"})])
    task = Orchestrator(FakePhone(), reasoner, AutoUI()).run("explored roads?")
    assert "not set up" in task.steps[0].result.message


@pytest.mark.parametrize("url", ["http://atlas.example.com", "https://localhost:8000", "https://127.0.0.1",
                                 "https://10.0.0.5:8000", "https://[::1]", "https://atlas.local", "https://intranet",
                                 "https://user:pw@atlas.example.com", "ftp://atlas.example.com", ""])
def test_keys_never_point_the_server_at_its_own_network(url):
    assert Atlas.from_keys({"url": url, "token": "tok"}) is None


def test_keys_with_a_public_https_url_and_a_token_give_atlas():
    atlas = Atlas.from_keys({"url": "https://atlas.example.com/", "token": "tok"})
    assert atlas is not None and atlas.setup.url == "https://atlas.example.com"
    assert Atlas.from_keys({"url": "https://atlas.example.com"}) is None and Atlas.from_keys(None) is None
