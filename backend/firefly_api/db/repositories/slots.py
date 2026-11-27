"""Repository for ``firefly_slots`` (§7.4).

Key business rules enforced here:

- ``slot_index`` is **server-assigned** per device and layout. Clients must not send it
    (the schema does not include the field on Create/Update, so this is also
    blocked at the API edge). It is compacted after deletes so firmware always
    receives a gap-free 1-based sequence across the whole controller/device.
- ``segment_id`` and ``segment_position`` are immutable on PUT.
- Mutable PUT fields are ``external_slot_id``, ``label``, ``num_leds``. A
    ``num_leds`` change re-checks the segment capacity rule.
- ``segment_position`` is the slot's relative position within the segment, not
    a starting LED index. Slots in a segment are physically adjacent, so the total
    configured slot LED count must fit inside the segment and positions must be
    unique within each layout of the segment.
"""

from __future__ import annotations

from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from firefly_api.core.errors import ConflictError, NotFoundError, ValidationFailedError
from firefly_api.db.models import (
    SEGMENT_MODE_DYNAMIC,
    FireflySegment,
    FireflySlot,
)
from firefly_api.db.repositories import devices as devices_repo
from firefly_api.schemas.slots import (
    FireflySlotCreate,
    FireflySlotImportRow,
    FireflySlotUpdate,
    SlotLayout,
)


def list_for_device(
    db: Session, device_id: int, layout: SlotLayout | None = None
) -> list[FireflySlot]:
    devices_repo.get_by_id(db, device_id)
    query = select(FireflySlot).where(FireflySlot.device_id == device_id)
    if layout is not None:
        query = query.where(FireflySlot.layout == layout)
    return list(db.scalars(query.order_by(FireflySlot.layout.desc(), FireflySlot.slot_index)))


def get_by_id(db: Session, device_id: int, slot_id: int) -> FireflySlot:
    slot = db.get(FireflySlot, slot_id)
    if slot is None or slot.device_id != device_id:
        raise NotFoundError(
            f"Slot {slot_id} not found for device {device_id}.",
            error_code="slot_not_found",
        )
    return slot


def _next_slot_index(db: Session, device_id: int, layout: str) -> int:
    current_max = db.scalar(
        select(FireflySlot.slot_index)
        .where(FireflySlot.device_id == device_id, FireflySlot.layout == layout)
        .order_by(FireflySlot.slot_index.desc())
        .limit(1)
    )
    return (current_max or 0) + 1


def _compact_slot_indexes(db: Session, device_id: int, layout: str) -> None:
    slots = list(
        db.scalars(
            select(FireflySlot)
            .where(FireflySlot.device_id == device_id, FireflySlot.layout == layout)
            .order_by(FireflySlot.slot_index, FireflySlot.id)
        )
    )
    if all(slot.slot_index == index for index, slot in enumerate(slots, start=1)):
        return

    temp_index = max(slot.slot_index for slot in slots) + len(slots) + 1
    for offset, slot in enumerate(slots):
        slot.slot_index = temp_index + offset
    db.flush()

    for index, slot in enumerate(slots, start=1):
        slot.slot_index = index


def _segment_for_device(db: Session, device_id: int, segment_id: int) -> FireflySegment:
    segment = db.get(FireflySegment, segment_id)
    if segment is None or segment.device_id != device_id:
        raise ValidationFailedError(
            f"Segment {segment_id} does not belong to device {device_id}.",
            error_code="invalid_segment_id",
        )
    return segment


def _ensure_static_segment(segment: FireflySegment) -> None:
    if segment.mode == SEGMENT_MODE_DYNAMIC:
        raise ValidationFailedError(
            (
                f"Segment {segment.id} is dynamic. Load its slots through the "
                "public load-slots endpoint."
            ),
            error_code="dynamic_segment_slots_not_allowed",
        )


def _check_position_and_capacity(
    *,
    segment: FireflySegment,
    segment_position: int,
    num_leds: int,
    siblings: list[FireflySlot],
    exclude_slot_id: int | None = None,
) -> None:
    total_leds = num_leds
    for sibling in siblings:
        if exclude_slot_id is not None and sibling.id == exclude_slot_id:
            continue
        if sibling.segment_position == segment_position:
            raise ValidationFailedError(
                (
                    f"Slot position {segment_position} is already used by "
                    f"slot {sibling.id}."
                ),
                error_code="slot_position_conflict",
                details={"conflicting_slot_id": sibling.id},
            )
        total_leds += sibling.num_leds

    if total_leds > segment.led_count:
        raise ValidationFailedError(
            (
                f"Total slot LEDs ({total_leds}) exceeds segment capacity "
                f"of {segment.led_count} LEDs."
            ),
            error_code="slot_out_of_segment",
        )


