"""The web API, with a fake agent: streaming, limits, budget and error handling."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from erfaert.usage import Usage
from erfaert.web.app import Budget, RateLimiter, Settings, create_app


class FakeAgent:
    def __init__(self, answer="**Yes.** Every segment is GREIDFAERT.", cost=0.001, fail=False):
        self.answer, self.cost, self.fail = answer, cost, fail
        self.questions = []
        self.models = []

    def run(self, question, on_event=None, model=None):
        self.questions.append(question)
        self.models.append(model)
        on_event({"type": "thinking", "iteration": 1})
        on_event({"type": "tool_start", "name": "get_route_conditions", "input": {}})
        on_event({"type": "tool_end", "name": "get_route_conditions", "is_error": False, "ms": 120})
        on_event({"type": "thinking", "iteration": 2})
        on_event({"type": "text", "iteration": 2, "text": self.answer[:5]})
        if self.fail:
            raise RuntimeError("API exploded with a secret stack trace")
        usage = Usage(cost_usd=self.cost)
        tool = SimpleNamespace(name="get_route_conditions", is_error=False)
        return SimpleNamespace(answer=self.answer, stop="end_turn", tool_calls=[tool], usage=usage, duration_s=1.23)


def client(agent=None, **settings) -> tuple[TestClient, FakeAgent]:
    agent = agent or FakeAgent()
    app = create_app(lambda: agent, Settings(attribution=["Road data: Vegagerðin, CC BY 4.0"], **settings))
    return TestClient(app), agent


def events(response) -> list[dict]:
    return [json.loads(line[6:]) for line in response.text.split("\n\n") if line.startswith("data: ")]


def test_page_and_static_files_are_served():
    c, _ = client()
    page = c.get("/")
    assert page.status_code == 200 and "Er fært?" in page.text
    assert c.get("/static/app.js").status_code == 200
    assert c.get("/static/style.css").status_code == 200
    assert c.head("/").status_code == 200


def test_info_has_examples_limits_and_attribution():
    info = client(max_question_chars=200)[0].get("/api/info").json()
    assert info["examples"]["en"] and info["examples"]["is"] and info["max_question_chars"] == 200
    assert info["languages"] == ["en", "is"]
    assert info["attribution"] == ["Road data: Vegagerðin, CC BY 4.0"]


def test_ask_streams_progress_then_the_answer():
    c, agent = client()
    response = c.post("/api/ask", json={"question": "  Can I drive to Akureyri?  "})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    got = events(response)
    assert [e["type"] for e in got] == ["thinking", "tool_start", "tool_end", "thinking", "text", "answer"]
    assert got[-1]["answer"].startswith("**Yes.**")
    assert got[-1]["tools"] == ["get_route_conditions"] and got[-1]["duration_s"] == 1.2
    assert agent.questions == ["Can I drive to Akureyri?"], "question is trimmed"


@pytest.mark.parametrize("question, status", [("", 422), ("   ", 422), ("x" * 301, 422)])
def test_rejects_empty_or_long_questions(question, status):
    c, agent = client()
    assert c.post("/api/ask", json={"question": question}).status_code == status
    assert agent.questions == []


def test_rate_limit_per_client():
    c, _ = client(questions_per_ip_per_hour=2)
    assert c.post("/api/ask", json={"question": "a"}).status_code == 200
    assert c.post("/api/ask", json={"question": "b"}).status_code == 200
    blocked = c.post("/api/ask", json={"question": "c"})
    assert blocked.status_code == 429 and "a lot of questions" in blocked.json()["detail"]


def test_daily_budget_stops_the_service():
    c, agent = client(FakeAgent(cost=0.35), daily_budget_usd=0.50, reserve_per_question_usd=0.20)
    assert c.post("/api/ask", json={"question": "a"}).status_code == 200  # spent 0.35
    assert c.post("/api/ask", json={"question": "b"}).status_code == 503  # 0.35 + 0.20 reserve > 0.50
    assert len(agent.questions) == 1


def test_failures_are_reported_without_internals():
    c, _ = client(FakeAgent(fail=True))
    got = events(c.post("/api/ask", json={"question": "a"}))
    assert got[-1]["type"] == "error"
    assert "secret" not in got[-1]["message"] and "try again" in got[-1]["message"]


def test_empty_answer_gets_a_safe_fallback():
    got = events(client(FakeAgent(answer=""))[0].post("/api/ask", json={"question": "a"}))
    assert "umferdin.is" in got[-1]["answer"]


def test_forwarded_for_only_trusted_when_configured():
    c, _ = client(questions_per_ip_per_hour=1)
    c.post("/api/ask", json={"question": "a"}, headers={"X-Forwarded-For": "1.1.1.1"})
    assert c.post("/api/ask", json={"question": "b"}, headers={"X-Forwarded-For": "2.2.2.2"}).status_code == 429

    c, _ = client(questions_per_ip_per_hour=1, trust_forwarded_for=True)
    c.post("/api/ask", json={"question": "a"}, headers={"X-Forwarded-For": "1.1.1.1"})
    assert c.post("/api/ask", json={"question": "b"}, headers={"X-Forwarded-For": "2.2.2.2"}).status_code == 200


def test_host_client_ip_header_wins():
    c, _ = client(questions_per_ip_per_hour=1, client_ip_header="fly-client-ip")
    c.post("/api/ask", json={"question": "a"}, headers={"Fly-Client-IP": "5.5.5.5"})
    assert c.post("/api/ask", json={"question": "b"}, headers={"Fly-Client-IP": "6.6.6.6"}).status_code == 200
    assert c.post("/api/ask", json={"question": "c"}, headers={"Fly-Client-IP": "5.5.5.5"}).status_code == 429


def test_spoofed_forwarded_for_does_not_dodge_the_limit():
    """The proxy appends the real address; a client-supplied first entry must not count."""
    c, _ = client(questions_per_ip_per_hour=1, trust_forwarded_for=True)
    c.post("/api/ask", json={"question": "a"}, headers={"X-Forwarded-For": "fake-1, 9.9.9.9"})
    second = c.post("/api/ask", json={"question": "b"}, headers={"X-Forwarded-For": "fake-2, 9.9.9.9"})
    assert second.status_code == 429


# -- the guards on their own -------------------------------------------------------------------

def test_rate_limiter_window_rolls():
    clock = {"t": 0.0}
    limiter = RateLimiter(2, window_s=10, clock=lambda: clock["t"])
    assert limiter.allow("a") and limiter.allow("a") and not limiter.allow("a")
    assert limiter.allow("b"), "per key"
    clock["t"] = 11
    assert limiter.allow("a")


def test_budget_resets_each_day_and_settles_actual_cost():
    day = {"d": datetime(2026, 11, 30, tzinfo=timezone.utc)}
    budget = Budget(1.0, clock=lambda: day["d"])
    assert budget.reserve(0.6)
    budget.settle(0.6, 0.1)
    assert budget.spent == pytest.approx(0.1)
    assert budget.reserve(0.9) and not budget.reserve(0.1)
    day["d"] = datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert budget.spent == 0.0 and budget.reserve(0.9)


def test_icelandic_questions_can_use_another_model():
    c, agent = client(model_icelandic="claude-sonnet-5-5")
    c.post("/api/ask", json={"question": "Er fært frá Akureyri til Húsavíkur?"})
    c.post("/api/ask", json={"question": "Can I drive to Vík?"})
    assert agent.models == ["claude-sonnet-5-5", None]


def test_without_the_setting_every_question_uses_the_default_model():
    c, agent = client()
    c.post("/api/ask", json={"question": "Er fært til Ísafjarðar?"})
    assert agent.models == [None]


@pytest.mark.parametrize("question, icelandic", [
    ("Er fært frá Akureyri til Húsavíkur?", True),
    ("Hvernig er að keyra til Reykjavíkur?", True),
    ("Can I drive from Reykjavik to Akureyri?", False),
    ("Is the road to Ísafjörður open?", False),  # Icelandic place names alone don't count
    ("Kemst ég til Ísafjarðar núna?", True),
])
def test_is_icelandic(question, icelandic):
    from erfaert.web.app import is_icelandic
    assert is_icelandic(question) is icelandic


def test_server_messages_follow_the_page_language():
    c, _ = client(max_question_chars=10)
    en = c.post("/api/ask", json={"question": "x" * 11})
    is_ = c.post("/api/ask", json={"question": "x" * 11, "lang": "is"})
    assert en.json()["detail"] == "Keep the question under 10 characters."
    assert is_.json()["detail"] == "Hafðu spurninguna styttri en 10 stafi."


def test_unknown_language_is_rejected():
    assert client()[0].post("/api/ask", json={"question": "a", "lang": "de"}).status_code == 422


def test_icelandic_error_event():
    got = events(client(FakeAgent(fail=True))[0].post("/api/ask", json={"question": "a", "lang": "is"}))
    assert got[-1] == {"type": "error", "message": "Eitthvað fór úrskeiðis hjá okkur. Reyndu aftur."}


def test_page_has_the_language_toggle():
    page = client()[0].get("/").text
    assert 'data-lang="en" aria-pressed="true"' in page and 'data-lang="is"' in page
