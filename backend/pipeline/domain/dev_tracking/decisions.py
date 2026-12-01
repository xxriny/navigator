"""Dev GAP decisions and follow-up orchestration, independent of HTTP routing."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session
from auth.shared_models import User
from .analysis_history import _serialize_dev_gap_item, _serialize_dev_pr_analysis_detail



def _normalize_status_check(result: dict | None) -> dict:
    normalized = {
        "status": "WARN",
        "status_updated": False,
        "state": "",
        "context": "NAVIGATOR Dev Tracking",
        "description": "",
        "error": "",
    }
    if isinstance(result, dict):
        normalized.update(result)
    return normalized


def _normalize_followup(result: dict | None, *, decision_status: str) -> dict:
    normalized = {
        "status": "WARN",
        "artifact": {},
        "rag_metadata": {"stored": False, "write_enabled": False},
        "code_chunk_upsert": {"write_enabled": False, "code_chunks_upserted": False, "stored_count": 0},
        "doc_sync": {},
        "pr_comment": {},
    }
    if isinstance(result, dict):
        normalized.update(result)
    if not isinstance(normalized.get("rag_metadata"), dict):
        normalized["rag_metadata"] = {"stored": False, "write_enabled": False}
    if not isinstance(normalized.get("code_chunk_upsert"), dict):
        normalized["code_chunk_upsert"] = {"write_enabled": False, "code_chunks_upserted": False, "stored_count": 0}
    normalized["doc_sync"] = {
        "synced": False,
        "action": "unknown",
        "message": "",
        "updater": "doc_updater",
        "decision_status": decision_status,
        **(normalized.get("doc_sync") if isinstance(normalized.get("doc_sync"), dict) else {}),
    }
    normalized["pr_comment"] = {
        "status": "WARN",
        "comment_created": False,
        "error": "",
        **(normalized.get("pr_comment") if isinstance(normalized.get("pr_comment"), dict) else {}),
    }
    return normalized


def _parse_json_object(value: str | dict | None) -> dict:
    # author: xxrin
    # 기존 PATCH와 신규 전용 endpoint가 같은 result payload 형식을 쓰도록 안전하게 dict로 맞춘다.
    if isinstance(value, dict):
        return value
    if not value:
        return {}
    try:
        parsed = json.loads(value)
        return parsed if isinstance(parsed, dict) else {"raw_result": value}
    except Exception:
        return {"raw_result": value}


def _can_review_dev_gap(current_user: Optional[User]) -> tuple[bool, str]:
    # author: xxrin
    # Dev GAP 승인은 PM 의사결정이므로 전용 endpoint와 기존 PATCH 모두 같은 권한 기준을 적용한다.
    if not current_user:
        return False, "Authentication required for Dev GAP approval"
    if getattr(current_user, "role", "") not in {"pm", "admin"}:
        return False, "PM or admin role required for Dev GAP approval"
    if not getattr(current_user, "team_id", None):
        return False, "Reviewer must belong to a team"
    return True, ""


def _dev_gap_task_owned(task_id: str, current_user: User) -> bool:
    from pipeline.domain.agile.task_coordinator import get_task

    task = get_task(task_id)
    return bool(task and task.get("team_id") == current_user.team_id)


def _dev_gap_item_owned(shared_db: Session, gap_item_id: str, current_user: User) -> bool:
    from auth.shared_models import DevGapItem, DevPrAnalysis

    gap = shared_db.query(DevGapItem).filter(DevGapItem.id == gap_item_id).first()
    if not gap:
        return False
    analysis = shared_db.query(DevPrAnalysis).filter(DevPrAnalysis.id == gap.analysis_id).first()
    if not analysis or analysis.team_id != current_user.team_id:
        return False
    return not analysis.task_id or _dev_gap_task_owned(analysis.task_id, current_user)


def _create_sa_review_task(
    source_task: dict,
    reviewed_by: str,
    result_payload: dict | None = None,
) -> dict:
    # author: xxrin
    # PM이 비의도 변경으로 거절한 GAP은 개발자 수정 전에 SA가 설계/스펙 영향도를 재검토할 수 있도록 별도 task로 분리한다.
    from pipeline.domain.agile.task_coordinator import create_task

    payload = source_task.get("payload", {}) if isinstance(source_task.get("payload"), dict) else {}
    result_payload = dict(result_payload or {})
    pr_context = payload.get("pr_context", {}) if isinstance(payload.get("pr_context"), dict) else {}
    rejected_gaps = result_payload.get("rejected_gaps")
    if not isinstance(rejected_gaps, list) or not rejected_gaps:
        rejected_gaps = payload.get("gap_report", []) if isinstance(payload.get("gap_report"), list) else []

    reason = str(result_payload.get("reason") or result_payload.get("message") or "").strip()
    pr_number = pr_context.get("pr_number") or source_task.get("pr_number") or ""
    review_task = create_task(
        task_type="sa_re_review",
        title=f"PR #{pr_number} SA GAP 재검토",
        description=reason or "PM rejected a Dev Tracking GAP and requested SA review.",
        area="sa",
        payload={
            "source": "dev_tracking_pm_rejection",
            "parent_task_id": source_task.get("id") or "",
            "approval_status": "REJECTED_UNINTENTIONAL_CHANGE",
            "requested_by": reviewed_by,
            "requested_reason": reason,
            "pr_context": pr_context,
            "pm_report": payload.get("pm_report") or {},
            "gap_report": rejected_gaps,
            "original_gap_report": payload.get("gap_report") or [],
            "intent_classification": payload.get("intent_classification") or [],
            "milestone_status": payload.get("milestone_status") or {},
            "source_dir": payload.get("source_dir") or "",
            "spec_outdated": bool(payload.get("spec_outdated")),
            "approved_spec_version_lock": str(result_payload.get("approved_spec_version_lock") or ""),
            "result": result_payload,
        },
        created_by=reviewed_by,
        team_id=str(source_task.get("team_id") or payload.get("team_id") or ""),
        status="unassigned",
        pr_number=pr_number,
        analysis_id=str(result_payload.get("analysis_id") or source_task.get("analysis_id") or ""),
    )
    return {
        "created": True,
        "task": review_task,
        "task_id": review_task.get("id"),
        "status": review_task.get("status"),
        "task_type": review_task.get("task_type"),
    }


def _run_dev_gap_decision(
    task_id: str,
    decision_status: str,
    reviewed_by: str,
    result_payload: dict | None = None,
) -> dict:
    # author: xxrin
    # Dev GAP 승인/거절의 상태 변경, status check, 후속 doc/RAG/PR 처리를 한 곳에서 수행한다.
    import json as _json
    from pipeline.domain.agile.task_coordinator import (
        get_task,
        update_task_status,
        execute_approved_task,
        init_tasks_db,
    )

    init_tasks_db()
    existing_task = get_task(task_id)
    if not existing_task:
        return {"status": "error", "error": "Task not found"}
    if existing_task.get("task_type") != "dev_gap_approval":
        return {"status": "error", "error": "Task is not a Dev GAP approval task"}

    payload = existing_task.get("payload", {}) if isinstance(existing_task.get("payload"), dict) else {}
    result_payload = dict(result_payload or {})

    if decision_status == "APPROVED_INTENTIONAL_CHANGE":
        seed_result = {
            "approval_status": "APPROVED_INTENTIONAL_CHANGE",
            **result_payload,
        }
        task = update_task_status(
            task_id,
            "in_progress",
            reviewed_by,
            _json.dumps(seed_result, ensure_ascii=False),
        )
        if not task:
            return {"status": "error", "error": "Task not found"}
        exec_result = execute_approved_task(task)
        try:
            exec_payload = _json.loads(exec_result)
        except Exception:
            exec_payload = {"raw_result": exec_result}
        exec_payload = {**seed_result, **exec_payload}
        try:
            from pipeline.domain.dev_tracking.nodes import update_pr_status_check

            status_check = update_pr_status_check(
                {"pr_context": task.get("payload", {}).get("pr_context", {})},
                "success",
                "PM approved the intentional implementation change.",
            )
        except Exception as status_error:
            status_check = {
                "status": "WARN",
                "status_updated": False,
                "error": str(status_error) or type(status_error).__name__,
            }
        status_check = _normalize_status_check(status_check)
        try:
            from pipeline.domain.dev_tracking.nodes import run_dev_gap_decision_followup

            followup = run_dev_gap_decision_followup(
                task,
                "APPROVED_INTENTIONAL_CHANGE",
                reviewed_by,
                exec_payload,
            )
        except Exception as followup_error:
            followup = {
                "status": "WARN",
                "error": str(followup_error) or type(followup_error).__name__,
            }
        followup = _normalize_followup(
            followup,
            decision_status="APPROVED_INTENTIONAL_CHANGE",
        )
        exec_payload["status_check"] = status_check
        exec_payload["followup"] = followup
        updated = update_task_status(
            task_id,
            "completed",
            reviewed_by=reviewed_by,
            result=_json.dumps(exec_payload, ensure_ascii=False),
        )
        return {"status": "ok", "data": updated or task}

    if decision_status == "REJECTED_UNINTENTIONAL_CHANGE":
        reject_payload = {
            "message": "Dev Tracking GAP report rejected by PM.",
            "approval_status": "REJECTED_UNINTENTIONAL_CHANGE",
            "pr_context": payload.get("pr_context", {}),
            "recommended_actions": ["REQUEST_FIX"],
            **result_payload,
        }
        task = update_task_status(
            task_id,
            "rejected",
            reviewed_by,
            _json.dumps(reject_payload, ensure_ascii=False),
        )
        if not task:
            return {"status": "error", "error": "Task not found"}
        try:
            from pipeline.domain.dev_tracking.nodes import update_pr_status_check

            status_check = update_pr_status_check(
                {"pr_context": payload.get("pr_context", {})},
                "failure",
                "PM rejected the implementation change.",
            )
        except Exception as status_error:
            status_check = {
                "status": "WARN",
                "status_updated": False,
                "error": str(status_error) or type(status_error).__name__,
            }
        status_check = _normalize_status_check(status_check)
        try:
            from pipeline.domain.dev_tracking.nodes import run_dev_gap_decision_followup

            followup = run_dev_gap_decision_followup(
                task,
                "REJECTED_UNINTENTIONAL_CHANGE",
                reviewed_by,
                reject_payload,
            )
        except Exception as followup_error:
            followup = {
                "status": "WARN",
                "error": str(followup_error) or type(followup_error).__name__,
            }
        followup = _normalize_followup(
            followup,
            decision_status="REJECTED_UNINTENTIONAL_CHANGE",
        )
        try:
            sa_review_task = _create_sa_review_task(task, reviewed_by, reject_payload)
        except Exception as sa_review_error:
            sa_review_task = {
                "created": False,
                "error": str(sa_review_error) or type(sa_review_error).__name__,
            }
        reject_payload["status_check"] = status_check
        reject_payload["followup"] = followup
        reject_payload["sa_review_task"] = sa_review_task
        updated = update_task_status(
            task_id,
            "rejected",
            reviewed_by=reviewed_by,
            result=_json.dumps(reject_payload, ensure_ascii=False),
        )
        return {"status": "ok", "data": updated or task}

    return {"status": "error", "error": "Unsupported Dev GAP decision"}


def _aggregate_gap_decision_status(gap_items: list) -> str:
    statuses = {str(getattr(gap, "approval_status", "") or "") for gap in gap_items}
    if "REJECTED_UNINTENTIONAL_CHANGE" in statuses:
        return "REJECTED_UNINTENTIONAL_CHANGE"
    if gap_items and statuses <= {"APPROVED_INTENTIONAL_CHANGE"}:
        return "APPROVED_INTENTIONAL_CHANGE"
    return "PENDING_PM_APPROVAL"


def _update_dev_gap_item_decision(
    shared_db: Session,
    gap_item_id: str,
    decision_status: str,
    reviewed_by: str,
    reason: str = "",
) -> dict:
    from auth.shared_models import DevGapItem, DevPrAnalysis, ensure_dev_tracking_schema

    ensure_dev_tracking_schema(shared_db)
    gap = shared_db.query(DevGapItem).filter(DevGapItem.id == gap_item_id).first()
    if not gap:
        return {"status": "error", "error": "Dev GAP item not found"}

    # author: xxrin
    # GAP 항목별 PM 판단을 저장하고 같은 analysis의 전체 승인 상태를 항목 상태에서 재계산한다.
    gap.approval_status = decision_status
    gap.approved_by = reviewed_by
    gap.approved_at = datetime.utcnow().isoformat()
    if reason:
        prefix = f"[PM decision reason] {reason}"
        gap.description = f"{gap.description}\n\n{prefix}" if gap.description else prefix

    analysis = shared_db.query(DevPrAnalysis).filter(DevPrAnalysis.id == gap.analysis_id).first()
    aggregate_status = ""
    task_decision: dict = {}
    if analysis:
        gap_items = list(analysis.gap_items or [])
        aggregate_status = _aggregate_gap_decision_status(gap_items)
        analysis.approval_status = aggregate_status
        analysis.gap_count = len(gap_items)
        analysis.has_high_gap = any(str(getattr(item, "severity", "")).upper() == "HIGH" for item in gap_items)
        if hasattr(analysis, "updated_at"):
            analysis.updated_at = datetime.utcnow()
    shared_db.commit()

    if analysis and getattr(analysis, "task_id", "") and aggregate_status in {
        "APPROVED_INTENTIONAL_CHANGE",
        "REJECTED_UNINTENTIONAL_CHANGE",
    }:
        gap_items = list(analysis.gap_items or [])
        approved_gaps = [
            _serialize_dev_gap_item(item)
            for item in gap_items
            if str(getattr(item, "approval_status", "")) == "APPROVED_INTENTIONAL_CHANGE"
        ]
        rejected_gaps = [
            _serialize_dev_gap_item(item)
            for item in gap_items
            if str(getattr(item, "approval_status", "")) == "REJECTED_UNINTENTIONAL_CHANGE"
        ]
        # author: xxrin
        # 모든 GAP 항목 판단이 끝난 경우에만 task 단위 후속 처리(doc_updater/status/comment)로 승격한다.
        task_decision = _run_dev_gap_decision(
            str(getattr(analysis, "task_id", "")),
            aggregate_status,
            reviewed_by,
            {
                "reason": reason,
                "approved_gaps": approved_gaps,
                "rejected_gaps": rejected_gaps,
                "analysis_id": getattr(analysis, "id", ""),
                "approval_status": aggregate_status,
            },
        )

    return {
        "status": "ok",
        "data": {
            "gap_item": _serialize_dev_gap_item(gap),
            "analysis": _serialize_dev_pr_analysis_detail(analysis) if analysis else {},
            "analysis_approval_status": getattr(analysis, "approval_status", "") if analysis else "",
            "task_decision": task_decision,
        },
    }