def create(db: Session, device_id: int, data: FireflySlotCreate) -> FireflySlot:
    devices_repo.get_by_id(db, device_id)
    segment = _segment_for_device(db, device_id, data.segment_id)
    _ensure_static_segment(segment)
    _check_position_and_capacity(
        segment=segment,
        segment_position=data.segment_position,
        num_leds=data.num_leds,
        siblings=[s for s in segment.slots if s.layout == data.layout],
    )
    slot = FireflySlot(
        device_id=device_id,
        segment_id=data.segment_id,
        layout=data.layout,
        slot_index=_next_slot_index(db, device_id, data.layout),
        external_slot_id=data.external_slot_id,
        label=data.label,
        segment_position=data.segment_position,
        num_leds=data.num_leds,
    )
    db.add(slot)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ConflictError(
            f"external_slot_id '{data.external_slot_id}' already in use on device "
            f"{device_id}.",
            error_code="external_slot_id_conflict",
        ) from exc
    db.refresh(slot)
    return slot


def replace_for_device(
    db: Session,
    device_id: int,
    rows: list[FireflySlotImportRow],
) -> list[FireflySlot]:
    devices_repo.get_by_id(db, device_id)
    segments = list(
        db.scalars(
            select(FireflySegment).where(FireflySegment.device_id == device_id)
        )
    )
    segment_by_key = {
        (segment.channel_num, segment.segment_num_in_channel): segment
        for segment in segments
    }
    import_errors: list[dict[str, object]] = []
    external_slot_rows: dict[tuple[str, str], int] = {}
    segment_position_rows: dict[tuple[int, str, int], int] = {}
    led_totals: defaultdict[tuple[int, str], int] = defaultdict(int)
    segment_by_row: list[FireflySegment | None] = []

    for index, row in enumerate(rows, start=1):
        external_key = (row.layout, row.external_slot_id)
        external_seen_at = external_slot_rows.get(external_key)
        if external_seen_at is not None:
            import_errors.append(
                {
                    "row": index,
                    "field": "external_slot_id",
                    "message": (
                        f"Duplicate external_slot_id also used on row "
                        f"{external_seen_at}."
                    ),
                }
            )
        else:
            external_slot_rows[external_key] = index

        segment = segment_by_key.get((row.channel_num, row.segment_num_in_channel))
        segment_by_row.append(segment)
        if segment is None:
            import_errors.append(
                {
                    "row": index,
                    "field": "channel_num,segment_num_in_channel",
                    "message": (
                        f"Segment ch {row.channel_num} / seg "
                        f"{row.segment_num_in_channel} does not exist."
                    ),
                }
            )
            continue
        if segment.mode == SEGMENT_MODE_DYNAMIC:
            import_errors.append(
                {
                    "row": index,
                    "field": "channel_num,segment_num_in_channel",
                    "message": (
                        f"Segment ch {row.channel_num} / seg "
                        f"{row.segment_num_in_channel} is dynamic."
                    ),
                }
            )
            continue

        position_key = (segment.id, row.layout, row.segment_position)
        position_seen_at = segment_position_rows.get(position_key)
        if position_seen_at is not None:
            import_errors.append(
                {
                    "row": index,
                    "field": "segment_position",
                    "message": (
                        f"Duplicate position for this segment also used on row "
                        f"{position_seen_at}."
                    ),
                }
            )
        else:
            segment_position_rows[position_key] = index
        led_totals[(segment.id, row.layout)] += row.num_leds

    segment_by_id = {segment.id: segment for segment in segments}
    for (segment_id, layout), total_leds in led_totals.items():
        segment = segment_by_id[segment_id]
        if total_leds > segment.led_count:
            import_errors.append(
                {
                    "field": "num_leds",
                    "layout": layout,
                    "message": (
                        f"Total slot LEDs ({total_leds}) for ch "
                        f"{segment.channel_num} / seg "
                        f"{segment.segment_num_in_channel} exceeds segment "
                        f"capacity of {segment.led_count} LEDs."
                    ),
                }
            )

    if import_errors:
        raise ValidationFailedError(
            "Slot CSV import failed validation.",
            error_code="slot_import_invalid",
            details={"errors": import_errors},
        )

    existing_slots = list(
        db.scalars(select(FireflySlot).where(FireflySlot.device_id == device_id))
    )
    for slot in existing_slots:
        db.delete(slot)
    db.flush()

    indexes: defaultdict[str, int] = defaultdict(int)
    for row, segment in zip(rows, segment_by_row, strict=True):
        assert segment is not None  # validated above
        indexes[row.layout] += 1
        db.add(FireflySlot(
            device_id=device_id,
            segment_id=segment.id,
            layout=row.layout,
            slot_index=indexes[row.layout],
            external_slot_id=row.external_slot_id,
            label=row.label,
            segment_position=row.segment_position,
            num_leds=row.num_leds,
        ))
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ConflictError(
            "Imported slot configuration violates a database constraint.",
            error_code="slot_import_conflict",
        ) from exc
    return list_for_device(db, device_id)


def replace_dynamic_segments(
    db: Session,
    device_id: int,
    segments_in: list[dict],
    *,
    commit: bool = True,
) -> list[FireflySlot]:
    """Replace both layouts of each named segment (an omitted list is empty)."""
    return _write_dynamic_segments(db, device_id, segments_in, append=False, commit=commit)


