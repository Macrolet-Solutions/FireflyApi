import { api } from "./client";
import type { CommandResponse } from "./types";

interface SlotGeometry {
  externalSlotId: string;
  numLeds: number;
}

interface LayoutRequest extends CommandOptions {
  segments: {
    channelNum: number;
    segmentNumInChannel: number;
    slots?: SlotGeometry[];
    altSlots?: SlotGeometry[];
  }[];
}

interface CommandOptions {
  clientRequestId?: string;
  timeoutMs?: number;
}

export interface SlotLight {
  externalSlotId: string;
  stateName: string;
  pattern: string;
  patternValue: number;
}

interface SlotUpdate extends CommandOptions {
  slots?: SlotLight[];
  altSlots?: SlotLight[];
  turnOffRest?: boolean;
}

interface SubslotUpdate extends CommandOptions {
  slot: {
    bottomExternalSlotId: string;
    backgroundRgb: string;
    subslotRgb: string;
    bottomInit: number;
    bottomNumLeds: number;
    topInit: number;
    topNumLeds: number;
  };
  altSlot?: SlotLight;
}

function command(name: string, operation: string, body: unknown) {
  return api.post<CommandResponse>(
    `/api/v1/public/fireflies/${encodeURIComponent(name)}/${operation}`, body,
  );
}

export const slotControl = {
  load: (name: string, body: LayoutRequest) => command(name, "load-slots", body),
  extend: (name: string, body: LayoutRequest) => command(name, "extend-slots", body),
  release: (name: string) => command(name, "release-slots", {}),
  update: (name: string, body: SlotUpdate) => command(name, "slots:update", body),
  updateSubslot: (name: string, body: SubslotUpdate) => command(name, "update-subslot", body),
};
