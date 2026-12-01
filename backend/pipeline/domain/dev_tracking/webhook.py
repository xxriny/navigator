"""Signed GitHub event validation and Dev Tracking dispatch."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from sqlalchemy.orm import Session
from observability.logger import get_logger



def _verify_github_webhook_signature(
    raw_body: bytes,
    signature_header: str,
    secret: str,
) -> tuple[bool, str]:
    if not secret:
        return False, "webhook secret is not configured"
    if not signature_header:
        return False, "missing X-Hub-Signature-256"
    if not signature_header.startswith("sha256="):
        return False, "invalid X-Hub-Signature-256 format"

    expected = "sha256=" + hmac.new(
        secret.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, signature_header):
        return False, "invalid X-Hub-Signature-256"
    return True, ""


def _normalize_github_pr_webhook(payload: dict) -> dict:
    repository = payload.get("repository") if isinstance(payload.get("repository"), dict) else {}
    pull_request = payload.get("pull_request") if isinstance(payload.get("pull_request"), dict) else {}
    sender = payload.get("sender") if isinstance(payload.get("sender"), dict) else {}
    owner_obj = repository.get("owner") if isinstance(repository.get("owner"), dict) else {}
    head = pull_request.get("head") if isinstance(pull_request.get("head"), dict) else {}
    base = pull_request.get("base") if isinstance(pull_request.get("base"), dict) else {}

    return {
        "trigger": "GITHUB_PR_WEBHOOK",
        "repository": {
            "owner": owner_obj.get("login") or repository.get("owner") or "",
            "repo": repository.get("name") or "",
        },
        "pull_request": {
            "pr_number": pull_request.get("number") or payload.get("number"),
            "branch_name": head.get("ref") or "",
            "base_branch": base.get("ref") or "",
            "head_sha": head.get("sha") or "",
            "created_at": pull_request.get("created_at") or "",
            "title": pull_request.get("title") or "",
            "description": pull_request.get("body") or "",
        },
        "actor": {
            "github_id": sender.get("login") or "",
            "role": "developer",
        },
    }


def _role_is_developer_plus(role: str) -> bool:
    return role in {"pm", "software_engineer", "backend", "frontend", "devops", "developer", "admin"}


def _resolve_github_webhook_actor(normalized: dict, shared_db: Session | None) -> tuple[bool, dict]:
    # author: xxrin
    # GitHub webhook sender를 shared.db 사용자와 매핑해 내부 RBAC 기준으로 developer+ 여부를 검증한다.
    # webhook에는 JWT가 없으므로 GitHub login/id와 가입 사용자 정보를 연결하는 방식으로 권한을 판단한다.
    actor = normalized.get("actor") if isinstance(normalized.get("actor"), dict) else {}
    github_actor = str(actor.get("github_id") or "").strip()
    if not github_actor:
        return False, {"error": "GitHub webhook actor is missing"}
    if shared_db is None or not hasattr(shared_db, "query"):
        return False, {"error": "shared_db is required for GitHub webhook RBAC"}

    try:
        from auth.shared_models import User as SharedUser

        matched_user = None
        for field_name in ("github_login", "github_username", "github_id"):
            field = getattr(SharedUser, field_name)
            matched_user = shared_db.query(SharedUser).filter(field == github_actor).first()
            if matched_user is not None:
                break
        if matched_user is None:
            return False, {
                "error": f"GitHub actor '{github_actor}' is not linked to a NAVIGATOR user",
                "github_actor": github_actor,
            }

        role = str(getattr(matched_user, "role", "") or "")
        if not _role_is_developer_plus(role):
            return False, {
                "error": f"GitHub actor '{github_actor}' does not have developer+ role",
                "github_actor": github_actor,
                "role": role,
            }

        return True, {
            "github_actor": github_actor,
            "user_id": str(getattr(matched_user, "id", "") or ""),
            "team_id": str(getattr(matched_user, "team_id", "") or ""),
            "role": role,
        }
    except Exception as exc:
        return False, {
            "error": f"GitHub webhook RBAC check failed: {str(exc) or type(exc).__name__}",
            "github_actor": github_actor,
        }



def handle_github_webhook(raw_body: bytes, event: str, signature: str, shared_db: Session) -> dict:
    try:
        from pipeline.domain.dev_tracking import run_dev_tracking_analysis

        secret = os.environ.get("NAVIGATOR_GITHUB_WEBHOOK_SECRET", "")

        verified, verification_error = _verify_github_webhook_signature(raw_body, signature, secret)
        if not verified:
            return {
                "status": "error",
                "error": verification_error,
                "handled": False,
                "signature_verified": False,
            }

        try:
            payload = json.loads(raw_body.decode("utf-8") or "{}")
        except Exception:
            return {"status": "error", "error": "Invalid JSON payload", "handled": False}

        if event != "pull_request":
            return {
                "status": "ok",
                "handled": False,
                "reason": f"ignored event: {event or 'unknown'}",
                "signature_verified": bool(secret),
                "signature_warning": verification_error if not secret else "",
            }

        action = str(payload.get("action") or "")
        if action not in {"opened", "synchronize", "reopened"}:
            return {
                "status": "ok",
                "handled": False,
                "reason": f"ignored pull_request action: {action or 'unknown'}",
                "signature_verified": bool(secret),
                "signature_warning": verification_error if not secret else "",
            }

        normalized = _normalize_github_pr_webhook(payload)
        rbac_allowed, actor_meta = _resolve_github_webhook_actor(normalized, shared_db)
        if not rbac_allowed:
            return {
                "status": "error",
                "handled": False,
                "error": actor_meta.get("error", "GitHub webhook actor is not allowed"),
                "github_actor": actor_meta.get("github_actor", ""),
                "role": actor_meta.get("role", ""),
                "signature_verified": bool(secret),
                "signature_warning": verification_error if not secret else "",
            }
        normalized["actor"] = {
            **(normalized.get("actor") if isinstance(normalized.get("actor"), dict) else {}),
            **actor_meta,
        }
        # author: xxrin
        # 무엇: 동일 PR head_sha가 이미 분석된 경우 webhook 재진입을 차단한다.
        # 왜: 중복 분석으로 동일 승인 태스크/코멘트가 반복 생성되는 것을 방지하기 위해서다.
        try:
            from auth.shared_models import DevPrAnalysis

            pr_ctx = normalized.get("pull_request", {}) if isinstance(normalized, dict) else {}
            repo_ctx = normalized.get("repository", {}) if isinstance(normalized, dict) else {}
            head_sha = str(pr_ctx.get("head_sha") or "").strip()
            owner = str(repo_ctx.get("owner") or "").strip()
            repo = str(repo_ctx.get("repo") or "").strip()
            pr_number = int(pr_ctx.get("pr_number") or 0)
            duplicate = None
            if head_sha and owner and repo and pr_number > 0:
                duplicate = (
                    shared_db.query(DevPrAnalysis)
                    .filter(DevPrAnalysis.owner == owner)
                    .filter(DevPrAnalysis.repo == repo)
                    .filter(DevPrAnalysis.pr_number == pr_number)
                    .filter(DevPrAnalysis.head_sha == head_sha)
                    .order_by(DevPrAnalysis.created_at.desc())
                    .first()
                )
            if duplicate is not None:
                return {
                    "status": "ok",
                    "handled": False,
                    "reason": "duplicate head_sha already analyzed",
                    "signature_verified": bool(secret),
                    "signature_warning": verification_error if not secret else "",
                }
        except Exception:
            # duplicate check 실패는 webhook 처리 자체를 막지 않는다.
            pass

        normalized.update(
            {
                "source_dir": "",
                "github_oauth_token": os.environ.get("NAVIGATOR_GITHUB_TOKEN")
                or os.environ.get("GITHUB_TOKEN")
                or "",
                "notify_pr": True,
                "team_id": os.environ.get("NAVIGATOR_DEFAULT_TEAM_ID", "") or actor_meta.get("team_id", ""),
                "created_by": actor_meta.get("user_id", "") or normalized.get("actor", {}).get("github_id", ""),
            }
        )
        result = run_dev_tracking_analysis(normalized, shared_db=shared_db)
        return {
            "status": "ok",
            "handled": True,
            "signature_verified": bool(secret),
            "signature_warning": verification_error if not secret else "",
            "data": result,
        }
    except Exception as e:
        get_logger().exception("github_webhook_endpoint failed")
        return {"status": "error", "error": str(e), "handled": False}
