"""Public integration endpoints for Firefly devices (§8)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from firefly_api.db.repositories.devices import awaiting_segments
from firefly_api.db.session import get_db
from firefly_api.firefly.actors import ActorStatus
from firefly_api.firefly.service import FireflyService
from firefly_api.schemas.public import (
    CommandResponse,
    CommandOptions,
    DeviceStatusResponse,
    LoadSlotsRequest,
    UpdateAllSlotsRequest,
    UpdateFireflySlotsRequest,
    UpdateSubslotRequest,
)

router = APIRouter(prefix="/fireflies", tags=["public:fireflies"])


def get_service(request: Request) -> FireflyService:
    service: FireflyService | None = getattr(request.app.state, "firefly_service", None)
    if service is None:
        # Phase 1 startup mode (no actor runtime) has no service. Tests
        # explicitly install one before exercising these routes.
        from firefly_api.core.errors import FireflyError

        raise FireflyError(
            "Firefly runtime is not initialized.",
            status_code=503,
            error_code="runtime_not_started",
        )
    return service


ServiceDep = Annotated[FireflyService, Depends(get_service)]


@router.post("/{device_name}/slots:update", response_model=CommandResponse)
async def update_firefly_slots(
    device_name: str,
    body: UpdateFireflySlotsRequest,
    service: ServiceDep,
) -> dict:
    return await service.update_slots(
        device_name=device_name,
        slots_in=[s.model_dump() for s in body.slots],
        alt_slots_in=[s.model_dump() for s in body.alt_slots],
        turn_off_rest=body.turn_off_rest,
        timeout_ms=body.timeout_ms,
        client_request_id=body.client_request_id,
    )


@router.post("/{device_name}/slots:update-all", response_model=CommandResponse)
async def update_all_slots(
    device_name: str,
    body: UpdateAllSlotsRequest,
    service: ServiceDep,
) -> dict:
    return await service.update_all_slots(
        device_name=device_name,
        state_name=body.state_name,
        pattern=body.pattern,
        pattern_value=body.pattern_value,
        timeout_ms=body.timeout_ms,
        client_request_id=body.client_request_id,
    )


@router.post("/{device_name}/load-slots", response_model=CommandResponse)
async def load_slots(
    device_name: str,
    body: LoadSlotsRequest,
    service: ServiceDep,
) -> dict:
    return await service.load_slots(
        device_name=device_name,
        segments_in=[s.model_dump() for s in body.segments],
        timeout_ms=body.timeout_ms,
        client_request_id=body.client_request_id,
    )


@router.post("/{device_name}/extend-slots", response_model=CommandResponse)
async def extend_slots(device_name: str, body: LoadSlotsRequest, service: ServiceDep) -> dict:
    return await service.load_slots(
        device_name=device_name, segments_in=[s.model_dump() for s in body.segments],
        extend=True, timeout_ms=body.timeout_ms, client_request_id=body.client_request_id,
    )


@router.post("/{device_name}/release-slots", response_model=CommandResponse)
async def release_slots(device_name: str, service: ServiceDep, body: CommandOptions | None = None) -> dict:
    return await service.release_slots(device_name=device_name, **(body or CommandOptions()).model_dump())


@router.post("/{device_name}/update-subslot", response_model=CommandResponse)
async def update_subslot(device_name: str, body: UpdateSubslotRequest, service: ServiceDep) -> dict:
    return await service.update_subslot(device_name=device_name, **body.model_dump())


@router.get("/{device_name}/status", response_model=DeviceStatusResponse)
def get_device_status(
    device_name: str,
    request: Request,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    if getattr(request.app.state, "firefly_service", None) is None and awaiting_segments(db, device_name):
        return {"deviceName": device_name, "status": ActorStatus.AWAITING_SEGMENTS.value}
    return get_service(request).get_device_status(device_name=device_name)
