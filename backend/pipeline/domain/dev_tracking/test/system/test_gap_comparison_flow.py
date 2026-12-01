"""Local PR checkout -> graph -> history, with only the model and task write mocked."""

import json
import subprocess
from datetime import datetime
from types import SimpleNamespace

from pipeline.domain.dev_tracking.schemas import DevGapReportResponse


def test_local_pr_gap_comparison_and_history(monkeypatch, tmp_path, dev_analysis_db_session):
    from auth.shared_models import PublishedSnapshot, DevKnowledgeArtifact
    from pipeline.domain.agile import task_coordinator
    from pipeline.domain.dev_tracking import nodes
    from pipeline.domain.dev_tracking.analysis_history import get_analysis_detail
    from pipeline.domain.dev_tracking.service import run_dev_tracking_analysis
    from pipeline.orchestration.dev_tracking_graphs import _PipelineRegistry

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-b", "main")
    git("config", "user.name", "GAP test")
    git("config", "user.email", "gap-test@example.invalid")
    source = tmp_path / "api"
    source.mkdir()
    (source / "pages.py").write_text("def list_pages(user):\n    return []\n")
    git("add", "api/pages.py")
    git("commit", "-m", "base")
    git("switch", "-c", "feature/pages")
    (source / "pages.py").write_text("def list_pages(user):\n    return db.query(Page).all()\n")
    git("commit", "-am", "implement page list without workspace filter")
    sha = git("rev-parse", "HEAD")

    bind = dev_analysis_db_session.get_bind()
    PublishedSnapshot.__table__.create(bind, checkfirst=True)
    DevKnowledgeArtifact.__table__.create(bind, checkfirst=True)
    dev_analysis_db_session.add(PublishedSnapshot(
        id="notion-spec", team_id="team-1", title="페이지 목록 설계", published_at=datetime(2026, 1, 1),
        snapshot_data=json.dumps({"apis": [{
            "name": "list_pages", "method": "GET", "path": "/pages",
            "description": "로그인 사용자가 참여한 워크스페이스의 페이지만 반환",
        }]}),
    ))
    dev_analysis_db_session.commit()
    calls = []

    def compare(**kwargs):
        context = json.loads(kwargs["user_msg"])["design_implementation_comparison"]
        assert context["head_sha"] == sha
        assert "db.query(Page).all()" in context["code"][0]["content"]
        assert context["contracts"][0]["contract"]["path"] == "/pages"
        calls.append(context)
        gap = {
            "gap_id": "GAP_1", "type": "BEHAVIOR_MISMATCH", "severity": "HIGH", "spec_target": "list_pages",
            "description": "조회 코드에 워크스페이스 조건이 없습니다.",
            "design_requirement": "현재 워크스페이스의 페이지 조회", "actual_implementation": "페이지 전체 조회",
            "impact": "다른 워크스페이스의 페이지가 포함될 가능성", "recommendation": "팀 범위 및 멤버십 필터 확인",
            "code_references": [{"file": "api/pages.py", "start_line": 2, "end_line": 2,
                                 "quote": "    return db.query(Page).all()"}],
        }
        return SimpleNamespace(parsed=DevGapReportResponse.model_validate({"gaps": [gap], "comparisons": [{
            "spec_target": "list_pages", "outcome": "DIFFERENT", "explanation": gap["description"],
            "code_references": gap["code_references"],
        }]}), usage={}, cost=0, retry_count=0)

    monkeypatch.setattr(nodes, "_call_structured_for_gap", compare)
    monkeypatch.setattr(task_coordinator, "create_task", lambda **kwargs: {
        "id": "mock-task", "task_type": kwargs["task_type"], "status": kwargs["status"],
    })
    _PipelineRegistry._cache.clear()
    try:
        result = run_dev_tracking_analysis({
            "repository": {"owner": "example", "repo": "notion-demo"},
            "pull_request": {"pr_number": 1, "branch_name": "feature/pages", "base_branch": "main",
                             "head_sha": sha, "created_at": "2026-02-01T00:00:00Z"},
            "source_dir": str(tmp_path), "team_id": "team-1", "api_key": "mock-only",
            "use_llm_forensic_profiler": False, "use_llm_gap_analyzer": True,
            "use_llm_intent_classifier": False, "notify_pr": False,
        }, shared_db=dev_analysis_db_session)
    finally:
        _PipelineRegistry._cache.clear()
    assert len(calls) == 1
    assert result["status"] == "pending_pm_approval"
    state = result["data"]
    assert state["gap_report"][0]["type"] == "BEHAVIOR_MISMATCH"
    assert state["pm_report"]["comparison_summary"]["difference_count"] == 1
    assert state["pm_report"]["comparison_summary"]["unverified_count"] == 0
    assert state["pm_report"]["security_gate"]["success_eligible"] is False
    detail = get_analysis_detail(state["analysis_persistence"]["analysis_id"], dev_analysis_db_session)["data"]
    assert "설계 기준:" in detail["gap_items"][0]["description"]
    assert detail["pm_report"]["comparison_summary"]["comparisons"][0]["outcome"] == "DIFFERENT"
    assert git("rev-parse", "HEAD") == sha
