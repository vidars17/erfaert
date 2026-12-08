"""Web API for the agent.

    erfaert-web                     # http://127.0.0.1:8000
    erfaert-web --host 0.0.0.0 --port 8080

Endpoints:
- ``GET /``            the page (static HTML/JS/CSS, no build step)
- ``POST /api/ask``    ``{"question": "..."}`` -> a server-sent event stream: progress events
                       while the agent works, then one ``answer`` event (or an ``error`` event)
- ``GET /api/info``    example questions, limits and data attribution for the page
- ``GET /api/health``  liveness check

Every question costs money on the owner's API key, so the API guards it:
- questions are limited in length;
- each client IP gets a limited number of questions per hour;
- a daily budget in dollars stops the service for the rest of the day (UTC) once spent.
All three are set with environment variables (see ``Settings``). The counters live in memory, so
they reset on restart and are per process: fine for one small server, not for a fleet.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import re
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ..loop import Agent

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"

LANGUAGES = ("en", "is")
EXAMPLES = {
    "en": [
        "Can I drive from Reykjavík to Akureyri right now?",
        "I'm driving a camper van from Reykjavík to Vík this afternoon. Anything I should know?",
        "Is it slippery between Reykjavík and Egilsstaðir?",
        "I'm planning to drive from Reykjavík to Ísafjörður on Saturday. How does it look?",
    ],
    "is": [
        "Er fært frá Reykjavík til Akureyrar núna?",
        "Ég er á húsbíl frá Reykjavík til Víkur seinnipartinn. Er eitthvað sem ég ætti að vita?",
        "Er hált á milli Reykjavíkur og Egilsstaða?",
        "Hvernig lítur út með akstur frá Reykjavík til Ísafjarðar á laugardaginn?",
    ],
}
# Messages the server writes itself (the model writes answers in the question's language).
MESSAGES = {
    "en": {
        "empty": "Ask a question.",
        "too_long": "Keep the question under {n} characters.",
        "rate_limited": "That's a lot of questions. Try again in a little while.",
        "budget": "The service has used today's budget. Try again tomorrow.",
        "no_answer": "Sorry, I couldn't put an answer together. Check umferdin.is or call 1777.",
        "error": "Something went wrong on our side. Please try again.",
    },
    "is": {
        "empty": "Skrifaðu spurningu.",
        "too_long": "Hafðu spurninguna styttri en {n} stafi.",
        "rate_limited": "Þetta eru margar spurningar. Reyndu aftur eftir smástund.",
        "budget": "Kostnaðarhámark dagsins er búið. Reyndu aftur á morgun.",
        "no_answer": "Því miður náði ég ekki að setja saman svar. Skoðaðu umferdin.is eða hringdu í 1777.",
        "error": "Eitthvað fór úrskeiðis hjá okkur. Reyndu aftur.",
    },
}


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


@dataclass
class Settings:
    max_question_chars: int = int(_env_float("ERFAERT_MAX_QUESTION_CHARS", 300))
    questions_per_ip_per_hour: int = int(_env_float("ERFAERT_QUESTIONS_PER_HOUR", 20))
    daily_budget_usd: float = _env_float("ERFAERT_DAILY_BUDGET_USD", 1.00)
    # Reserved before each run and settled with the real cost afterwards, so parallel requests
    # can't overshoot the budget. A Haiku run costs about $0.001; this leaves a wide margin.
    reserve_per_question_usd: float = _env_float("ERFAERT_RESERVE_PER_QUESTION_USD", 0.02)
    # Behind a reverse proxy the client address is the proxy's; set this to trust X-Forwarded-For.
    trust_forwarded_for: bool = os.environ.get("ERFAERT_TRUST_FORWARDED_FOR", "") == "1"
    # Some hosts put the real client address in a header of their own (Fly.io: Fly-Client-IP).
    # When set, that header wins. Only set it if the host's proxy overwrites the header.
    client_ip_header: str = os.environ.get("ERFAERT_CLIENT_IP_HEADER", "")
    attribution: list[str] = field(default_factory=list)
    # Optional: a different model for questions in Icelandic (e.g. claude-sonnet-5-5, which
    # writes more natural Icelandic at roughly 20x the cost of Haiku). Off by default.
    model_icelandic: str = os.environ.get("ERFAERT_MODEL_IS", "")
    reserve_icelandic_usd: float = _env_float("ERFAERT_RESERVE_IS_USD", 0.10)


# Common Icelandic words, not letters: English questions are full of Icelandic place names
# ("Is the road to Ísafjörður open?"), and those shouldn't go to the pricier model.
_ICELANDIC_WORDS = re.compile(
    r"\b(er|hvernig|hvort|fært|færð|færðin|frá|til|á|um|ég|mig|kemst|keyra|aka|núna|morgun|"
    r"vegurinn|leiðin|hálka|ófært)\b", re.IGNORECASE)


def is_icelandic(text: str) -> bool:
    """Good enough to route a question: at least two common Icelandic words."""
    return len(_ICELANDIC_WORDS.findall(text)) >= 2


class RateLimiter:
    """At most ``limit`` events per key in any rolling hour."""

    def __init__(self, limit: int, window_s: float = 3600.0, clock: Callable[[], float] = time.monotonic):
        self.limit, self.window_s, self.clock = limit, window_s, clock
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = self.clock()
        with self._lock:
            hits = self._hits[key]
            while hits and now - hits[0] >= self.window_s:
                hits.popleft()
            if len(hits) >= self.limit:
                return False
            hits.append(now)
            return True


class Budget:
    """A daily spending cap. ``reserve`` before a run, ``settle`` with the real cost after."""

    def __init__(self, daily_usd: float, clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.daily_usd, self.clock = daily_usd, clock
        self._day = ""
        self._spent = 0.0
        self._lock = threading.Lock()

    def _roll(self) -> None:
        today = self.clock().strftime("%Y-%m-%d")
        if today != self._day:
            self._day, self._spent = today, 0.0

    def reserve(self, amount: float) -> bool:
        with self._lock:
            self._roll()
            if self._spent + amount > self.daily_usd:
                return False
            self._spent += amount
            return True

    def settle(self, reserved: float, actual: float) -> None:
        with self._lock:
            self._roll()
            self._spent = max(self._spent - reserved + actual, 0.0)

    @property
    def spent(self) -> float:
        with self._lock:
            self._roll()
            return self._spent


class AskRequest(BaseModel):
    question: str = Field(min_length=1)
    # The page's language: used for the server's own messages. Answers follow the question.
    lang: Literal["en", "is"] = "en"


def _sse(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


def create_app(agent_factory: Callable[[], Agent], settings: Settings | None = None) -> FastAPI:
    """Build the app. ``agent_factory`` is called once, at startup; tests pass a fake."""
    settings = settings or Settings()
    app = FastAPI(title="erfaert", docs_url=None, redoc_url=None)
    agent = agent_factory()
    limiter = RateLimiter(settings.questions_per_ip_per_hour)
    budget = Budget(settings.daily_budget_usd)
    app.state.settings, app.state.budget, app.state.limiter = settings, budget, limiter

    def client_ip(request: Request) -> str:
        if settings.client_ip_header and (value := request.headers.get(settings.client_ip_header)):
            return value.strip()
        # Behind one trusted proxy, the LAST X-Forwarded-For entry is the address the proxy saw.
        # Earlier entries come from the client and can be anything, so using the first one would
        # let anyone dodge the rate limit by sending a fake header.
        if settings.trust_forwarded_for and (forwarded := request.headers.get("x-forwarded-for")):
            return forwarded.split(",")[-1].strip()
        return request.client.host if request.client else "unknown"

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"ok": True}

    @app.get("/api/info")
    def info() -> dict[str, Any]:
        return {
            "examples": EXAMPLES,  # by language
            "languages": list(LANGUAGES),
            "max_question_chars": settings.max_question_chars,
            "attribution": settings.attribution,
        }

    @app.post("/api/ask")
    def ask(body: AskRequest, request: Request) -> StreamingResponse:
        msg = MESSAGES[body.lang]
        question = body.question.strip()
        if not question:
            raise HTTPException(422, msg["empty"])
        if len(question) > settings.max_question_chars:
            raise HTTPException(422, msg["too_long"].format(n=settings.max_question_chars))
        if not limiter.allow(client_ip(request)):
            raise HTTPException(429, msg["rate_limited"])
        model = settings.model_icelandic if settings.model_icelandic and is_icelandic(question) else None
        reserve = settings.reserve_icelandic_usd if model else settings.reserve_per_question_usd
        if not budget.reserve(reserve):
            raise HTTPException(503, msg["budget"])

        events: queue.Queue[dict[str, Any] | None] = queue.Queue()

        def work() -> None:
            actual = 0.0
            try:
                result = agent.run(question, on_event=events.put, model=model)
                actual = result.usage.cost_usd
                events.put({
                    "type": "answer",
                    "answer": result.answer or msg["no_answer"],
                    "stop": result.stop,
                    "tools": sorted({c.name for c in result.tool_calls if not c.is_error}),
                    "duration_s": round(result.duration_s, 1),
                })
                log.info("answered in %.1fs, $%.5f, stop=%s", result.duration_s, actual, result.stop)
            except Exception:  # never leak internals to the page
                log.exception("agent run failed")
                actual = reserve  # unknown cost: keep the reservation
                events.put({"type": "error", "message": msg["error"]})
            finally:
                budget.settle(reserve, actual)
                events.put(None)

        threading.Thread(target=work, daemon=True).start()

        def stream() -> Iterator[str]:
            while True:
                event = events.get()
                if event is None:
                    return
                yield _sse(event)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.api_route("/", methods=["GET", "HEAD"])  # HEAD: uptime checkers
    def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


def build_default_app() -> FastAPI:
    """The real app: live Vegagerðin conditions, weather, forecasts and the Claude API."""
    import anthropic

    from roadroute import CachedConditions, RoadNetwork, RoutePlanner, Toolbox, fetch_conditions
    from roadroute.conditions import ATTRIBUTION as ROAD_ATTRIBUTION
    from roadroute.forecast import ATTRIBUTION as FORECAST_ATTRIBUTION
    from roadroute.forecast import CachedForecasts, RouteForecast
    from roadroute.weather import ATTRIBUTION as WEATHER_ATTRIBUTION
    from roadroute.weather import Cached, RouteWeather, fetch_latest, fetch_stations

    from ..config import DEFAULT_MODEL, AgentConfig

    network_path = os.environ.get("ERFAERT_NETWORK", "data/network.json.gz")
    model = os.environ.get("ERFAERT_MODEL", DEFAULT_MODEL)

    def factory() -> Agent:
        stations = Cached(fetch_stations, ttl_s=24 * 3600)
        toolbox = Toolbox(
            RoutePlanner(RoadNetwork.load(network_path), CachedConditions(fetch_conditions)),
            weather=RouteWeather(stations, Cached(fetch_latest, ttl_s=300)),
            forecast=RouteForecast(stations, CachedForecasts()),
        )
        return Agent(anthropic.Anthropic(), toolbox, AgentConfig(model=model, stream=True))

    settings = Settings(attribution=[ROAD_ATTRIBUTION, WEATHER_ATTRIBUTION, FORECAST_ATTRIBUTION])
    return create_app(factory, settings)


def main(argv: list[str] | None = None) -> int:
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(prog="erfaert-web", description="Run the erfaert web app.")
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))  # hosts set PORT
    args = parser.parse_args(argv)
    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        print("No API key in this shell: set ANTHROPIC_API_KEY first (see README).")
        return 2
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    uvicorn.run(build_default_app(), host=args.host, port=args.port)
    return 0
