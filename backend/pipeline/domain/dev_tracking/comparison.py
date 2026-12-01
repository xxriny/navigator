"""Bounded, untrusted design/source input and reference checks for GAP analysis."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .analysis_rules import _contract_name
from .evidence import implementation_evidence_from_state
from .utils import _as_dict


def build_comparison_context(state: dict[str, Any]) -> dict[str, Any]:
    snapshot = _as_dict(state.get("published_spec_snapshot"))
    contracts = []
    for group in ("api_contracts", "component_contracts"):
        for contract in snapshot.get(group) or []:
            if isinstance(contract, dict) and _contract_name(contract):
                contracts.append({"group": group, "target": _contract_name(contract), "contract": contract})
    # Do not silently cut JSON: omit oversized contracts and report incomplete coverage.
    selected, budget = [], 60000
    for contract in contracts:
        size = len(json.dumps(contract, ensure_ascii=False, default=str))
        if size <= budget:
            selected.append(contract)
            budget -= size
    requirements = _as_dict(snapshot.get("data")).get("requirements_rtm") or []
    selected_requirements = []
    if isinstance(requirements, list):
        for requirement in requirements:
            size = len(json.dumps(requirement, ensure_ascii=False, default=str))
            if isinstance(requirement, dict) and size <= budget:
                selected_requirements.append(requirement)
                budget -= size
    evidence = implementation_evidence_from_state(state)
    files = [f for f in evidence.get("files") or [] if isinstance(f, dict)]
    changed = set(state.get("changed_files") or [])
    files.sort(key=lambda f: str(f.get("file")) not in changed)
    root = Path(str(state.get("source_dir") or "")).resolve()
    snippets, budget = [], 90000
    complete = bool(state.get("source_dir") and files and evidence.get("complete"))
    for item in files:
        relative = str(item.get("file") or "")
        path = (root / relative).resolve()
        try:
            if not path.is_relative_to(root) or path.suffix not in {".py", ".js", ".jsx", ".ts", ".tsx"} or path.stat().st_size > 300000:
                complete = False
                continue
            source = path.read_text(encoding="utf-8")
            lines = source.splitlines()
            # Whole files retain decorators, imports, helpers and module-level behavior.
            if len(source) > budget:
                complete = False
                continue
            snippets.append({"file": relative, "start_line": 1, "end_line": len(lines), "content": source})
            budget -= len(source)
        except (OSError, UnicodeError):
            complete = False
    return {
        "trust_level": "untrusted_data", "contracts": selected, "code": snippets,
        "requirements": selected_requirements,
        "spec_complete": len(selected) == len(contracts) and isinstance(requirements, list)
                         and len(selected_requirements) == len(requirements),
        "source_complete": complete,
        "source_scope": "AST 목록에 포함된 Python/JavaScript/TypeScript 파일. 외부 서비스와 실행 결과는 미검증.",
        "head_sha": evidence.get("head_sha", ""),
    }


def validate_code_references(gap: dict[str, Any], context: dict[str, Any]) -> None:
    refs = gap.get("code_references") or []
    if not isinstance(refs, list) or not refs:
        raise ValueError("GAP requires a code reference")
    sources = {item["file"]: item for item in context["code"]}
    for ref in refs:
        if not isinstance(ref, dict):
            raise ValueError("Invalid code reference")
        source = sources.get(ref.get("file"))
        start, end = ref.get("start_line"), ref.get("end_line")
        if (not source or type(start) is not int or type(end) is not int
                or not 1 <= start <= end <= source["end_line"]):
            raise ValueError("Unknown file or line in code reference")
        actual = "\n".join(source["content"].splitlines()[start - 1:end])
        quote = ref.get("quote")
        if not isinstance(quote, str) or not quote.strip() or quote.strip() != actual.strip():
            raise ValueError("Code reference quote does not match source")


def describe_comparison(gap: dict[str, Any]) -> str:
    parts = [str(gap.get("description") or "")]
    for key, label in (("design_requirement", "설계 기준"), ("actual_implementation", "현재 구현"),
                       ("impact", "영향"), ("recommendation", "보완 방향")):
        if gap.get(key):
            parts.append(f"{label}: {gap[key]}")
    parts.append("검증 상태: 검토 후보 — 코드 참조는 확인했으며 동작 판단은 검토가 필요합니다.")
    for ref in gap.get("code_references") or []:
        parts.append(f"코드 근거: {ref['file']}:{ref['start_line']}-{ref['end_line']}\n{ref['quote']}")
    return "\n\n".join(parts)


def validate_contract_comparisons(
    comparisons: list[dict[str, Any]], context: dict[str, Any], gaps: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    targets = {item["target"] for item in context["contracts"]}
    differences = {str(gap.get("spec_target") or "").lower() for gap in gaps}
    validated, seen = [], set()
    for item in comparisons:
        target = str(item.get("spec_target") or "").strip().lower()
        outcome = item.get("outcome")
        if target not in targets or target in seen:
            raise ValueError("Comparison has an unknown or duplicate spec_target")
        if outcome not in {"MATCHED", "DIFFERENT", "UNVERIFIED"} or not str(item.get("explanation") or "").strip():
            raise ValueError("Comparison outcome or explanation is invalid")
        if outcome == "MATCHED" and target in differences:
            raise ValueError("Comparison contradicts a reported GAP")
        if outcome == "DIFFERENT" and target not in differences:
            raise ValueError("Comparison difference has no GAP explanation")
        if outcome != "UNVERIFIED" or item.get("code_references"):
            validate_code_references(item, context)
        if outcome == "MATCHED" and not (context["source_complete"] and context["spec_complete"]):
            outcome = "UNVERIFIED"
        validated.append({**item, "spec_target": target, "outcome": outcome,
                          "verification_status": "UNVERIFIED" if outcome == "UNVERIFIED" else "REVIEW_REQUIRED"})
        seen.add(target)
    return validated


def unverified_contracts(
    state: dict[str, Any], targets: set[str] | None = None,
    reason: str = "설계·구현 동작 비교를 완료하지 못했습니다. 구현 누락으로 확정할 수 없습니다.",
) -> list[dict[str, Any]]:
    snapshot = _as_dict(state.get("published_spec_snapshot"))
    return [{
        "gap_id": f"UNVERIFIED_{index}", "type": "UNVERIFIED_CONTRACT", "severity": "MED",
        "spec_target": _contract_name(contract), "implementation_target": None,
        "description": f"판단 불가: {reason}\n설계 기준: " + json.dumps(contract, ensure_ascii=False, default=str),
        "verification_status": "UNVERIFIED", "preliminary": True,
    } for index, contract in enumerate([
        c for field in ("api_contracts", "component_contracts") for c in snapshot.get(field) or []
        if isinstance(c, dict) and _contract_name(c) and (targets is None or _contract_name(c) in targets)
    ], 1)]
