"""Admin CRUD for ``/api/v1/admin/fireflies/{deviceId}/segments`` (§9, §7.3)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.orm import Session

from firefly_api.db.repositories import segments as repo
from firefly_api.db.repositories import devices as devices_repo
from firefly_api.db.session import get_db
from firefly_api.schemas.segments import (
    FireflySegmentCreate,
    FireflySegmentOut,
    FireflySegmentUpdate,
)

router = APIRouter(prefix="/fireflies/{device_id}/segments", tags=["admin:segments"])

DbSession = Annotated[Session, Depends(get_db)]


def _refresh_segments(request: Request, db: Session, device_id: int) -> None:
    registry = getattr(request.app.state, "registry", None)
    if registry is not None:
        registry.refresh_segments(devices_repo.get_by_id(db, device_id).name)


@router.get("", response_model=list[FireflySegmentOut])
def list_segments(device_id: int, db: DbSession) -> list:
    return repo.list_for_device(db, device_id)


@router.get("/{segment_id}", response_model=FireflySegmentOut)
def get_segment(device_id: int, segment_id: int, db: DbSession) -> object:
    return repo.get_by_id(db, device_id, segment_id)


@router.post("", response_model=FireflySegmentOut, status_code=status.HTTP_201_CREATED)
def create_segment(device_id: int, data: FireflySegmentCreate, db: DbSession, request: Request) -> object:
    segment = repo.create(db, device_id, data)
    _refresh_segments(request, db, device_id)
    return segment


@router.post(
    "/copy-from/{source_device_id}",
    response_model=list[FireflySegmentOut],
    status_code=status.HTTP_201_CREATED,
)
def copy_segments(device_id: int, source_device_id: int, db: DbSession, request: Request) -> list:
    segments = repo.copy_from_device(db, device_id, source_device_id)
    _refresh_segments(request, db, device_id)
    return segments


@router.put("/{segment_id}", response_model=FireflySegmentOut)
def update_segment(
    device_id: int,
    segment_id: int,
    data: FireflySegmentUpdate,
    db: DbSession,
) -> object:
    return repo.update(db, device_id, segment_id, data)


@router.delete("/{segment_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_segment(device_id: int, segment_id: int, db: DbSession, request: Request) -> None:
    repo.delete(db, device_id, segment_id)
    _refresh_segments(request, db, device_id)
