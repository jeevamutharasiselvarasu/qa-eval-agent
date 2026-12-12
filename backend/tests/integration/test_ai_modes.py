"""With AI and without AI: the setting, what each mode uses, and that the Python models step in when the AI fails."""

import json

import httpx
import pytest
from test_settings_testpack import _new_run

from app.services import llm as llm_mod

GOOD_SQL = "SELECT 1 AS one"


@pytest.fixture
def fake_ai(monkeypatch):
    """An OpenAI-compatible endpoint on a mock transport; records every call."""
    calls, state = [], {"fail": False}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append({"url": str(request.url), "user": body["messages"][1]["content"], "auth": request.headers.get("authorization")})
        if state["fail"]:
            return httpx.Response(500, json={"error": "down"})
        user = body["messages"][1]["content"]
        if user.startswith("Write "):
            content = {"code": "SELECT 42 AS answer", "explanation": "changed as asked"}
        elif user.startswith("Explain"):
            content = {"explanation": "AI explanation"}
        elif user.startswith("Fix"):
            content = {"code": "SELECT 1", "explanation": "AI fix"}
        elif user.startswith("Analyze"):
            content = {"category": "VALUE_MISMATCH", "suspected_layer": "TRANSFORMATION", "likely_explanations": ["AI thinks so"]}
        else:
            content = {"rules": [{"kind": "OTHER", "description": "AI note", "confidence": "LOW"}], "gaps": []}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(content)}}]})

    real_init = llm_mod.OpenAILLM.__init__

    def init(self, client=None, config=None):
        cfg = config or {}
        real_init(
            self,
            client=httpx.Client(transport=httpx.MockTransport(handler), headers={"Authorization": f"Bearer {cfg.get('api_key')}"}),
            config=config,
        )

    monkeypatch.setattr(llm_mod.OpenAILLM, "__init__", init)
    return calls, state


