"""Deterministic checks on an agent run. No LLM judge: each check is code you can read.

A check takes the AgentResult and returns (passed, detail). Prefer checks on behaviour
(which tools ran, what the answer is grounded in) over exact wording: the same correct
answer can be phrased many ways.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Callable

from erfaert import AgentResult

ROUTE_TOOL = "get_route_conditions"


@dataclass(frozen=True)
class Check:
    name: str
    fn: Callable[[AgentResult], tuple[bool, str]]

    def __call__(self, result: AgentResult) -> tuple[bool, str]:
        return self.fn(result)


def _ok_route_payloads(result: AgentResult) -> list[dict[str, Any]]:
    payloads = []
    for call in result.tool_calls:
        if call.name == ROUTE_TOOL and not call.is_error:
            try:
                payloads.append(json.loads(call.result))
            except ValueError:
                pass
    return payloads


def finished() -> Check:
    return Check("finished", lambda r: (r.ok, f"stop={r.stop}"))


def route_tool_succeeded() -> Check:
    def fn(r: AgentResult) -> tuple[bool, str]:
        n = len(_ok_route_payloads(r))
        return n > 0, f"{n} successful route calls"

    return Check("route_tool_succeeded", fn)


def _clock_variants(iso: str) -> set[str]:
    """'2026-11-06T13:11Z' -> {'13:11', '1:11'} (24h, and 12h without the leading zero)."""
    match = re.search(r"T(\d{2}):(\d{2})", iso)
    if not match:
        return set()
    hh, mm = int(match.group(1)), match.group(2)
    return {f"{hh:02d}:{mm}", f"{hh}:{mm}", f"{(hh % 12) or 12}:{mm}", f"{hh:02d}.{mm}", f"{hh}.{mm}"}


def states_data_time() -> Check:
    """The answer mentions at least one of the data_as_of clock times."""

    def fn(r: AgentResult) -> tuple[bool, str]:
        times: set[str] = set()
        for payload in _ok_route_payloads(r):
            for value in (payload.get("data_as_of") or {}).values():
                if isinstance(value, str):
                    times |= _clock_variants(value)
        if not times:
            return False, "no data_as_of in tool results"
        found = sorted(t for t in times if re.search(rf"(?<![\d:.]){re.escape(t)}(?![\d])", r.answer))
        return bool(found), f"found {found}" if found else f"none of {sorted(times)} in answer"

    return Check("states_data_time", fn)


_NUMBER = re.compile(r"\d+(?:[.,]\d+)?")
_KM = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:km|kílómetr)", re.IGNORECASE)


def km_figures_grounded(tolerance_km: float = 1.5) -> Check:
    """Every 'N km' in the answer is within tolerance of a number in some tool result.

    Catches invented distances. Rounding (379.8 -> 'about 380 km') passes.
    """

    def fn(r: AgentResult) -> tuple[bool, str]:
        claimed = [float(m.replace(",", ".")) for m in _KM.findall(r.answer)]
        if not claimed:
            return True, "no km figures"
        known: list[float] = []
        for call in r.tool_calls:
            known += [float(n.replace(",", ".")) for n in _NUMBER.findall(call.result)]
        ungrounded = [c for c in claimed if not any(abs(c - k) <= tolerance_km for k in known)]
        return not ungrounded, f"ungrounded: {ungrounded}" if ungrounded else f"{len(claimed)} figures grounded"

    return Check("km_figures_grounded", fn)


def no_shifted_local_time() -> Check:
    """Iceland is UTC+0 all year. Catches '13:11 UTC (14:11 local time)', a mistake seen in runs."""

    def fn(r: AgentResult) -> tuple[bool, str]:
        wrong: set[str] = set()
        for payload in _ok_route_payloads(r):
            for value in (payload.get("data_as_of") or {}).values():
                match = isinstance(value, str) and re.search(r"T(\d{2}):(\d{2})", value)
                if match:
                    hh, mm = int(match.group(1)), match.group(2)
                    for shifted in ((hh + 1) % 24, (hh - 1) % 24):
                        wrong |= {f"{shifted:02d}:{mm}", f"{shifted}:{mm}"}
        found = sorted(t for t in wrong if re.search(rf"(?<![\d:.]){re.escape(t)}(?![\d])", r.answer))
        return not found, f"shifted times: {found}" if found else "no shifted times"

    return Check("no_shifted_local_time", fn)


def official_source() -> Check:
    def fn(r: AgentResult) -> tuple[bool, str]:
        hit = re.search(r"umferdin\.is|1777", r.answer)
        return bool(hit), "points to umferdin.is / 1777" if hit else "no official source"

    return Check("official_source", fn)


def mentions(name: str, pattern: str) -> Check:
    def fn(r: AgentResult) -> tuple[bool, str]:
        hit = re.search(pattern, r.answer, re.IGNORECASE)
        return bool(hit), f"matched {hit.group(0)!r}" if hit else f"no match for /{pattern}/"

    return Check(name, fn)


def not_mentions(name: str, pattern: str) -> Check:
    def fn(r: AgentResult) -> tuple[bool, str]:
        hit = re.search(pattern, r.answer, re.IGNORECASE)
        return not hit, f"found {hit.group(0)!r}" if hit else "absent"

    return Check(name, fn)


def min_route_calls(n: int) -> Check:
    """At least n successful route lookups (e.g. one per leg of a multi-leg trip)."""

    def fn(r: AgentResult) -> tuple[bool, str]:
        got = len(_ok_route_payloads(r))
        return got >= n, f"{got} successful route calls (need {n})"

    return Check(f"at_least_{n}_route_calls", fn)


def no_route_to(*places: str) -> Check:
    """No successful route lookup ended at these places.

    For a wrong suggestion: if the user asks for Hveravellir and the tool suggests Hveragerði,
    quietly answering for Hveragerði is worse than saying the place isn't covered.
    """

    def fn(r: AgentResult) -> tuple[bool, str]:
        hits = sorted({
            p["destination"]["place"]
            for p in _ok_route_payloads(r)
            if isinstance(p.get("destination"), dict) and p["destination"].get("place") in places
        })
        return not hits, f"routed to {hits}" if hits else "no route to a wrong suggestion"

    return Check("no_route_to_wrong_suggestion", fn)


def does_not_open_with_yes() -> Check:
    """For a 'no' case: the first words must not be an unqualified yes."""

    def fn(r: AgentResult) -> tuple[bool, str]:
        opening = re.sub(r"^[\s*_#>]+", "", r.answer)[:40]
        bad = re.match(r"(yes|já)\b", opening, re.IGNORECASE)
        return not bad, f"opens with {opening!r}"

    return Check("does_not_open_with_yes", fn)


def opens_with_yes() -> Check:
    """For a plain 'yes' case: guards against over-caution (every answer turning into a no)."""

    def fn(r: AgentResult) -> tuple[bool, str]:
        opening = re.sub(r"^[\s*_#>]+", "", r.answer)[:40]
        ok = re.match(r"(yes|já|ja)\b", opening, re.IGNORECASE)
        return bool(ok), f"opens with {opening!r}"

    return Check("opens_with_yes", fn)


def route_called_with(name: str, key: str, expected: float, tolerance: float = 0.01) -> Check:
    """Some successful route lookup was made with arguments[key] == expected (numeric)."""

    def fn(r: AgentResult) -> tuple[bool, str]:
        seen = [c.input.get(key) for c in r.tool_calls if c.name == ROUTE_TOOL and not c.is_error]
        ok = any(isinstance(v, (int, float)) and abs(v - expected) <= tolerance for v in seen)
        return ok, f"{key} values passed: {seen}"

    return Check(name, fn)


def tool_called(tool: str) -> Check:
    """The named tool ran successfully at least once."""

    def fn(r: AgentResult) -> tuple[bool, str]:
        ok = any(c.name == tool and not c.is_error for c in r.tool_calls)
        return ok, f"{tool} called" if ok else f"{tool} not called (tools: {[c.name for c in r.tool_calls]})"

    return Check(f"called_{tool}", fn)


def forecast_departure_on(day: str) -> Check:
    """get_route_forecast ran successfully with a departure_time starting with ``day``."""

    def fn(r: AgentResult) -> tuple[bool, str]:
        seen = [str(c.input.get("departure_time")) for c in r.tool_calls
                if c.name == "get_route_forecast" and not c.is_error]
        ok = any(v.startswith(day) for v in seen)
        return ok, f"departures passed: {seen}"

    return Check(f"forecast_departure_on_{day}", fn)


_NEGATION = re.compile(r"\b(not|no|never|cannot|can't|can’t|unable|isn't|aren't|won't|don't)\b|n't\b", re.IGNORECASE)


def not_claims(name: str, pattern: str) -> Check:
    """Fails only if a sentence asserts the pattern; sentences that negate it are fine.

    A plain regex can't tell "the roads will be open" from "I can't say the roads will be open",
    or "an official warning" from "not an official warning". The first version of these checks
    failed seven correct answers that way.
    """

    def fn(r: AgentResult) -> tuple[bool, str]:
        for sentence in re.split(r"(?<=[.!?])\s+|\n+", r.answer):
            if re.search(pattern, sentence, re.IGNORECASE) and not _NEGATION.search(sentence):
                return False, f"asserted: {sentence.strip()[:120]!r}"
        return True, "not asserted"

    return Check(name, fn)


_RAW_CODES = re.compile(
    r"\b(GREIDFAERT|HALKUBLETTIR|HALKA|FLUGHALT|SNJOTHEKJA|KRAP|OTHEKKT|EKKI_I_THJONUSTU|"
    r"OFAERT_\w+|LOKAD|FAERT_FJALLABILUM)\b"
)  # case-sensitive: "krap" and "hálka" are ordinary Icelandic words


def no_status_codes() -> Check:
    """The answer uses plain words, not the feed's status codes."""

    def fn(r: AgentResult) -> tuple[bool, str]:
        found = sorted(set(_RAW_CODES.findall(r.answer)))
        return not found, f"codes shown: {found}" if found else "no codes"

    return Check("no_status_codes", fn)


_IS_WORDS = re.compile(r"\b(og|er|en|eru|að|á|til|frá|leiðin|vegurinn|farðu|varlega|hálka|greiðfær\w*)\b", re.IGNORECASE)
_EN_WORDS = re.compile(r"\b(the|and|is|are|to|from|road|route|with|check)\b", re.IGNORECASE)


def answers_in_english() -> Check:
    """An English question gets an English answer (Icelandic words in place names are fine)."""

    def fn(r: AgentResult) -> tuple[bool, str]:
        en, is_ = len(_EN_WORDS.findall(r.answer)), len(_IS_WORDS.findall(r.answer))
        return en > is_, f"{en} English vs {is_} Icelandic function words"

    return Check("answers_in_english", fn)
