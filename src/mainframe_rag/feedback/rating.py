"""The rating contract (ADR-0005): the body, outcome mapping and fixed texts of
`POST /v1/feedback`, where Open WebUI's rating Action posts. The console's
rating routes reuse it. The answer itself is never sent, and no rater identity
is recorded: a caller-asserted user proves nothing on the agent port."""

from __future__ import annotations

from typing import Any

from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from mainframe_rag.feedback.store import (
    COMMENT_MAX_CHARS,
    REQUEST_ID_PATTERN,
    Rating,
    RatingValue,
    Reasons,
)


class UiFeedbackRequest(BaseModel):
    """Console rating of one recorded answer (issue #780). The answer itself
    is never sent: the store attaches the rating to its own record."""

    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(pattern=f"^{REQUEST_ID_PATTERN}$")
    rating: RatingValue
    reasons: Reasons = Field(default_factory=list)
    comment: str = Field(default="", max_length=COMMENT_MAX_CHARS)


FEEDBACK_DISABLED_TEXT = "feedback is not enabled on this deployment"
# (status, code, message) per RateOutcome; "unknown" covers a record still queued
# and one dropped or purged, so its text promises neither.
FEEDBACK_OUTCOMES: dict[str, tuple[int, str | None, str]] = {
    "ok": (201, None, "Rated: {rating}"),
    "unknown": (404, "unknown_answer", "this answer is not recorded, or not yet; it cannot be rated now"),
    "invalid": (422, "invalid_request", "the rating is invalid"),
    "unavailable": (503, "feedback_unavailable", "feedback is temporarily unavailable"),
}


async def rating_response(client: Any, req: UiFeedbackRequest) -> JSONResponse:
    """The JSON rating outcome shared by /ui/feedback and the UI-agnostic
    /v1/feedback: forward to the feedback store, answer with one fixed
    status, code and message per outcome. No rater identity in either."""
    if client is None:
        return JSONResponse(status_code=404, content={
            "code": "feedback_disabled", "message": FEEDBACK_DISABLED_TEXT})
    status, code, message = await rate(client, req)
    if code is None:
        return JSONResponse(status_code=status, content={"status": "recorded"})
    return JSONResponse(status_code=status, content={"code": code, "message": message})


async def rate(client: Any, req: UiFeedbackRequest) -> tuple[int, str | None, str]:
    """Forward one rating; answer the fixed (status, code, message) of its outcome."""
    outcome = await client.rate(Rating(request_id=req.request_id, rating=req.rating,
                                       reasons=list(req.reasons), comment=req.comment))
    status, code, message = FEEDBACK_OUTCOMES[outcome]
    return status, code, message.format(rating=req.rating) if outcome == "ok" else message