def _with_ai(client, **extra):
    r = client.put(
        "/api/settings/ai",
        json={"mode": "with_ai", "base_url": "https://api.example-ai.com/v1", "model": "gpt-test", "api_key": "sk-secret-1", **extra},
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_without_ai_is_the_default_and_the_setting_hides_the_key(client):
    meta = client.get("/api/meta").json()
    assert meta["ai_mode"] == "without_ai" and meta["llm_mode"] == "python"
    cfg = client.get("/api/settings/ai").json()
    assert cfg["mode"] == "without_ai" and cfg["key_set"] is False and "api_key" not in cfg
    assert client.put("/api/settings/ai", json={"mode": "with_ai"}).status_code == 400  # no key yet
    assert (
        client.put("/api/settings/ai", json={"mode": "with_ai", "api_key": "k", "base_url": "http://ai.example.com/v1"}).status_code == 400
    )
    ok = client.put(
        "/api/settings/ai", json={"mode": "with_ai", "api_key": "k", "base_url": "http://localhost:11434/v1", "model": "llama3"}
    )
    assert ok.status_code == 200  # a model server on this machine may use http
    saved = _with_ai(client)
    assert saved["mode"] == "with_ai" and saved["key_set"] and saved["model"] == "gpt-test" and "sk-secret-1" not in json.dumps(saved)
    meta = client.get("/api/meta").json()
    assert meta["ai_mode"] == "with_ai" and meta["ai_model"] == "gpt-test" and meta["llm_allow_data_samples"] is False
    off = client.put("/api/settings/ai", json={"mode": "without_ai"}).json()
    assert off["mode"] == "without_ai" and off["key_set"]  # switching off keeps the key for later
    assert client.get("/api/meta").json()["ai_mode"] == "without_ai"


def test_without_ai_everything_comes_from_the_python_models(client):
    rid, _ = _new_run(client)
    ex = client.post(
        f"/api/runs/{rid}/transformations/explain", json={"mode": "SQL", "code": "SELECT c.CUSTOMER_ID FROM customers c"}
    ).json()
    assert ex["provider"] == "python" and "copied from c.CUSTOMER_ID" in ex["explanation"]
    fix = client.post(
        f"/api/runs/{rid}/transformations/fix",
        json={"mode": "SQL", "code": "SELECT CUSTOMR_ID FROM customers", "error": 'Referenced column "CUSTOMR_ID" not found'},
    ).json()
    assert fix["provider"] == "python" and "CUSTOMER_ID" in fix["code"]
    r = client.post(f"/api/runs/{rid}/transformations/generate", json={"mode": "SQL", "instruction": "round to 3 decimals"})
    assert r.status_code == 400 and "With AI" in r.json()["detail"]  # written instructions need AI
    versions = client.get(f"/api/runs/{rid}/transformations").json()
    assert versions["versions"][-1]["origin"] == "GENERATED"  # built by the compiler, not by AI
    reqs = client.get(f"/api/runs/{rid}/requirements").json()
    assert not any(q["provenance"] == "AI_INFERRED" for q in reqs["requirements"])


def test_with_ai_the_ai_answers_but_the_first_sql_and_record_values_stay_local(client, fake_ai):
    calls, state = fake_ai
    _with_ai(client)
    rid, _ = _new_run(client)
    versions = client.get(f"/api/runs/{rid}/transformations").json()["versions"]
    assert versions[-1]["origin"] == "GENERATED"  # the first SQL always comes from the compiler
    assert not any(c["user"].startswith("Write ") for c in calls)
    assert any("Extract candidate" in c["user"] for c in calls) and all(c["auth"] == "Bearer sk-secret-1" for c in calls)
    reqs = client.get(f"/api/runs/{rid}/requirements").json()["requirements"]
    assert any(q["provenance"] == "AI_INFERRED" and q["description"] == "AI note" for q in reqs)

    ex = client.post(f"/api/runs/{rid}/transformations/explain", json={"mode": "SQL", "code": GOOD_SQL}).json()
    assert ex == {"explanation": "AI explanation", "provider": "ai"}
    v = client.post(f"/api/runs/{rid}/transformations/generate", json={"mode": "SQL", "instruction": "answer 42"}).json()
    assert v["origin"] == "AI_EDITED" and v["code"] == "SELECT 42 AS answer"

    # the AI is down: the Python models answer instead, and say so
    state["fail"] = True
    ex = client.post(f"/api/runs/{rid}/transformations/explain", json={"mode": "SQL", "code": GOOD_SQL}).json()
    assert ex["provider"] == "python" and "Output columns" in ex["explanation"]
    r = client.post(f"/api/runs/{rid}/transformations/generate", json={"mode": "SQL", "instruction": "answer 42"})
    assert r.status_code == 400 and "AI generation failed" in r.json()["detail"]


def test_with_ai_failure_analysis_gets_no_record_values_unless_allowed(client, fake_ai, tmp_path):
    from test_defects import _buggy

    calls, _ = fake_ai
    _with_ai(client)
    rid, done = _buggy(client, tmp_path)
    analyses = [c for c in calls if c["user"].startswith("Analyze")]
    assert analyses and not any("sample_differences" in c["user"] for c in analyses)
    detail = client.get(f"/api/executions/{done['id']}").json()
    a = next(r["analysis"] for r in detail["results"] if r.get("analysis") and "CUSTOMER_NAME" in r["title"])
    assert a["provider"] == "ai" and "AI thinks so" in a["likely_explanations"]
    # the value patterns are still found, on this machine, by the Python models
    assert any("spaces" in x or "case" in x for x in a["likely_explanations"])


def test_the_connection_test_reports_success_and_failure_without_saving(client, fake_ai):
    calls, state = fake_ai
    r = client.post(
        "/api/settings/ai/test", json={"base_url": "https://api.example-ai.com/v1", "model": "gpt-test", "api_key": "sk-try"}
    ).json()
    assert r["ok"] and r["model"] == "gpt-test" and calls and "SELECT 1 AS one" in calls[-1]["user"]  # no run data is sent
    state["fail"] = True
    r = client.post(
        "/api/settings/ai/test", json={"base_url": "https://api.example-ai.com/v1", "model": "gpt-test", "api_key": "sk-try"}
    ).json()
    assert r["ok"] is False and r["hint"]
    assert client.get("/api/settings/ai").json()["mode"] == "without_ai"  # testing saves nothing
