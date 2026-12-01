"""Team guard shared by HTTP routers."""

from fastapi import HTTPException
from auth.shared_models import User


def _require_team(user: User, team_id: str) -> None:
    if not user.team_id or not team_id or user.team_id != team_id:
        raise HTTPException(status_code=403, detail="현재 팀의 데이터만 사용할 수 있습니다.")

