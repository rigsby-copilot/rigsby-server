"""Atlas: the user's personal road-familiarity and navigation engine.

Atlas is a separate project and server (FastAPI) that owns everything about location: the
Atlas app on the phone records GPS and pushes it there directly. Rigsby is just another
HTTP client. Its agent actions (`atlas_*`) answer questions such as "how much of Indiranagar have I
explored?" or "take me home on my usual route" by calling Atlas's API with structured
fields; Atlas computes every fact and route, and the model never does. Rigsby works the same
with Atlas unset; the actions are then simply unavailable.

Setup is stored in config_dir()/atlas.json (0600, it holds the API token); a city_explorer.json
from before the rename is moved there.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import httpx

from rigsby_core.config import config_dir
from rigsby_core.models.task import StepResult

TIMEOUT = 30.0
MODES = ("familiar", "balanced", "exploration", "normal")
# A fix older than this is not "where the user is now" unless a ride is recording.
MAX_POSITION_AGE_S = 15 * 60


class AtlasError(Exception):
    pass


@dataclass
class AtlasSetup:
    url: str
    token: str
    enabled: bool = True
    # Atlas's `serve --https` uses a self-signed certificate.
    verify_tls: bool = True


def setup_path() -> Path:
    return config_dir() / "atlas.json"


def load_setup() -> AtlasSetup | None:
    path = setup_path()
    legacy = config_dir() / "city_explorer.json"  # Atlas was called City Explorer
    if not path.exists() and legacy.exists():
        legacy.rename(path)
    if not path.exists():
        return None
    try:
        return AtlasSetup(**json.loads(path.read_text()))
    except (ValueError, TypeError):
        return None


def save_setup(setup: AtlasSetup) -> Path:
    path = setup_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(asdict(setup), f, indent=2)
    os.chmod(path, 0o600)
    return path


class AtlasClient:
    """Thin typed client for the Atlas HTTP API."""

    def __init__(self, setup: AtlasSetup, transport: httpx.BaseTransport | None = None):
        self.setup = setup
        self.http = httpx.Client(
            base_url=setup.url.rstrip("/"), headers={"Authorization": f"Bearer {setup.token}"},
            timeout=TIMEOUT, verify=setup.verify_tls, transport=transport,
        )

    def close(self) -> None:
        self.http.close()

    def _call(self, method: str, path: str, **kwargs) -> Any:
        try:
            res = self.http.request(method, path, **kwargs)
        except httpx.HTTPError as e:
            raise AtlasError(f"Atlas is not reachable at {self.setup.url}: {e}") from e
        if res.status_code == 401:
            raise AtlasError("Atlas rejected the API token (run `rigsby-server atlas setup` again)")
        try:
            data = res.json()
        except ValueError:
            data = {}
        if res.status_code >= 400:
            raise AtlasError(str(data.get("detail") or f"HTTP {res.status_code}"))
        return data

    def get(self, path: str, **params) -> Any:
        return self._call("GET", path, params={k: v for k, v in params.items() if v is not None})

    def post(self, path: str, body: dict | None = None) -> Any:
        return self._call("POST", path, json=body or {})

    def health(self) -> dict:
        return self._call("GET", "/health")


def _km(m: float | None) -> str:
    return f"{(m or 0) / 1000:.1f} km"


def _min(s: float | None) -> str:
    return f"{round((s or 0) / 60)} min"


class Atlas:
    """The agent's Atlas actions. Every method returns a StepResult for the model."""

    def __init__(self, setup: AtlasSetup, client: AtlasClient | None = None):
        self.setup = setup
        self.client = client or AtlasClient(setup)

    @classmethod
    def from_config(cls) -> "Atlas | None":
        setup = load_setup()
        return cls(setup) if setup is not None and setup.enabled else None

    def close(self) -> None:
        self.client.close()

    def _safe(self, what: str, fn) -> StepResult:
        try:
            return fn()
        except AtlasError as e:
            return StepResult(False, f"Atlas: could not {what}: {e}")

    # --- reads -------------------------------------------------------------------------------

    def current_position(self) -> tuple[tuple[float, float] | None, str]:
        """The user's position from Atlas's latest fix, or (None, why not).
        A fix counts while a ride is recording or when it is under MAX_POSITION_AGE_S old."""
        try:
            latest = self.client.get("/location/latest")
        except AtlasError as e:
            return None, f"Atlas: could not read the latest position: {e}"
        fix = latest.get("fix")
        if not fix:
            return None, "Atlas has no GPS fixes yet (record a ride with the Atlas app)."
        if latest.get("ride_active") or (fix.get("age_s") or 0) <= MAX_POSITION_AGE_S:
            return (fix["latitude"], fix["longitude"]), ""
        hours = (fix.get("age_s") or 0) / 3600
        return None, (f"The latest GPS fix is {hours:.1f} h old at ({fix['latitude']:.5f}, {fix['longitude']:.5f}), "
                      "so it may not be where the user is now.")

    def stats(self) -> StepResult:
        def run():
            s = self.client.get("/stats")
            c = s["coverage"]
            types = ", ".join(
                f"{t} {v['explored_fraction'] * 100:.1f}%" for t, v in list(c["by_road_type"].items())[:5])
            return StepResult(True, (
                f"Explored {c['explored_road_km']} of {c['total_road_km']} km of mapped roads "
                f"({c['explored_fraction'] * 100:.2f}%). {s['rides']} rides, {s['edge_traversals']} road passes, "
                f"{s['well_known_edges']} well-known road segments, {s['familiar_routes']} familiar routes of "
                f"{s['routes']} recognised. By road type: {types}."))
        return self._safe("read statistics", run)

    def area(self, lat: float, lon: float, radius_m: float | None) -> StepResult:
        def run():
            a = self.client.get("/exploration/area", lat=lat, lon=lon, radius_m=radius_m or 1500)
            return StepResult(True, (
                f"Within ~{int(a['area']['radius_m'])} m of ({lat:.5f}, {lon:.5f}) (a bounding box): explored "
                f"{a['explored_road_km']} of {a['total_road_km']} km ({a['explored_fraction'] * 100:.1f}%), "
                f"{a['roads_explored']} of {a['roads_total']} roads. Km by familiarity: {a['km_by_familiarity']}."))
        return self._safe("summarise that area", run)

    def roads_near(self, lat: float, lon: float) -> StepResult:
        def run():
            roads = self.client.get("/roads/near", lat=lat, lon=lon, radius_m=80)["roads"]
            if not roads:
                return StepResult(True, f"No mapped road within 80 m of ({lat:.5f}, {lon:.5f}).")
            return StepResult(True, "Roads nearby (one entry per direction): " + "; ".join(
                f"{r['name'] or 'unnamed'} {r['distance_m']:.0f} m away, travelled {r['traversal_count']}x"
                for r in roads[:6]))
        return self._safe("look up nearby roads", run)

    def routes(self) -> StepResult:
        def run():
            routes = self.client.get("/routes")["routes"]
            if not routes:
                return StepResult(True, "No routes recognised yet (a route appears after a journey is repeated).")
            return StepResult(True, "Recognised routes: " + "; ".join(
                f"{r['id']} \"{r['name'] or 'unnamed'}\" {_km(r['length_m'])}, {r['traversal_count']} trips"
                f"{' (familiar)' if r['familiar'] else ''}, from ({r['origin']['lat']:.4f}, {r['origin']['lon']:.4f}) "
                f"to ({r['destination']['lat']:.4f}, {r['destination']['lon']:.4f})"
                for r in routes[:15]))
        return self._safe("list routes", run)

    def plan(self, origin: tuple[float, float], destination: tuple[float, float]) -> StepResult:
        def run():
            body = {"origin": {"lat": origin[0], "lon": origin[1]},
                    "destination": {"lat": destination[0], "lon": destination[1]}}
            res = self.client.post("/routing/compare", body)
            parts = []
            for mode, p in res.items():
                if "error" in p:
                    parts.append(f"{mode}: {p['error']}")
                else:
                    parts.append(f"{mode}: {_km(p['length_m'])}, ~{_min(p['travel_time_s'])}, "
                                 f"{round(p['unexplored_fraction'] * 100)}% roads never travelled")
            return StepResult(True, "Route options: " + "; ".join(parts) + ". Times are estimates from road types.")
        return self._safe("plan routes", run)

    # --- navigation --------------------------------------------------------------------------

    def navigate(self, mode: str, route_id: str | None, destination: tuple[float, float] | None,
                 origin: tuple[float, float] | None) -> StepResult:
        def run():
            body: dict[str, Any] = {"mode": mode}
            if route_id:
                body["route_id"] = route_id
            if destination:
                body["destination"] = {"lat": destination[0], "lon": destination[1]}
            if origin:
                body["origin"] = {"lat": origin[0], "lon": origin[1]}
            s = self.client.post("/navigation/start", body)["session"]
            where = "on the live ride" if s.get("ride_id") else "with no live ride yet (start recording in the Atlas app to get guidance)"
            return StepResult(True, (
                f"Navigation started ({s['mode']}, session {s['session_id'][:8]}) {where}: "
                f"{_km(s['route_length_m'])}" + (f" along stored route {s['route_id']}" if s.get("route_id") else "")
                + f". State: {s['state']}. The map shows guidance and re-entry paths."))
        return self._safe("start navigation", run)

    def stop_navigation(self) -> StepResult:
        def run():
            sessions = self.client.get("/navigation")["sessions"]
            for s in sessions:
                self.client.post("/navigation/stop", {"session_id": s["session_id"]})
            return StepResult(True, f"Stopped {len(sessions)} navigation session(s)." if sessions
                              else "No navigation was active.")
        return self._safe("stop navigation", run)