def append_dynamic_segments(
    db: Session, device_id: int, segments_in: list[dict], *, commit: bool = True
) -> list[FireflySlot]:
    """Append within each layout; never move an existing position or controller index."""
    return _write_dynamic_segments(db, device_id, segments_in, append=True, commit=commit)


def _write_dynamic_segments(
    db: Session, device_id: int, segments_in: list[dict], *, append: bool, commit: bool
) -> list[FireflySlot]:
    existing = list_for_device(db, device_id)
    segments = {
        (segment.channel_num, segment.segment_num_in_channel): segment
        for segment in db.scalars(
            select(FireflySegment).where(FireflySegment.device_id == device_id)
        )
    }
    errors: list[dict[str, object]] = []
    targets: set[int] = set()
    inputs: list[tuple[int, FireflySegment, dict]] = []
    for i, item in enumerate(segments_in, start=1):
        key = (item["channel_num"], item["segment_num_in_channel"])
        segment = segments.get(key)
        if segment is None:
            message = f"Segment ch {key[0]} / seg {key[1]} does not exist."
        elif segment.id in targets:
            message = f"Duplicate segment ch {key[0]} / seg {key[1]}."
        elif segment.mode != SEGMENT_MODE_DYNAMIC:
            message = f"Segment ch {key[0]} / seg {key[1]} is not dynamic."
        else:
            targets.add(segment.id)
            inputs.append((i, segment, item))
            continue
        errors.append({"segment": i, "field": "channelNum,segmentNumInChannel", "message": message})

    external_ids: set[tuple[str, str]] = set()
    indexes: defaultdict[str, int] = defaultdict(int)
    positions: defaultdict[tuple[int, str], int] = defaultdict(int)
    totals: defaultdict[tuple[int, str], int] = defaultdict(int)
    removed = []
    for slot in existing:
        if not append and slot.segment_id in targets:
            removed.append(slot)
            continue
        external_ids.add((slot.layout, slot.external_slot_id))
        indexes[slot.layout] = max(indexes[slot.layout], slot.slot_index)
        group = (slot.segment_id, slot.layout)
        positions[group] = max(positions[group], slot.segment_position)
        totals[group] += slot.num_leds

    added = []
    for i, segment, item in inputs:
        for layout, field in (("main", "slots"), ("alt", "alt_slots")):
            group = (segment.id, layout)
            for j, row in enumerate(item.get(field, []), start=1):
                external_id = row["external_slot_id"]
                if (layout, external_id) in external_ids:
                    errors.append({
                        "segment": i, "layout": layout, "slot": j, "field": "externalSlotId",
                        "message": f"externalSlotId '{external_id}' is already used in {layout}.",
                    })
                external_ids.add((layout, external_id))
                totals[group] += row["num_leds"]
                positions[group] += 1
                indexes[layout] += 1
                added.append(FireflySlot(
                    device_id=device_id, segment_id=segment.id, layout=layout,
                    external_slot_id=external_id, label=external_id, num_leds=row["num_leds"],
                    segment_position=positions[group], slot_index=indexes[layout],
                ))
            if totals[group] > segment.led_count:
                errors.append({
                    "segment": i, "layout": layout, "field": "numLeds",
                    "message": f"Total slot LEDs ({totals[group]}) exceeds segment capacity "
                               f"of {segment.led_count} LEDs.",
                })

    if errors:
        raise ValidationFailedError(
            "Dynamic slot layout failed validation.",
            error_code="dynamic_slot_layout_invalid",
            details={"errors": errors},
        )

    try:
        for slot in removed:
            db.delete(slot)
        db.flush()
        db.add_all(added)
        db.flush()
        for layout in {slot.layout for slot in removed}:
            _compact_slot_indexes(db, device_id, layout)
        db.flush()
        if commit:
            db.commit()
    except IntegrityError as exc:
        if commit:
            db.rollback()
        raise ConflictError(
            "Dynamic slot layout violates a database constraint.",
            error_code="dynamic_slot_layout_conflict",
        ) from exc
    return list_for_device(db, device_id)


def update(
    db: Session,
    device_id: int,
    slot_id: int,
    data: FireflySlotUpdate,
) -> FireflySlot:
    slot = get_by_id(db, device_id, slot_id)
    segment = slot.segment  # immutable on PUT, so reuse
    _ensure_static_segment(segment)
    if data.num_leds != slot.num_leds:
        _check_position_and_capacity(
            segment=segment,
            segment_position=slot.segment_position,
            num_leds=data.num_leds,
            siblings=[s for s in segment.slots if s.layout == slot.layout],
            exclude_slot_id=slot.id,
        )
    slot.external_slot_id = data.external_slot_id
    slot.label = data.label
    slot.num_leds = data.num_leds
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ConflictError(
            f"external_slot_id '{data.external_slot_id}' already in use on device "
            f"{device_id}.",
            error_code="external_slot_id_conflict",
        ) from exc
    db.refresh(slot)
    return slot


def delete(db: Session, device_id: int, slot_id: int) -> None:
    slot = get_by_id(db, device_id, slot_id)
    _ensure_static_segment(slot.segment)
    db.delete(slot)
    db.flush()
    _compact_slot_indexes(db, device_id, slot.layout)
    db.commit()
