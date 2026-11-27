"""Build layout commands without changing either layout's wire indices."""

from dataclasses import dataclass

from firefly_api.firefly.protocol.payloads import InitSlotsSlot, SegmentOut


@dataclass(frozen=True)
class SlotLayouts:
    main: tuple[InitSlotsSlot, ...]
    alt: tuple[InitSlotsSlot, ...]

    def explicit(self) -> dict:
        body = {"slots": [s.model_dump(by_alias=True) for s in self.main]}
        if self.alt:
            body["alt-slots"] = [s.model_dump(by_alias=True) for s in self.alt]
        return body

    def compact(self, segments: tuple[SegmentOut, ...]) -> dict | None:
        ordered = sorted(segments, key=lambda s: (s.channel, s.ch_segm))
        prev_channel, prev_segment = 1, 0
        for seg in ordered:
            if seg.channel == prev_channel + 1 and prev_segment:
                prev_channel, prev_segment = seg.channel, 0
            if seg.channel != prev_channel or seg.ch_segm != prev_segment + 1:
                return None
            prev_segment = seg.ch_segm
        if not self.main:
            return None
        body = {}
        for key, layout in (("slots", self.main), ("alt-slots", self.alt)):
            if not layout:
                continue
            idx, pos, used = 0, 1, 0
            lengths = []
            for i, slot in enumerate(layout, 1):
                if idx >= len(ordered):
                    return None
                seg = ordered[idx]
                if (slot.channel, slot.ch_segm, slot.pos_in_segm, slot.slot_inx) != (
                    seg.channel, seg.ch_segm, pos, i
                ) or not 1 <= slot.num_leds <= 255:
                    return None
                capacity = abs(seg.last_led_inx - seg.first_led_inx) + 1
                used += slot.num_leds
                if used > capacity:
                    return None
                pos += 1
                if used == capacity:
                    idx, pos, used = idx + 1, 1, 0
                lengths.append(slot.num_leds)
            if used:
                return None
            body[key] = lengths
        return body
