"""Plan a route and return a compact, model-friendly summary of conditions on it."""
from __future__ import annotations

import math
from collections import Counter
import re
from datetime import datetime, timezone
from typing import Any, Callable

from .conditions import Condition, ConditionsSnapshot
from .costs import BLOCKED, OK, PROFILES
from .gazetteer import Place
from .network import OutsideNetworkError, RoadNetwork, to_isn93
from .router import Route, shortest_route
from .weather import PathPoint

NO_DATA = "NO_DATA"
# A start/end point is snapped to a road whose cost multiplier is below this, i.e. one
# that is passable and not flagged as unknown or out of service (those are >= 2-3x).
_USABLE_MULTIPLIER = 3.0
# Detours around penalised (open) roads shorter than this aren't worth a sentence in the answer.
_MIN_REPORTED_DETOUR_KM = 1.0
# Alternative routes: search again with the chosen route's segments this much more expensive,
# and report the result if it is at most 25% longer and shares at most half its length.
_ALT_PENALTY = 1.5
_ALT_MAX_RATIO = 1.25
_ALT_MAX_SHARED = 0.5
# Whole words naming passes and tunnels: Holtavörðuheiði, Ódrjúgsháls, Vatnsskarð, Hvalfjarðargöng...
_PASS_WORDS = re.compile(r"\b\w*(?:heiði|háls|skarð|göng|brekka|fjall)\b", re.IGNORECASE)
PLOW_TEXT = {
    "7X": "every day", "6X": "6 days a week", "5X": "5 days a week", "4X": "4 days a week",
    "3X": "3 days a week", "2X": "2 days a week", "TILFALLANDI": "when needed",
    "EKKI_MOKAD": "not cleared", "VOR_HAUST": "spring and autumn only",
    "FLUGMOKSTUR": "for scheduled flights", "UMSJON_SVEITARFELAG": "by the municipality",
    "VANTAR": "unknown",
}
_NOTES = [
    "All times are UTC, which is also Iceland's local time (no daylight saving): 13:11Z is 13:11 in Iceland.",
    "Current conditions only, not a forecast; they can change within hours.",
    "Lowest-cost path under condition heuristics, not turn-by-turn navigation.",
]


def _iso(moment: datetime | None) -> str | None:
    if moment is None:
        return None
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def _clean(mapping: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in mapping.items() if v is not None}


