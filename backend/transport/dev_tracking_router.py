"""Dev Tracking HTTP adapters; decision and history work lives in domain services."""

from __future__ import annotations

from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from auth.database import get_shared_db
from auth.deps import get_current_user, get_current_user_optional, _extract_token
from auth.shared_models import User
from observability.logger import get_logger
from pipeline.core.context import active_jwt_token
from pipeline.domain.dev_tracking import analysis_history, decisions, webhook
from transport.access import _require_team
from version import DEFAULT_MODEL

dev_tracking_router = APIRouter()



class DevGapDecisionRequest(BaseModel):
    reason: str = ""
    result: dict = Field(default_factory=dict)


class DevGapSaReviewRequest(BaseModel):
    reason: str = ""
    result: dict = Field(default_factory=dict)


class DevTrackingRequest(BaseModel):
    # author:xxrin
    # PR 기반 Dev Tracking MVP endpoint의 요청 형식.
    trigger: str = "GITHUB_PR_WEBHOOK"
    repository: dict
    pull_request: dict
    actor: dict = Field(default_factory=dict)
    source_dir: Optional[str] = None
    github_token: Optional[str] = None
    auth_token: str = ""
    api_key: str = ""
    model: str = DEFAULT_MODEL
    # author:xxrin
    # None은 api_key 기반 기본 동작을 유지하고, false는 해당 노드 LLM 호출을 명시적으로 끈다.
    use_llm_forensic_profiler: Optional[bool] = None
    use_llm_gap_analyzer: Optional[bool] = None
    use_llm_intent_classifier: Optional[bool] = None
    compress_prompt: bool = False
    notify_pr: bool = False
    team_id: Optional[str] = None
    created_by: str = ""


class DevKnowledgeQueryRequest(BaseModel):
    team_id: str = ""
    owner: str = ""
    repo: str = ""
    branch_name: str = ""
    artifact_type: str = ""
    query: str = ""
    limit: int = Field(default=10, ge=1, le=50)


@dev_tracking_router.post("/api/webhook/github")
async def github_webhook_endpoint(
    request: Request,
    shared_db: Session = Depends(get_shared_db),
):
    """GitHub PR webhook adapter for Dev Tracking."""
    try:
        raw_body = await request.body()
    except Exception as e:
        get_logger().exception("github_webhook_endpoint failed")
        return {"status": "error", "error": str(e), "handled": False}
    return webhook.handle_github_webhook(
        raw_body, request.headers.get("X-GitHub-Event", ""),
        request.headers.get("X-Hub-Signature-256", ""), shared_db,
    )


@dev_tracking_router.post("/api/dev-tracking/pr")
async def dev_tracking_pr_endpoint(
    req: DevTrackingRequest,
    current_user: User = Depends(get_current_user),
    shared_db: Session = Depends(get_shared_db),
    auth_token: str = Depends(_extract_token),
):
    """PR 기반 Dev Tracking MVP 실행"""
    _require_team(current_user, req.team_id or current_user.team_id)
    active_jwt_token.set(auth_token)
    try:
        # author:xxrin
        # 이 endpoint는 분리된 dev_tracking service를 호출하는 어댑터 역할만 함
        from pipeline.domain.dev_tracking import run_dev_tracking_analysis

        github_token = req.github_token
        if not github_token:
            github_token = current_user.github_oauth_token
        #payload
        payload = {
            "trigger": req.trigger,
            "repository": req.repository,
            "pull_request": req.pull_request,
            "actor": req.actor,
            "source_dir": req.source_dir or "",
            "github_oauth_token": github_token or "",
            "api_key": req.api_key,
            "model": req.model or DEFAULT_MODEL,
            "use_llm_forensic_profiler": req.use_llm_forensic_profiler,
            "use_llm_gap_analyzer": req.use_llm_gap_analyzer,
            "use_llm_intent_classifier": req.use_llm_intent_classifier,
            "compress_prompt": req.compress_prompt,
            "notify_pr": req.notify_pr,
            "team_id": current_user.team_id,
            "created_by": current_user.id,
        }
        result = run_dev_tracking_analysis(payload, shared_db=shared_db)
        return {"status": "ok", "data": result}
    except Exception as e:
        get_logger().exception("dev_tracking_pr_endpoint failed")
        return {"status": "error", "error": str(e)}


