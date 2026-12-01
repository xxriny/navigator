"""HTTP and legacy import contracts stay stable after the router extraction."""

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient


def test_manual_analysis_keeps_authenticated_identity_and_response(monkeypatch):
    from auth.database import get_shared_db
    from auth.deps import get_current_user
    from pipeline.domain import dev_tracking
    from transport.rest_handler import rest_router

    captured = {}

    def analyze(payload, *, shared_db):
        captured.update(payload)
        assert shared_db is None
        return {"status": "pending_pm_approval", "timeline": [], "data": {"gap_report": []}}

    monkeypatch.setattr(dev_tracking, "run_dev_tracking_analysis", analyze)
    app = FastAPI()
    app.include_router(rest_router)
    app.dependency_overrides[get_shared_db] = lambda: None
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id="member-1", team_id="team-1", role="backend", github_oauth_token="user-token",
    )
    body = {
        "repository": {"owner": "org", "repo": "app"},
        "pull_request": {"pr_number": 7, "head_sha": "abc123", "branch_name": "feature/a"},
        "source_dir": "/local/project", "team_id": "team-1", "created_by": "client-value",
        "use_llm_gap_analyzer": False,
    }
    with TestClient(app) as client:
        response = client.post("/api/dev-tracking/pr", json=body)
        assert response.status_code == 200
        assert response.json() == {
            "status": "ok",
            "data": {"status": "pending_pm_approval", "timeline": [], "data": {"gap_report": []}},
        }
        assert captured["created_by"] == "member-1"
        assert captured["team_id"] == "team-1"
        assert captured["source_dir"] == "/local/project"
        assert captured["github_oauth_token"] == "user-token"
        assert captured["use_llm_gap_analyzer"] is False
        captured.clear()
        denied = client.post("/api/dev-tracking/pr", json={**body, "team_id": "other-team"})
        assert denied.status_code == 403
        assert captured == {}


def test_dev_tracking_routes_keep_flat_legacy_registration():
    from transport.rest_handler import rest_router

    expected = [
        ("POST", "/api/webhook/github"),
        ("POST", "/api/dev-tracking/pr"),
        ("POST", "/api/dev-tracking/knowledge/query"),
        ("GET", "/api/dev-tracking/analyses"),
        ("GET", "/api/dev-tracking/analyses/{analysis_id}"),
        ("POST", "/api/dev-tracking/gaps/{gap_item_id}/approve"),
        ("POST", "/api/dev-tracking/gaps/{gap_item_id}/reject"),
        ("POST", "/api/dev-tracking/tasks/{task_id}/approve"),
        ("POST", "/api/dev-tracking/tasks/{task_id}/reject"),
        ("POST", "/api/dev-tracking/tasks/{task_id}/sa-review"),
    ]
    paths = {path for _, path in expected}
    actual = [
        (method, route.path)
        for route in rest_router.routes
        if route.path in paths
        for method in route.methods
    ]
    assert actual == expected
