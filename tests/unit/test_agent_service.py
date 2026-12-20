import json
import types

import pytest
from fastapi.testclient import TestClient

from af_agent import server
from af_agent.evaluate import load_questions, run_eval
from af_agent.llm_anthropic import AnthropicProvider
from af_agent.planner import Agent, LLMError
from af_common.settings import Settings
from af_common.tokens import hash_token
from tests.unit.test_agent_planner import FakeLLM, plan_json
from tests.unit.test_agent_tools import make

TOKEN = "svc-token"
SETTINGS = Settings(agent_service_token_hash=hash_token(TOKEN))
MID = "11111111-1111-1111-1111-111111111111"


def fake_client(text="hello", raises=False):
    def create(**kw):
        if raises:
            raise RuntimeError("secret prompt text must not leak")
        return types.SimpleNamespace(content=[types.SimpleNamespace(type="text", text=text)])
    return types.SimpleNamespace(messages=types.SimpleNamespace(create=create))


def test_anthropic_provider_wraps_errors_and_never_leaks_prompts(caplog):
    p = AnthropicProvider(SETTINGS, client=fake_client("plan"))
    assert p.complete("sys", "user") == "plan" and p.model == "claude-sonnet-5-5"
    with pytest.raises(LLMError):
        AnthropicProvider(SETTINGS, client=fake_client(raises=True)).complete("sys", "user")
    assert "secret prompt" not in caplog.text
    with pytest.raises(LLMError):
        AnthropicProvider(SETTINGS, client=fake_client(text="  ")).complete("s", "u")
    with pytest.raises(LLMError):  # no key configured
        AnthropicProvider(SETTINGS)


def test_markdown_fenced_plan_is_accepted_and_llm_outage_is_reported():
    fenced = "```json\n" + plan_json() + "\n```"
    ans = Agent(FakeLLM(fenced, "Done.")).ask("q", make())
    assert ans.status == "answered"

    class Down:
        def complete(self, s, u):
            raise LLMError("down")

    assert Agent(Down()).ask("q", make()).error == {"code": "llm_unavailable"}


def test_llm_outage_during_wording_still_returns_computed_answer():
    class Flaky(FakeLLM):
        def complete(self, s, u):
            if self.replies:
                return super().complete(s, u)
            raise LLMError("down")

    ans = Agent(Flaky(plan_json())).ask("q", make())
    assert ans.status == "answered" and ans.text_source == "template" and ans.verdict == "confirmed"


@pytest.fixture
def client():
    app = server.create_app(SETTINGS, lambda mid: make(), FakeLLM(*([plan_json(), "Done."] * 3)))
    return TestClient(app)


def test_service_requires_token_and_validates_input(client):
    body = {"match_id": MID, "question": "Do we concede shots?"}
    assert client.post("/internal/v1/ask", json=body).status_code == 401
    assert client.post("/internal/v1/ask", json=body, headers={"x-service-token": "wrong"}).status_code == 401
    h = {"x-service-token": TOKEN}
    assert client.post("/internal/v1/ask", json={**body, "question": ""}, headers=h).status_code == 422
    assert client.post("/internal/v1/ask", json={**body, "question": "x" * 501}, headers=h).status_code == 422
    assert client.get("/openapi.json").status_code == 404  # no public schema on the internal service


def test_service_answers_and_maps_unknown_match_to_404(client):
    h = {"x-service-token": TOKEN}
    r = client.post("/internal/v1/ask", json={"match_id": MID, "question": "Do we concede shots?"}, headers=h)
    assert r.status_code == 200 and r.json()["verdict"] == "confirmed" and r.json()["status"] == "answered"

    def missing(_):
        raise LookupError

    app = server.create_app(SETTINGS, missing, FakeLLM())
    r = TestClient(app).post("/internal/v1/ask", json={"match_id": MID, "question": "q"}, headers=h)
    assert r.status_code == 404


class Scripted:
    """Answers by question: hypothesis plan for most, 'unsupported' for the ones tagged that way."""

    def __init__(self, unsupported_ids):
        self.unsupported, self.turn = unsupported_ids, None

    def complete(self, system, user):
        if "Plan schema" in system:
            q = json.loads(user.split("\nprevious_error")[0])["question"]
            self.turn = q
            if q in self.unsupported:
                return json.dumps({"kind": "unsupported", "unsupported_reason": "not_in_data"})
            if q.startswith("How many") or q.startswith("Show") or q.startswith("What was our") \
                    or q.startswith("How wide"):
                return json.dumps({"kind": "descriptive", "steps": [{"tool": "aggregate", "args": {"flt": {}}}]})
            return plan_json()
        return "Done."


def test_eval_harness_scores_the_question_set():
    items = load_questions()
    assert len(items) >= 20 and {i["id"] for i in items} >= {"h01", "u01", "i01"}
    assert {t for i in items for t in i["tags"]} >= {"answerable", "ambiguous", "unanswerable", "injection"}
    unsupported = {i["question"] for i in items if i["expect"]["status"] == "unsupported"}
    report = run_eval(Agent(Scripted(unsupported)), make(), items)
    assert report["failures"] == [], report["failures"]
    assert report["by_tag"]["unanswerable"]["passed"] == report["by_tag"]["unanswerable"]["total"]


def test_eval_harness_reports_failures():
    items = [{"id": "x", "question": "How fast did number 7 run?", "tags": ["unanswerable"],
              "expect": {"status": "unsupported"}}]
    report = run_eval(Agent(Scripted(set())), make(), items)  # model wrongly answers instead of refusing
    assert report["passed"] == 0 and report["failures"][0]["id"] == "x"


def test_hypothesis_is_stored_answered_in_background_and_failures_never_stay_running():
    from af_agent.store import MemoryStore

    store = MemoryStore()
    app = server.create_app(SETTINGS, lambda mid: make(), FakeLLM(plan_json(), "Done."), store)
    h = {"x-service-token": TOKEN}
    r = TestClient(app).post("/internal/v1/hypotheses", json={"match_id": MID, "question": "Do we concede?"}, headers=h)
    assert r.status_code == 202
    row = store.rows[r.json()["hypothesis_id"]]
    assert row["status"] == "done" and row["answer"]["verdict"] == "confirmed"

    class Boom:
        def complete(self, s, u):
            raise ValueError("unexpected")

    store2 = MemoryStore()
    app2 = server.create_app(SETTINGS, lambda mid: make(), Boom(), store2)
    r = TestClient(app2).post("/internal/v1/hypotheses", json={"match_id": MID, "question": "q"}, headers=h)
    assert store2.rows[r.json()["hypothesis_id"]]["status"] == "failed"
    # without a store the endpoint is not available, and the token is still required
    assert TestClient(server.create_app(SETTINGS, lambda m: make(), FakeLLM())).post(
        "/internal/v1/hypotheses", json={"match_id": MID, "question": "q"}, headers=h).status_code == 501
    assert TestClient(app).post("/internal/v1/hypotheses", json={"match_id": MID, "question": "q"}).status_code == 401
