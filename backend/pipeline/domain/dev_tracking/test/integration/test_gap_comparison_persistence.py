"""Comparison explanations survive the existing database and history API format."""

from pipeline.domain.dev_tracking.nodes import _validate_llm_gap_report
from pipeline.domain.dev_tracking.persistence import analysis_persister
from pipeline.domain.dev_tracking.analysis_history import get_analysis_detail


def test_comparison_explanation_survives_history_roundtrip(tmp_path, dev_analysis_db_session):
    source = tmp_path / "api"
    source.mkdir()
    (source / "pages.py").write_text("def list_pages():\n    return []\n")
    state = {
        "source_dir": str(tmp_path), "team_id": "team-1",
        "pr_context": {"owner": "org", "repo": "app", "pr_number": 1, "head_sha": "abc123"},
        "published_spec_snapshot": {"api_contracts": [{"name": "list_pages", "description": "페이지 목록 반환"}]},
        "implementation_evidence": {"complete": True, "head_sha": "abc123", "files": [{
            "file": "api/pages.py", "symbols": [{"name": "list_pages", "start_line": 1}],
        }]},
    }
    state["gap_report"] = _validate_llm_gap_report([{
        "gap_id": "GAP_1", "severity": "MED", "type": "PARTIAL_IMPLEMENTATION",
        "spec_target": "list_pages", "description": "목록을 읽지 않고 빈 배열을 반환합니다.",
        "design_requirement": "저장된 페이지 목록 반환", "actual_implementation": "항상 빈 배열 반환",
        "impact": "저장된 페이지를 조회할 수 없음", "recommendation": "저장소 조회 구현",
        "code_references": [{"file": "api/pages.py", "start_line": 2, "end_line": 2, "quote": "    return []"}],
    }], state)
    saved = analysis_persister(state, shared_db=dev_analysis_db_session)
    detail = get_analysis_detail(saved["analysis_persistence"]["analysis_id"], dev_analysis_db_session)
    assert detail["status"] == "ok"
    description = detail["data"]["gap_items"][0]["description"]
    for text in ("설계 기준:", "현재 구현:", "영향:", "보완 방향:", "검토 후보", "api/pages.py:2-2", "return []"):
        assert text in description
