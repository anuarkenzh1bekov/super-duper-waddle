import functools
import logging
import threading
import time

import pytest
from fastapi.testclient import TestClient

from af_agent import server
from af_agent.llm import LLMError, Unavailable
from af_agent.planner import Agent
from af_common.settings import Settings
from af_common.tokens import hash_token
from tests.agent_fakes import MemoryStore
from tests.unit.test_agent_planner import FakeLLM, plan_json
from tests.unit.test_agent_tools import make

TOKEN = "svc-token"
SETTINGS = Settings(agent_service_token_hash=hash_token(TOKEN))
MID = "11111111-1111-1111-1111-111111111111"


def test_markdown_fenced_plan_is_accepted_and_llm_outage_is_reported():
    fenced = "```json\n" + plan_json() + "\n```"
    ans = Agent(FakeLLM(fenced, "Done.")).ask("q", make())
    assert ans.status == "answered"

    class Down:
        def complete(self, s, u, timeout_s=None):
            raise LLMError("down")

    assert Agent(Down()).ask("q", make()).error == {"code": "llm_unavailable", "reason": "down"}


def test_llm_outage_during_wording_still_returns_computed_answer():
    class Flaky(FakeLLM):
        def complete(self, s, u, timeout_s=None):
            if self.replies:
                return super().complete(s, u)
            raise LLMError("down")

    ans = Agent(Flaky(plan_json())).ask("q", make())
    assert ans.status == "answered" and ans.text_source == "template" and ans.verdict == "confirmed"


@pytest.fixture
def client():
    app = server.create_app(SETTINGS, lambda mid: make(), FakeLLM(*([plan_json(), "Done."] * 3)), MemoryStore())
    return TestClient(app)


def test_service_requires_token_and_validates_input(client):
    body = {"match_id": MID, "question": "Do we concede shots?"}
    url = "/internal/v1/hypotheses"
    assert client.post(url, json=body).status_code == 401
    assert client.post(url, json=body, headers={"x-service-token": "wrong"}).status_code == 401
    h = {"x-service-token": TOKEN}
    assert client.post(url, json={**body, "question": ""}, headers=h).status_code == 422
    assert client.post(url, json={**body, "question": "x" * 501}, headers=h).status_code == 422
    assert client.get("/openapi.json").status_code == 404  # no public schema on the internal service


def test_an_unknown_match_is_a_404_and_leaves_no_question():
    def missing(_):
        raise LookupError

    store = MemoryStore()
    app = server.create_app(SETTINGS, missing, FakeLLM(), store)
    r = TestClient(app).post("/internal/v1/hypotheses", json={"match_id": MID, "question": "q"},
                             headers={"x-service-token": TOKEN})
    assert r.status_code == 404 and store.rows == {}


def test_a_question_with_a_known_id_is_not_asked_again():
    """The api repeats a request whose answer was lost: the model must not be paid twice."""
    store, llm = MemoryStore(), FakeLLM(plan_json(), "Done.")
    app = server.create_app(SETTINGS.model_copy(update={"agent_max_questions": 1}), lambda mid: make(), llm, store)
    hid = "22222222-2222-2222-2222-222222222222"
    body = {"match_id": MID, "question": "Do we concede?", "hypothesis_id": hid}
    c = TestClient(app)
    first = c.post("/internal/v1/hypotheses", json=body, headers={"x-service-token": TOKEN})
    end = time.monotonic() + 10
    while store.rows[hid]["status"] == "running" and time.monotonic() < end:
        time.sleep(0.01)
    again = []
    for _ in range(3):  # and it gives its place back
        time.sleep(0.02)
        again.append(c.post("/internal/v1/hypotheses", json=body, headers={"x-service-token": TOKEN}))
    app.state.questions.shutdown(wait=True)
    assert first.status_code == 202 and [r.status_code for r in again] == [200] * 3
    assert {r.json()["hypothesis_id"] for r in [first, *again]} == {hid}
    assert len(store.rows) == 1 and len(llm.prompts) <= 2 and store.rows[hid]["status"] == "done"