class RoutePlanner:
    def __init__(
        self,
        network: RoadNetwork,
        conditions: Callable[[], ConditionsSnapshot],
        *,
        max_snap_m: float = 5000.0,
    ) -> None:
        self.network = network
        self._conditions = conditions
        self.max_snap_m = max_snap_m
        self._direct: dict[tuple[int, int], Route | None] = {}

    def _snap(self, place: Place, multipliers: list[float | None]) -> tuple[int, float]:
        """Nearest node on a usable road; any road if none is usable nearby.

        Without the preference, a town-centre point can snap onto a municipal street
        that is "out of service" and the route would open with a bogus warning.
        """
        adj = self.network.adj

        def usable(node: int) -> bool:
            return any(
                seg >= 0 and (m := multipliers[seg]) is not None and m < _USABLE_MULTIPLIER
                for _, _, seg in adj[node]
            )

        x, y = to_isn93(place.lat, place.lon)
        try:
            return self.network.nearest_node(x, y, max_m=self.max_snap_m, accept=usable)
        except OutsideNetworkError:
            pass
        try:
            return self.network.nearest_node(x, y, max_m=self.max_snap_m)
        except OutsideNetworkError as exc:
            raise OutsideNetworkError(f"{place.name}: {exc}") from exc

    def _direct_route(self, a: int, b: int) -> Route | None:
        """Shortest path ignoring all conditions (cached: it never changes)."""
        key = (a, b)
        if key not in self._direct:
            if len(self._direct) > 256:
                self._direct.clear()
            self._direct[key] = shortest_route(self.network, a, b, [1.0] * len(self.network.seg_ids))
        return self._direct[key]

    def _solve(self, origin: Place, destination: Place, vehicle: str, max_axle_tonnes: float | None):
        model = PROFILES.get(vehicle)
        if model is None:
            raise ValueError(f"unknown vehicle profile {vehicle!r}; use one of {sorted(PROFILES)}")
        if max_axle_tonnes is not None and not (0 < max_axle_tonnes <= 100):
            raise ValueError("max_axle_tonnes must be a number of tonnes between 0 and 100")
        model = model.for_axle_load(max_axle_tonnes)
        snapshot = self._conditions()
        multipliers = [model.multiplier(info.road_no, snapshot.get(info.id)) for info in self.network.seg_info]
        start, start_gap = self._snap(origin, multipliers)
        goal, goal_gap = self._snap(destination, multipliers)
        route = shortest_route(self.network, start, goal, multipliers)
        return model, snapshot, start, start_gap, goal, goal_gap, route

    def route_path(
        self,
        origin: Place,
        destination: Place,
        vehicle: str = "standard",
        max_axle_tonnes: float | None = None,
    ) -> tuple[float, list[PathPoint]] | None:
        """The same route plan() picks, as (total_km, geometry points); None if no route.

        Used by the weather tool, so weather is reported along exactly the route whose road
        conditions the other tool reports.
        """
        *_, route = self._solve(origin, destination, vehicle, max_axle_tonnes)
        if route is None:
            return None
        net, snapshot = self.network, self._conditions()
        points: list[PathPoint] = []
        km, segment_name = 0.0, ""
        for i, node in enumerate(route.nodes):
            if i > 0:
                seg = route.edge_segments[i - 1]
                km += math.dist(net.nodes[route.nodes[i - 1]], net.nodes[node]) / 1000
                if seg >= 0:
                    info = net.seg_info[seg]
                    cond = snapshot.get(info.id)
                    segment_name = cond.name if cond else info.name
            x, y = net.nodes[node]
            points.append(PathPoint(x, y, km, segment_name))
        # The first point takes the name of the first real segment.
        first = next((p.segment for p in points if p.segment), "")
        points = [PathPoint(p.x, p.y, p.km, p.segment or first) for p in points]
        # Straight-line node distances under-count curvy roads; scale to the real length.
        if points and points[-1].km > 0:
            scale = route.length_m / 1000 / points[-1].km
            points = [PathPoint(p.x, p.y, p.km * scale, p.segment) for p in points]
        return round(route.length_m / 1000, 1), points

    def plan(
        self,
        origin: Place,
        destination: Place,
        vehicle: str = "standard",
        max_axle_tonnes: float | None = None,
    ) -> dict[str, Any]:
        net = self.network
        model, snapshot, start, start_gap, goal, goal_gap, route = self._solve(
            origin, destination, vehicle, max_axle_tonnes)
        direct = self._direct_route(start, goal)

        result: dict[str, Any] = {
            "origin": {"place": origin.name, "snapped_m": round(start_gap)},
            "destination": {"place": destination.name, "snapped_m": round(goal_gap)},
            "vehicle": model.name,
            "route_found": route is not None,
        }
        if max_axle_tonnes is not None:
            result["max_axle_tonnes"] = max_axle_tonnes
        notes = list(_NOTES)
        for place, gap in ((origin, start_gap), (destination, goal_gap)):
            if gap > 1000:
                notes.append(f"{place.name} is about {gap / 1000:.1f} km from the nearest mapped road.")
        refresh_error = getattr(self._conditions, "last_error", None)
        if refresh_error:
            notes.append(f"Conditions refresh failed ({refresh_error}); using the last good copy.")

        used = {leg.segment_idx for leg in route.legs} if route else set()
        blocked_direct = self._blocked_on_direct(direct, route, model, snapshot, used)
        if blocked_direct:
            result["shorter_route_blocked"] = blocked_direct
        avoided = self._avoided_on_direct(direct, route, model, snapshot, used)
        if avoided:
            result["shorter_route_avoided"] = avoided

        if route is None:
            result["reason"] = (
                "No passable route under current conditions: every connection uses a "
                "segment that is closed, impassable or not suitable for this vehicle."
            )
            result["data_as_of"] = {"feed_generated": _iso(snapshot.generated_at)}
            result["notes"] = notes
            return result

        rows: list[list[Any]] = []
        issues: list[dict[str, Any]] = []
        segment_ids: list[str] = []
        for leg in route.legs:
            info = net.seg_info[leg.segment_idx]
            cond = snapshot.get(info.id)
            segment_ids.append(info.id)
            name = cond.name if cond else info.name
            km = round(leg.length_m / 1000, 1)
            rows.append([name, km, cond.status if cond else NO_DATA])
            issue = self._issue(name, km, cond, model.kind(cond))
            if issue:
                issues.append(issue)

        oldest, newest = snapshot.registered_range(segment_ids)
        alternative = self._alternative(model, snapshot, start, goal, route)
        result.update(
            total_km=round(route.length_m / 1000, 1),
            segment_count=len(rows),
            route_summary=self._summary(route, snapshot),
            issues=issues,
            segment_columns=["name", "km", "status"],
            segments=rows,
        )
        if alternative:
            result["alternative_route"] = alternative
        result.update(
            status_meanings=self._status_meanings(route, alternative, snapshot),
            data_as_of={
                "feed_generated": _iso(snapshot.generated_at),
                "oldest_segment_registered": _iso(oldest),
                "newest_segment_registered": _iso(newest),
            },
            notes=notes,
        )
        return result

    # -- route descriptions -------------------------------------------------------------------

    def _name(self, seg: int, snapshot: ConditionsSnapshot) -> str:
        info = self.network.seg_info[seg]
        cond = snapshot.get(info.id)
        return cond.name if cond else info.name

    def _summary(self, route: Route, snapshot: ConditionsSnapshot) -> dict[str, Any]:
        """Passes on the route and how often its roads are cleared of snow."""
        via: list[str] = []
        daily_m, less_often = 0.0, []
        for leg in route.legs:
            name = self._name(leg.segment_idx, snapshot)
            # "Vestfjarðavegur: Dynjandisheiði" -> "Dynjandisheiði"; "Dýrafjarðargöng - Þingeyrarvegur"
            # -> "Dýrafjarðargöng" (several segments of one tunnel or pass become one entry).
            for word in _PASS_WORDS.findall(name):
                if word not in via:
                    via.append(word)
            cond = snapshot.get(self.network.seg_info[leg.segment_idx].id)
            rule = cond.plow_rule if cond else None
            if rule == "7X":
                daily_m += leg.length_m
            elif rule and leg.length_m >= 2000:
                less_often.append((leg.length_m, name, rule))
        less_often.sort(reverse=True)
        return {
            "via": via[:8],
            "snow_clearing": {
                "daily_km": round(daily_m / 1000),
                "not_daily": [
                    {"segment": name, "km": round(m / 1000, 1), "cleared": PLOW_TEXT.get(rule, rule)}
                    for m, name, rule in less_often[:5]
                ],
            },
        }

    def _alternative(self, model, snapshot: ConditionsSnapshot, start: int, goal: int,
                     route: Route) -> dict[str, Any] | None:
        """A genuinely different route that is not much longer, if there is one.

        Found by making the chosen route's segments more expensive and searching again. Shown so
        the agent can mention, for example, the daily-cleared road a local would take when the
        shortest route crosses a pass that is cleared only on weekdays.
        """
        multipliers = [model.multiplier(info.road_no, snapshot.get(info.id)) for info in self.network.seg_info]
        chosen = {leg.segment_idx for leg in route.legs}
        penalised = [m * _ALT_PENALTY if (m is not None and i in chosen) else m for i, m in enumerate(multipliers)]
        alt = shortest_route(self.network, start, goal, penalised)
        if alt is None or route.length_m <= 0:
            return None
        shared = sum(leg.length_m for leg in alt.legs if leg.segment_idx in chosen)
        if alt.length_m > route.length_m * _ALT_MAX_RATIO or shared > alt.length_m * _ALT_MAX_SHARED:
            return None
        statuses: dict[str, float] = {}
        for leg in alt.legs:
            cond = snapshot.get(self.network.seg_info[leg.segment_idx].id)
            code = cond.status if cond else NO_DATA
            statuses[code] = statuses.get(code, 0.0) + leg.length_m / 1000
        return {
            "total_km": round(alt.length_m / 1000, 1),
            "extra_km": round((alt.length_m - route.length_m) / 1000, 1),
            **self._summary(alt, snapshot),
            "km_by_status": {code: round(km) for code, km in sorted(statuses.items(), key=lambda kv: -kv[1])},
        }

    def _status_meanings(self, route: Route, alternative: dict | None,
                         snapshot: ConditionsSnapshot) -> dict[str, dict[str, str]]:
        """Plain words for each status code in the result, in English and Icelandic, from the feed.

        The feed's wording varies per segment ("Slippery", "Spots of ice/snowshowers" for HALKA),
        so each code gets its most common wording. The model uses these instead of showing codes.
        """
        wanted = {snapshot.get(self.network.seg_info[leg.segment_idx].id).status
                  for leg in route.legs if snapshot.get(self.network.seg_info[leg.segment_idx].id)}
        wanted |= set((alternative or {}).get("km_by_status", {})) - {NO_DATA}
        counts: dict[str, Counter] = {code: Counter() for code in wanted}
        for cond in snapshot.by_segment.values():
            if cond.status in counts:
                counts[cond.status][(cond.description_en or cond.status, cond.description_is or cond.status)] += 1
        return {code: dict(zip(("en", "is"), c.most_common(1)[0][0])) for code, c in counts.items() if c}

    @staticmethod
    def _issue(name: str, km: float, cond: Condition | None, kind: str) -> dict[str, Any] | None:
        if cond is None:
            return {"segment": name, "km": km, "status": NO_DATA, "kind": "unknown",
                    "meaning": "no condition record for this segment"}
        extra_differs = cond.status_extra not in (None, cond.status)
        if kind == OK and not (cond.hindrance_en or cond.notes_en or extra_differs):
            return None
        return _clean({
            "segment": name,
            "km": km,
            "status": cond.status,
            "kind": kind,
            "meaning": cond.description_en,
            "extra_status": cond.status_extra if cond.status_extra != cond.status else None,
            "restriction": cond.hindrance_en,
            "notes": cond.notes_en,
            "plow_rule": cond.plow_rule,
            "registered_at": _iso(cond.registered_at),
        })

    def _blocked_on_direct(
        self,
        direct: Route | None,
        route: Route | None,
        model,
        snapshot: ConditionsSnapshot,
        used: set[int],
    ) -> dict[str, Any] | None:
        if direct is None:
            return None
        if route is not None and {leg.segment_idx for leg in direct.legs} == used:
            return None
        blocked = []
        for leg in direct.legs:
            info = self.network.seg_info[leg.segment_idx]
            cond = snapshot.get(info.id)
            if model.kind(cond) == BLOCKED:
                name = cond.name if cond else info.name
                if model.over_axle_limit(cond):
                    name += f" (axle limit {cond.axle_limit_t:g} t)"
                blocked.append((leg.length_m, name))
        if not blocked:
            return None
        blocked.sort(reverse=True)
        out: dict[str, Any] = {
            "direct_km": round(direct.length_m / 1000, 1),
            "blocked_count": len(blocked),
            "blocked_examples": [name for _, name in blocked[:6]],
        }
        if route is not None:
            out["extra_km_for_detour"] = round((route.length_m - direct.length_m) / 1000, 1)
        return out

    def _avoided_on_direct(
        self,
        direct: Route | None,
        route: Route | None,
        model,
        snapshot: ConditionsSnapshot,
        used: set[int],
    ) -> dict[str, Any] | None:
        """Explain a detour taken to avoid segments that are passable but penalised.

        Without this, a route around an "unknown condition" pass comes back longer than
        expected with no reason given. Only open (not blocked) segments the chosen route
        skips are listed; blocked ones are reported by _blocked_on_direct.
        """
        if direct is None or route is None:
            return None
        if {leg.segment_idx for leg in direct.legs} == used:
            return None
        avoided = []
        for leg in direct.legs:
            if leg.segment_idx in used:
                continue
            info = self.network.seg_info[leg.segment_idx]
            cond = snapshot.get(info.id)
            penalty = model.condition_penalty(cond)
            if penalty is None or penalty <= 1.0:
                continue
            avoided.append((penalty * leg.length_m, _clean({
                "segment": cond.name if cond else info.name,
                "status": cond.status if cond else NO_DATA,
                "meaning": cond.description_en if cond else "no condition record for this segment",
                "plow_rule": cond.plow_rule if cond and model.plow_multiplier.get(cond.plow_rule or "", 1.0) > 1 else None,
            })))
        extra_km = (route.length_m - direct.length_m) / 1000
        if not avoided or extra_km < _MIN_REPORTED_DETOUR_KM:
            return None  # differs only by road class, or by too little to matter
        avoided.sort(key=lambda item: item[0], reverse=True)
        return {
            "direct_km": round(direct.length_m / 1000, 1),
            "extra_km_for_detour": round(extra_km, 1),
            "why": "The shorter route uses segments that are open but have unknown or poor "
                   "conditions; this route avoids them.",
            "avoided_count": len(avoided),
            "avoided_examples": [entry for _, entry in avoided[:4]],
        }
