from pydantic import Field
from typing import Literal

from backend.app.schemas.workflow import MatchResult


class MatchResponse(MatchResult):
    input_type: Literal['profile', 'cv'] = 'profile'
    input_id: str | None = None
    result_id: str
    profile_content_hash: str
    job_content_hash: str
    evidence_coverage: float = Field(ge=0, le=1)
    core_coverage: float | None = Field(default=None, ge=0, le=1)
    applied_weights: dict[str, float]
    as_of: str