def test_hypothesis_is_stored_answered_in_background_and_failures_never_stay_running():
    store = MemoryStore()
    app = server.create_app(SETTINGS, lambda mid: make(), FakeLLM(plan_json(), "Done."), store)
    h = {"x-service-token": TOKEN}
    r = TestClient(app).post("/internal/v1/hypotheses", json={"match_id": MID, "question": "Do we concede?"}, headers=h)
    assert r.status_code == 202
    app.state.questions.shutdown(wait=True)
    row = store.rows[r.json()["hypothesis_id"]]
    assert row["status"] == "done" and row["answer"]["verdict"] == "confirmed"

    class Boom:
        def complete(self, s, u, timeout_s=None):
            raise ValueError("unexpected")

    store2 = MemoryStore()
    app2 = server.create_app(SETTINGS, lambda mid: make(), Boom(), store2)
    r = TestClient(app2).post("/internal/v1/hypotheses", json={"match_id": MID, "question": "q"}, headers=h)
    app2.state.questions.shutdown(wait=True)
    assert store2.rows[r.json()["hypothesis_id"]]["status"] == "failed"
    assert TestClient(app).post("/internal/v1/hypotheses", json={"match_id": MID, "question": "q"}).status_code == 401


def test_failed_answer_is_logged_with_the_cause_and_without_the_question(caplog):
    class Boom:
        def complete(self, s, u, timeout_s=None):
            raise ValueError("unexpected reply")

    store = MemoryStore()
    app = server.create_app(SETTINGS, lambda mid: make(), Boom(), store)
    r = TestClient(app).post("/internal/v1/hypotheses", json={"match_id": MID, "question": "a private question"},
                             headers={"x-service-token": TOKEN, "x-request-id": "req-1"})
    app.state.questions.shutdown(wait=True)
    assert store.rows[r.json()["hypothesis_id"]]["error"] == {"code": "internal_error"}
    rec = next(x for x in caplog.records if x.levelno == logging.ERROR)
    assert rec.exc_info[0] is ValueError and rec._af_ctx["request_id"] == "req-1"
    assert rec._af_ctx["hypothesis_id"] == r.json()["hypothesis_id"] and "a private question" not in caplog.text


def test_storing_failure_is_logged_and_does_not_escape(caplog):
    class Broken(MemoryStore):
        def finish(self, *a):
            raise RuntimeError("database is away")

        fail = finish

    app = server.create_app(SETTINGS, lambda mid: make(), FakeLLM(plan_json(), "Done."), Broken())
    r = TestClient(app).post("/internal/v1/hypotheses", json={"match_id": MID, "question": "q"},
                             headers={"x-service-token": TOKEN})
    app.state.questions.shutdown(wait=True)
    assert r.status_code == 202 and "database is away" in caplog.text


def test_without_a_model_the_service_runs_and_refuses_questions():
    store = MemoryStore()
    c = TestClient(server.create_app(SETTINGS, lambda mid: make(), Unavailable("no key"), store))
    assert c.get("/healthz").json() == {"status": "ok", "llm": "unavailable: no key"}
    r = c.post("/internal/v1/hypotheses", json={"match_id": MID, "question": "q"}, headers={"x-service-token": TOKEN})
    assert r.status_code == 503 and store.rows == {}


def test_questions_over_the_limit_are_refused_at_once_and_places_are_given_back():
    gate, store = threading.Event(), MemoryStore()

    class Slow(FakeLLM):
        def complete(self, s, u, timeout_s=None):
            gate.wait(20)
            return super().complete(s, u)

    settings = SETTINGS.model_copy(update={"agent_max_questions": 2})
    app = server.create_app(settings, lambda mid: make(), Slow(*[plan_json(), plan_json(), "Done.", "Done."]), store)
    ask = functools.partial(TestClient(app).post, "/internal/v1/hypotheses",
                            json={"match_id": MID, "question": "q"}, headers={"x-service-token": TOKEN})
    try:
        assert [ask().status_code for _ in range(3)] == [202, 202, 429]
        assert len(store.rows) == 2  # the refused question left no row behind
    finally:
        gate.set()
    end = time.monotonic() + 10
    while any(r["status"] == "running" for r in store.rows.values()) and time.monotonic() < end:
        time.sleep(0.01)
    time.sleep(0.05)
    assert ask().status_code == 202

    class NoDb(MemoryStore):
        def create(self, *a, **kw):
            raise RuntimeError("the database is away")

    app = server.create_app(settings, lambda mid: make(), FakeLLM(), NoDb())
    c = TestClient(app, raise_server_exceptions=False)
    body = {"match_id": MID, "question": "q"}
    codes = [c.post("/internal/v1/hypotheses", json=body, headers={"x-service-token": TOKEN}).status_code
             for _ in range(4)]
    assert codes == [500] * 4  # a question that was not stored does not keep its place
