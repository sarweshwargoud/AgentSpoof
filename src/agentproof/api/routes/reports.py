# ==========================================================
# FILE: src/agentproof/api/routes/reports.py
# PURPOSE: /reports/{run_id}, /reports/dashboard/summary & human /reviews queue routes
# PART OF FLOW: Step 5 of 6 (feeds dashboard, CLI, MCP server & human calibration loop)
# CALLED BY: Dashboard, MCP server, operators
# CALLS: services/reports.py, db/models.py, security/auth.py
# ==========================================================

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import PlainTextResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agentproof.db.models import JudgeReview, utcnow
from agentproof.db.session import get_db_session
from agentproof.schemas.evals import ReviewSubmitRequest
from agentproof.security.auth import AuthContext, require_role
from agentproof.services.reports import (
    build_dashboard_summary,
    build_run_report,
    render_run_markdown,
)

router = APIRouter(tags=["reports"])


@router.get("/reports/dashboard/summary")
async def dashboard_summary(
    ctx: AuthContext = Depends(require_role("viewer")),
    session: AsyncSession = Depends(get_db_session),
) -> dict:
    # WHAT: Tenant-isolated snapshot powering all Streamlit dashboard views.
    return await build_dashboard_summary(session, ctx.tenant_id)


@router.get("/reports/{run_id}")
async def get_report(
    run_id: str,
    fmt: str = Query(default="json", alias="format", pattern="^(json|markdown)$"),
    ctx: AuthContext = Depends(require_role("viewer")),
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    # WHAT: Returns evaluation report in JSON or Markdown format.
    report = await build_run_report(session, ctx.tenant_id, run_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Report not found.")
    if fmt == "markdown":
        return PlainTextResponse(content=render_run_markdown(report), media_type="text/markdown")
    import json

    return Response(content=json.dumps(report), media_type="application/json")


@router.get("/reviews")
async def list_judge_reviews(
    status_filter: str = Query(default="pending", alias="status", pattern="^(pending|resolved)$"),
    ctx: AuthContext = Depends(require_role("viewer")),
    session: AsyncSession = Depends(get_db_session),
) -> dict:
    # WHAT: Lists judge disagreement cases queued for human review.
    rows = (
        await session.scalars(
            select(JudgeReview)
            .where(JudgeReview.tenant_id == ctx.tenant_id, JudgeReview.status == status_filter)
            .order_by(JudgeReview.created_at.desc())
            .limit(100)
        )
    ).all()
    return {
        "tenant_id": ctx.tenant_id,
        "count": len(rows),
        "items": [
            {
                "id": r.id,
                "run_id": r.run_id,
                "case_id": r.case_id,
                "judge_scores": r.judge_scores_json,
                "human_label": r.human_label,
                "reviewer_note": r.reviewer_note,
                "status": r.status,
            }
            for r in rows
        ],
    }


@router.post("/reviews/{review_id}")
async def resolve_judge_review(
    review_id: str,
    payload: ReviewSubmitRequest,
    ctx: AuthContext = Depends(require_role("operator")),
    session: AsyncSession = Depends(get_db_session),
) -> dict:
    # WHAT: Records a human reviewer's 0/1 label on a judge disagreement item.
    review = await session.scalar(
        select(JudgeReview).where(JudgeReview.tenant_id == ctx.tenant_id, JudgeReview.id == review_id)
    )
    if review is None:
        raise HTTPException(status_code=404, detail="Review item not found.")
    review.human_label = payload.human_label
    review.reviewer_note = payload.reviewer_note
    review.status = "resolved"
    review.resolved_at = utcnow()
    await session.commit()
    return {"id": review.id, "status": review.status, "human_label": review.human_label}
