"""Admin CRUD for ``/api/v1/admin/fireflies`` (§9, §7.2)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from pydantic import AwareDatetime
from sqlalchemy import select
from sqlalchemy.orm import Session

from firefly_api.db.repositories import devices as repo
from firefly_api.db.models import BatterySample
from firefly_api.db.session import get_db
from firefly_api.schemas.devices import (
    FireflyDeviceCreate,
    FireflyDeviceOut,
    FireflyDeviceUpdate,
)
from firefly_api.schemas.telemetry import BatteryWindow

router = APIRouter(prefix="/fireflies", tags=["admin:fireflies"])

DbSession = Annotated[Session, Depends(get_db)]


@router.get("", response_model=list[FireflyDeviceOut])
def list_devices(db: DbSession) -> list:
    return repo.list_all(db)


@router.get("/{device_id}", response_model=FireflyDeviceOut)
def get_device(device_id: int, db: DbSession) -> object:
    return repo.get_by_id(db, device_id)


@router.get("/{device_id}/battery-history", response_model=BatteryWindow)
def battery_history(
    device_id: int,
    db: DbSession,
    hours: Annotated[int, Query(ge=1, le=24)] = 24,
    end_at: Annotated[AwareDatetime | None, Query(alias="endAt")] = None,
) -> dict:
    repo.get_by_id(db, device_id)
    end = end_at.astimezone(timezone.utc) if end_at else datetime.now(timezone.utc)
    start = end - timedelta(hours=hours)
    samples = db.scalars(
        select(BatterySample)
        .where(BatterySample.device_id == device_id, BatterySample.received_at >= start,
               BatterySample.received_at < end)
        .order_by(BatterySample.received_at, BatterySample.id)
    ).all()
    return {"startAt": start, "endAt": end, "samples": samples}


@router.post("", response_model=FireflyDeviceOut, status_code=status.HTTP_201_CREATED)
def create_device(data: FireflyDeviceCreate, db: DbSession) -> object:
    return repo.create(db, data)


@router.put("/{device_id}", response_model=FireflyDeviceOut)
def update_device(device_id: int, data: FireflyDeviceUpdate, db: DbSession) -> object:
    return repo.update(db, device_id, data)


@router.delete("/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_device(device_id: int, db: DbSession) -> None:
    repo.delete(db, device_id)
