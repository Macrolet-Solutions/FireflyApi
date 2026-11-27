"""Public integration API request/response schemas (§8)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from firefly_api.schemas.common import UtcDateTime
from firefly_api.schemas.slots import EXTERNAL_SLOT_ID_PATTERN


class UpdateSlotIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    external_slot_id: str = Field(alias="externalSlotId", pattern=EXTERNAL_SLOT_ID_PATTERN)
    state_name: str = Field(alias="stateName", min_length=1)
    pattern: str = "full"
    pattern_value: int = Field(default=0, alias="patternValue", ge=0)


class CommandOptions(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    client_request_id: str | None = Field(default=None, alias="clientRequestId")
    timeout_ms: int | None = Field(default=None, alias="timeoutMs", ge=1)


class UpdateFireflySlotsRequest(CommandOptions):
    slots: list[UpdateSlotIn] = Field(default_factory=list)
    alt_slots: list[UpdateSlotIn] = Field(default_factory=list, alias="altSlots")
    turn_off_rest: bool = Field(default=False, alias="turnOffRest")


class SubslotIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    bottom_external_slot_id: str = Field(alias="bottomExternalSlotId", pattern=EXTERNAL_SLOT_ID_PATTERN)
    background_rgb: str = Field(alias="backgroundRgb", pattern=r"^0x[0-9A-Fa-f]{6}$")
    subslot_rgb: str = Field(alias="subslotRgb", pattern=r"^0x[0-9A-Fa-f]{6}$")
    bottom_init: int = Field(alias="bottomInit", ge=0)
    bottom_num_leds: int = Field(alias="bottomNumLeds", ge=0)
    top_init: int = Field(alias="topInit", ge=0)
    top_num_leds: int = Field(alias="topNumLeds", ge=0)


class UpdateSubslotRequest(CommandOptions):
    slot: SubslotIn
    alt_slot: UpdateSlotIn | None = Field(default=None, alias="altSlot")


class UpdateAllSlotsRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    state_name: str = Field(alias="stateName", min_length=1)
    pattern: str = "full"
    pattern_value: int = Field(default=0, alias="patternValue", ge=0)
    client_request_id: str | None = Field(default=None, alias="clientRequestId")
    timeout_ms: int | None = Field(default=None, alias="timeoutMs", ge=1)


class LoadSlotIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    external_slot_id: str = Field(alias="externalSlotId", pattern=EXTERNAL_SLOT_ID_PATTERN)
    num_leds: int = Field(alias="numLeds", ge=1)


class LoadSlotsSegmentIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    channel_num: int = Field(alias="channelNum", ge=1)
    segment_num_in_channel: int = Field(alias="segmentNumInChannel", ge=1)
    slots: list[LoadSlotIn] = Field(default_factory=list)
    alt_slots: list[LoadSlotIn] = Field(default_factory=list, alias="altSlots")


class LoadSlotsRequest(CommandOptions):
    model_config = ConfigDict(populate_by_name=True)

    segments: list[LoadSlotsSegmentIn] = Field(min_length=1)


class CommandResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    device_name: str = Field(alias="deviceName")
    status: str
    event_id: str = Field(alias="eventId")
    current_task_id: str | None = Field(default=None, alias="currentTaskId")
    client_request_id: str | None = Field(default=None, alias="clientRequestId")


class KeepaliveSnapshot(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    free_memory: int | None = Field(alias="freeMemory")
    batt_v: float | None = Field(alias="battV")
    batt_soc: float | None = Field(alias="battSoc")
    batt_wh: float | None = Field(alias="battWh")
    reported_task_id: str | None = Field(alias="reportedTaskId")


class DeviceStatusResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    device_name: str = Field(alias="deviceName")
    status: str
    firmware_version: str | None = Field(default=None, alias="firmwareVersion")
    mac_address: str | None = Field(default=None, alias="macAddress")
    registered_at: UtcDateTime | None = Field(default=None, alias="registeredAt")
    last_keepalive_at: UtcDateTime | None = Field(default=None, alias="lastKeepaliveAt")
    telemetry: KeepaliveSnapshot | None = None
    current_task_id: str | None = Field(default=None, alias="currentTaskId")