@dev_tracking_router.post("/api/dev-tracking/knowledge/query")
async def dev_tracking_knowledge_query_endpoint(
    req: DevKnowledgeQueryRequest,
    shared_db: Session = Depends(get_shared_db),
):
    """Dev Tracking 지식 아티팩트를 조회해 PM/SA 프롬프트 컨텍스트로 반환한다."""
    try:
        from pipeline.domain.dev_tracking.knowledge import query_dev_knowledge_artifacts

        result = query_dev_knowledge_artifacts(
            shared_db,
            team_id=req.team_id,
            owner=req.owner,
            repo=req.repo,
            branch_name=req.branch_name,
            artifact_type=req.artifact_type,
            query=req.query,
            limit=req.limit,
        )
        return {"status": "ok", "data": result}
    except Exception as e:
        get_logger().exception("dev_tracking_knowledge_query_endpoint failed")
        return {"status": "error", "error": str(e)}


@dev_tracking_router.get("/api/dev-tracking/analyses")
async def dev_tracking_analyses_endpoint(
    team_id: Optional[str] = None,
    owner: Optional[str] = None,
    repo: Optional[str] = None,
    pr_number: Optional[int] = None,
    limit: int = 20,
    shared_db: Session = Depends(get_shared_db),
):
    """저장된 Dev Tracking PR 분석 이력을 조회한다."""
    return analysis_history.list_analyses(team_id, owner, repo, pr_number, limit, shared_db)


@dev_tracking_router.get("/api/dev-tracking/analyses/{analysis_id}")
async def dev_tracking_analysis_detail_endpoint(
    analysis_id: str,
    shared_db: Session = Depends(get_shared_db),
):
    """저장된 Dev Tracking PR 분석 상세를 조회한다."""
    return analysis_history.get_analysis_detail(analysis_id, shared_db)


@dev_tracking_router.post("/api/dev-tracking/gaps/{gap_item_id}/approve")
async def dev_gap_item_approve_endpoint(
    gap_item_id: str,
    req: DevGapDecisionRequest,
    current_user: Optional[User] = Depends(get_current_user_optional),
    shared_db: Session = Depends(get_shared_db),
):
    """Dev GAP 항목 단위 승인 endpoint."""
    allowed, error = decisions._can_review_dev_gap(current_user)
    if not allowed:
        return {"status": "error", "error": error}
    if not decisions._dev_gap_item_owned(shared_db, gap_item_id, current_user):
        raise HTTPException(status_code=403, detail="현재 팀의 GAP만 검토할 수 있습니다.")
    reviewed_by = str(getattr(current_user, "id", "") or "")
    return decisions._update_dev_gap_item_decision(
        shared_db,
        gap_item_id,
        "APPROVED_INTENTIONAL_CHANGE",
        reviewed_by,
        req.reason,
    )


@dev_tracking_router.post("/api/dev-tracking/gaps/{gap_item_id}/reject")
async def dev_gap_item_reject_endpoint(
    gap_item_id: str,
    req: DevGapDecisionRequest,
    current_user: Optional[User] = Depends(get_current_user_optional),
    shared_db: Session = Depends(get_shared_db),
):
    """Dev GAP 항목 단위 거절 endpoint."""
    allowed, error = decisions._can_review_dev_gap(current_user)
    if not allowed:
        return {"status": "error", "error": error}
    if not decisions._dev_gap_item_owned(shared_db, gap_item_id, current_user):
        raise HTTPException(status_code=403, detail="현재 팀의 GAP만 검토할 수 있습니다.")
    reviewed_by = str(getattr(current_user, "id", "") or "")
    return decisions._update_dev_gap_item_decision(
        shared_db,
        gap_item_id,
        "REJECTED_UNINTENTIONAL_CHANGE",
        reviewed_by,
        req.reason,
    )


