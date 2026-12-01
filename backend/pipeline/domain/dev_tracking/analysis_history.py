"""Dev Tracking analysis history queries and response serialization."""

from __future__ import annotations

import json
from typing import Optional
from sqlalchemy.orm import Session
from observability.logger import get_logger



def _safe_json_loads(value, fallback):
    # author: xxrin
    # Dev Tracking 이력 테이블의 JSON 문자열 필드를 UI 응답용 dict/list로 안전하게 복원한다.
    if value in (None, ""):
        return fallback
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except Exception:
        return fallback


def _serialize_dev_pr_analysis(row) -> dict:
    # author: xxrin
    # webhook과 수동 실행으로 저장된 PR 분석 이력을 DevTrackingTab에서 쓰기 쉬운 형태로 압축한다.
    pm_report = _safe_json_loads(getattr(row, "pm_report", ""), {})
    timeline = _safe_json_loads(getattr(row, "timeline", ""), [])
    gap_items = list(getattr(row, "gap_items", []) or [])
    return {
        "id": getattr(row, "id", ""),
        "project_id": getattr(row, "project_id", ""),
        "team_id": getattr(row, "team_id", ""),
        "owner": getattr(row, "owner", ""),
        "repo": getattr(row, "repo", ""),
        "pr_number": getattr(row, "pr_number", 0),
        "branch_name": getattr(row, "branch_name", ""),
        "base_branch": getattr(row, "base_branch", ""),
        "head_sha": getattr(row, "head_sha", ""),
        "branch_created_at": getattr(row, "branch_created_at", ""),
        "source_dir": getattr(row, "source_dir", ""),
        "spec_snapshot_id": getattr(row, "spec_snapshot_id", ""),
        "spec_outdated": bool(getattr(row, "spec_outdated", False)),
        "approval_status": getattr(row, "approval_status", ""),
        "analysis_status": getattr(row, "analysis_status", ""),
        "task_id": getattr(row, "task_id", ""),
        "gap_count": getattr(row, "gap_count", None) if getattr(row, "gap_count", None) is not None else len(gap_items),
        "has_high_gap": bool(getattr(row, "has_high_gap", False)),
        "high_gap_count": sum(1 for gap in gap_items if str(getattr(gap, "severity", "")).upper() == "HIGH"),
        "pm_report_summary": pm_report.get("summary", "") if isinstance(pm_report, dict) else "",
        "timeline": timeline if isinstance(timeline, list) else [],
        "created_at": getattr(row, "created_at", None).isoformat() if getattr(row, "created_at", None) else "",
        "updated_at": getattr(row, "updated_at", None).isoformat() if getattr(row, "updated_at", None) else "",
    }


def _serialize_dev_pr_analysis_detail(row) -> dict:
    # author: xxrin
    # 분석 상세 화면에서 GAP 항목까지 보여줄 수 있도록 list 응답보다 깊은 payload를 만든다.
    data = _serialize_dev_pr_analysis(row)
    gap_items = list(getattr(row, "gap_items", []) or [])
    data["gap_items"] = [
        {
            "id": getattr(gap, "id", ""),
            "gap_id": getattr(gap, "gap_id", ""),
            "severity": getattr(gap, "severity", ""),
            "type": getattr(gap, "type", ""),
            "spec_target": getattr(gap, "spec_target", ""),
            "implementation_target": getattr(gap, "implementation_target", ""),
            "spec_outdated_related": bool(getattr(gap, "spec_outdated_related", False)),
            "intent": getattr(gap, "intent", ""),
            "confidence": getattr(gap, "confidence", None),
            "recommended_action": getattr(gap, "recommended_action", ""),
            "approval_status": getattr(gap, "approval_status", ""),
            "approved_by": getattr(gap, "approved_by", ""),
            "approved_at": getattr(gap, "approved_at", ""),
            "description": getattr(gap, "description", ""),
            "created_at": getattr(gap, "created_at", None).isoformat() if getattr(gap, "created_at", None) else "",
        }
        for gap in gap_items
    ]
    data["pm_report"] = _safe_json_loads(getattr(row, "pm_report", ""), {})
    return data


def _serialize_dev_gap_item(gap) -> dict:
    return {
        "id": getattr(gap, "id", ""),
        "analysis_id": getattr(gap, "analysis_id", ""),
        "gap_id": getattr(gap, "gap_id", ""),
        "severity": getattr(gap, "severity", ""),
        "type": getattr(gap, "type", ""),
        "spec_target": getattr(gap, "spec_target", ""),
        "implementation_target": getattr(gap, "implementation_target", ""),
        "spec_outdated_related": bool(getattr(gap, "spec_outdated_related", False)),
        "intent": getattr(gap, "intent", ""),
        "confidence": getattr(gap, "confidence", None),
        "recommended_action": getattr(gap, "recommended_action", ""),
        "approval_status": getattr(gap, "approval_status", ""),
        "approved_by": getattr(gap, "approved_by", ""),
        "approved_at": getattr(gap, "approved_at", ""),
        "description": getattr(gap, "description", ""),
        "created_at": getattr(gap, "created_at", None).isoformat() if getattr(gap, "created_at", None) else "",
    }



def list_analyses(
    team_id: Optional[str] = None,
    owner: Optional[str] = None,
    repo: Optional[str] = None,
    pr_number: Optional[int] = None,
    limit: int = 20,
    shared_db: Session = None,
):
    """저장된 Dev Tracking PR 분석 이력을 조회한다."""
    try:
        from auth.shared_models import DevGapItem, DevPrAnalysis, ensure_dev_tracking_schema

        # author: xxrin
        # 운영 UI가 webhook으로 들어온 분석도 볼 수 있도록 shared.db의 분석 이력을 읽는다.
        ensure_dev_tracking_schema(shared_db)
        query = shared_db.query(DevPrAnalysis)
        if team_id:
            query = query.filter(DevPrAnalysis.team_id == team_id)
        if owner:
            query = query.filter(DevPrAnalysis.owner == owner)
        if repo:
            query = query.filter(DevPrAnalysis.repo == repo)
        if pr_number:
            query = query.filter(DevPrAnalysis.pr_number == pr_number)
        safe_limit = max(1, min(int(limit or 20), 100))
        rows = query.order_by(DevPrAnalysis.created_at.desc()).limit(safe_limit).all()
        return {
            "status": "ok",
            "data": [_serialize_dev_pr_analysis(row) for row in rows],
        }
    except Exception as e:
        get_logger().exception("dev_tracking_analyses_endpoint failed")
        return {"status": "error", "error": str(e)}


def get_analysis_detail(
    analysis_id: str,
    shared_db: Session = None,
):
    """저장된 Dev Tracking PR 분석 상세를 조회한다."""
    try:
        from auth.shared_models import DevGapItem, DevPrAnalysis, ensure_dev_tracking_schema

        # author: xxrin
        # 운영 UI에서 저장된 GAP 상세를 다시 열람할 수 있도록 단건 상세 조회를 제공한다.
        ensure_dev_tracking_schema(shared_db)
        row = shared_db.query(DevPrAnalysis).filter(DevPrAnalysis.id == analysis_id).first()
        if not row:
            return {"status": "error", "error": "Dev Tracking analysis not found"}
        return {"status": "ok", "data": _serialize_dev_pr_analysis_detail(row)}
    except Exception as e:
        get_logger().exception("dev_tracking_analysis_detail_endpoint failed")
        return {"status": "error", "error": str(e)}
