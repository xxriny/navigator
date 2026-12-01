"""Decision services preserve the existing approval and partial-failure contract."""

import json


def test_approval_keeps_completed_task_when_external_followup_fails(monkeypatch):
    from pipeline.domain.dev_tracking import decisions, nodes
    from pipeline.domain.agile import task_coordinator

    task = {
        "id": "approval-task", "task_type": "dev_gap_approval", "team_id": "team-1",
        "payload": {"pr_context": {"owner": "org", "repo": "app", "head_sha": "abc123"}},
    }
    transitions = []

    def update(task_id, status, reviewed_by="", result=""):
        assert task_id == "approval-task"
        transitions.append(status)
        return {**task, "status": status, "reviewed_by": reviewed_by, "result": result}

    def unavailable(*args, **kwargs):
        raise RuntimeError("external service unavailable")

    monkeypatch.setattr(task_coordinator, "init_tasks_db", lambda: None)
    monkeypatch.setattr(task_coordinator, "get_task", lambda task_id: task)
    monkeypatch.setattr(task_coordinator, "update_task_status", update)
    monkeypatch.setattr(task_coordinator, "execute_approved_task", lambda task: "{}")
    monkeypatch.setattr(nodes, "update_pr_status_check", unavailable)
    monkeypatch.setattr(nodes, "run_dev_gap_decision_followup", unavailable)

    result = decisions._run_dev_gap_decision(
        "approval-task", "APPROVED_INTENTIONAL_CHANGE", "pm-1", {"reason": "reviewed"},
    )

    assert transitions == ["in_progress", "completed"]
    assert result["status"] == "ok"
    assert result["data"]["status"] == "completed"
    assert result["data"]["reviewed_by"] == "pm-1"
    stored = json.loads(result["data"]["result"])
    assert stored["reason"] == "reviewed"
    assert stored["approval_status"] == "APPROVED_INTENTIONAL_CHANGE"
    assert stored["status_check"]["status_updated"] is False
    assert stored["status_check"]["status"] == "WARN"
    assert stored["followup"]["status"] == "WARN"
    assert stored["followup"]["rag_metadata"]["write_enabled"] is False


def test_missing_decision_task_does_not_write_or_publish(monkeypatch):
    from pipeline.domain.dev_tracking import decisions, nodes
    from pipeline.domain.agile import task_coordinator

    def unexpected(*args, **kwargs):
        raise AssertionError("Missing task must not cause a write")

    monkeypatch.setattr(task_coordinator, "init_tasks_db", lambda: None)
    monkeypatch.setattr(task_coordinator, "get_task", lambda task_id: None)
    monkeypatch.setattr(task_coordinator, "update_task_status", unexpected)
    monkeypatch.setattr(nodes, "update_pr_status_check", unexpected)

    assert decisions._run_dev_gap_decision(
        "missing", "APPROVED_INTENTIONAL_CHANGE", "pm-1",
    ) == {"status": "error", "error": "Task not found"}
