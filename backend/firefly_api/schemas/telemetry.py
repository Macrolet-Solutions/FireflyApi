from pydantic import BaseModel, ConfigDict, Field

from firefly_api.schemas.common import UtcDateTime


class BatteryReading(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    received_at: UtcDateTime = Field(serialization_alias="receivedAt")
    batt_soc: float | None = Field(serialization_alias="battSoc")
    batt_v: float | None = Field(serialization_alias="battV")


class BatteryWindow(BaseModel):
    start_at: UtcDateTime = Field(alias="startAt")
    end_at: UtcDateTime = Field(alias="endAt")
    samples: list[BatteryReading]
