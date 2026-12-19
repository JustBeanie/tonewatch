"""Alert routing matrix and per-tone-set quiet hours."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from tonewatch.alerts.routing import (
    ROUTE_PHASES,
    effective_matrix,
    legacy_matrix,
    subscribed_phases,
)
from tonewatch.api.deps import _dump, authenticated, config_write, save_config
from tonewatch.config.models import AppConfig, QuietWindow, RoutingConfig, ToneSet
from tonewatch.config.store import replace_config

router = APIRouter(prefix="/api", tags=["routing"])


class QuietHoursUpdate(BaseModel):
    """The quiet hours of one tone set."""

    model_config = ConfigDict(extra="forbid")

    timezone: str | None = None
    quiet_hours: list[QuietWindow] = Field(default_factory=list, max_length=20)


def _view(config: AppConfig) -> dict[str, Any]:
    return {
        "timezone": config.routing.timezone,
        "matrix": None
        if config.routing.matrix is None
        else [_dump(cell) for cell in config.routing.matrix],
        "effective_matrix": [_dump(cell) for cell in effective_matrix(config)],
        "legacy_matrix": [_dump(cell) for cell in legacy_matrix(config)],
        "phases": list(ROUTE_PHASES),
        "tone_sets": [
            {
                "id": item.id,
                "name": item.name,
                "agency_id": item.agency_id,
                "timezone": item.timezone,
                "quiet_hours": [_dump(window) for window in item.quiet_hours],
            }
            for item in config.tone_sets
        ],
        "agencies": [{"id": item.id, "name": item.name} for item in config.agencies],
        "targets": [
            {
                "id": item.id,
                "name": item.name,
                "type": item.type,
                "enabled": item.enabled,
                "phases": subscribed_phases(item),
            }
            for item in config.alert_targets
        ],
    }


async def _save(request: Request, config: AppConfig) -> JSONResponse:
    saved = await save_config(request, config)
    return JSONResponse(_view(saved), headers={"ETag": request.app.state.config_etag})


@router.get("/routing", dependencies=[Depends(authenticated)])
async def get_routing(request: Request) -> JSONResponse:
    """Return the routing matrix, the matrix in effect, and the grid's rows and columns."""
    return JSONResponse(
        _view(request.app.state.config), headers={"ETag": request.app.state.config_etag}
    )


@router.put("/routing", dependencies=[Depends(config_write)])
async def put_routing(request: Request, routing: RoutingConfig) -> JSONResponse:
    """Replace the routing matrix; a null matrix returns to each tone set's target list."""
    try:
        config = replace_config(request.app.state.config, routing=routing.model_dump())
    except ValidationError as exc:
        raise HTTPException(422, str(exc)) from None
    return await _save(request, config)


@router.put("/tonesets/{item_id}/quiet-hours", dependencies=[Depends(config_write)])
async def put_quiet_hours(request: Request, item_id: str, body: QuietHoursUpdate) -> JSONResponse:
    """Replace one tone set's quiet hours and timezone, keeping its place in the list."""
    current: AppConfig = request.app.state.config
    if not any(item.id == item_id for item in current.tone_sets):
        raise HTTPException(404, "not found")
    try:
        tone_sets = [
            ToneSet.model_validate(
                {
                    **item.model_dump(),
                    "timezone": body.timezone,
                    "quiet_hours": [window.model_dump() for window in body.quiet_hours],
                }
            )
            if item.id == item_id
            else item
            for item in current.tone_sets
        ]
        config = replace_config(current, tone_sets=[item.model_dump() for item in tone_sets])
    except ValidationError as exc:
        raise HTTPException(422, str(exc)) from None
    return await _save(request, config)