@dev_tracking_router.post("/api/dev-tracking/tasks/{task_id}/approve")
async def dev_gap_approve_endpoint(
    task_id: str,
    req: DevGapDecisionRequest,
    current_user: Optional[User] = Depends(get_current_user_optional),
):
    """Dev GAP 승인 전용 endpoint."""
    allowed, error = decisions._can_review_dev_gap(current_user)
    if not allowed:
        return {"status": "error", "error": error}
    if not decisions._dev_gap_task_owned(task_id, current_user):
        raise HTTPException(status_code=403, detail="현재 팀의 Dev GAP 태스크만 검토할 수 있습니다.")
    reviewed_by = str(getattr(current_user, "id", "") or "")
    # author: xxrin
    # 전용 승인 API는 PATCH status 재해석 없이 명시적인 승인 상태를 helper에 전달한다.
    return decisions._run_dev_gap_decision(
        task_id,
        "APPROVED_INTENTIONAL_CHANGE",
        reviewed_by,
        {
            "approval_status": "APPROVED_INTENTIONAL_CHANGE",
            "reason": req.reason,
            **(req.result or {}),
        },
    )


@dev_tracking_router.post("/api/dev-tracking/tasks/{task_id}/reject")
async def dev_gap_reject_endpoint(
    task_id: str,
    req: DevGapDecisionRequest,
    current_user: Optional[User] = Depends(get_current_user_optional),
):
    """Dev GAP 거절 전용 endpoint."""
    allowed, error = decisions._can_review_dev_gap(current_user)
    if not allowed:
        return {"status": "error", "error": error}
    if not decisions._dev_gap_task_owned(task_id, current_user):
        raise HTTPException(status_code=403, detail="현재 팀의 Dev GAP 태스크만 검토할 수 있습니다.")
    reviewed_by = str(getattr(current_user, "id", "") or "")
    # author: xxrin
    # 전용 거절 API는 PM 판단 사유를 명시적으로 후속 처리 payload에 남긴다.
    return decisions._run_dev_gap_decision(
        task_id,
        "REJECTED_UNINTENTIONAL_CHANGE",
        reviewed_by,
        {
            "approval_status": "REJECTED_UNINTENTIONAL_CHANGE",
            "reason": req.reason,
            **(req.result or {}),
        },
    )


@dev_tracking_router.post("/api/dev-tracking/tasks/{task_id}/sa-review")
async def dev_gap_sa_review_request_endpoint(
    task_id: str,
    req: DevGapSaReviewRequest,
    current_user: Optional[User] = Depends(get_current_user_optional),
):
    """Dev GAP SA 재검토 task 생성 endpoint."""
    allowed, error = decisions._can_review_dev_gap(current_user)
    if not allowed:
        return {"status": "error", "error": error}
    if not decisions._dev_gap_task_owned(task_id, current_user):
        raise HTTPException(status_code=403, detail="현재 팀의 Dev GAP 태스크만 검토할 수 있습니다.")
    try:
        from pipeline.domain.agile.task_coordinator import get_task, init_tasks_db

        init_tasks_db()
        task = get_task(task_id)
        if not task:
            return {"status": "error", "error": "Task not found"}
        if task.get("task_type") != "dev_gap_approval":
            return {"status": "error", "error": "Task is not a Dev GAP approval task"}
        reviewed_by = str(getattr(current_user, "id", "") or "")
        # author: xxrin
        # PM이 즉시 거절 처리하지 않고도 SA에게 설계 재검토를 별도로 요청할 수 있도록 명시 endpoint를 둔다.
        result = decisions._create_sa_review_task(
            task,
            reviewed_by,
            {
                "approval_status": "REJECTED_UNINTENTIONAL_CHANGE",
                "reason": req.reason,
                **(req.result or {}),
            },
        )
        return {"status": "ok", "data": result}
    except Exception as e:
        get_logger().exception("dev_gap_sa_review_request_endpoint failed")
        return {"status": "error", "error": str(e)}
