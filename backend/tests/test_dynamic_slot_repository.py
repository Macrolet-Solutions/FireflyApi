import pytest
from sqlalchemy.orm import Session

from firefly_api.core.errors import ValidationFailedError
from firefly_api.db.models import FireflySegment
from firefly_api.db.repositories import slots as repo


def _input(channel, main=(), alt=()):
    def rows(names):
        return [{"external_slot_id": name, "num_leds": 2} for name in names]

    return {
        "channel_num": channel,
        "segment_num_in_channel": 1,
        "slots": rows(main),
        "alt_slots": rows(alt),
    }


def _snapshot(slots):
    return [(s.layout, s.external_slot_id, s.slot_index, s.segment_position) for s in slots]


def test_extend_earlier_segment_and_replace_both_transactionally(db: Session, device: dict):
    did = device["id"]
    for channel in (1, 2):
        db.add(
            FireflySegment(
                device_id=did,
                channel_num=channel,
                segment_num_in_channel=1,
                mode="dynamic",
                first_led_index=1,
                last_led_index=4,
            )
        )
    db.commit()
    initial = _snapshot(
        repo.replace_dynamic_segments(
            db,
            did,
            [
                _input(1, ["A"], ["A"]),
                _input(2, ["B"], ["B"]),
            ],
        )
    )
    assert initial == [
        ("main", "A", 1, 1),
        ("main", "B", 2, 1),
        ("alt", "A", 1, 1),
        ("alt", "B", 2, 1),
    ]
    extended = _snapshot(
        repo.append_dynamic_segments(
            db,
            did,
            [_input(1, ["C"], ["C"])],
            commit=False,
        )
    )
    assert extended == [*initial[:2], ("main", "C", 3, 2), *initial[2:], ("alt", "C", 3, 2)]
    db.rollback()
    assert _snapshot(repo.list_for_device(db, did)) == initial

    legacy_input = _input(1, ["D"])
    del legacy_input["alt_slots"]
    replaced = _snapshot(repo.replace_dynamic_segments(db, did, [legacy_input], commit=False))
    assert replaced == [("main", "B", 1, 1), ("main", "D", 2, 1), ("alt", "B", 1, 1)]
    db.rollback()
    assert _snapshot(repo.list_for_device(db, did)) == initial

    with pytest.raises(ValidationFailedError) as err:
        repo.append_dynamic_segments(db, did, [_input(1, ["C"], ["B", "E"])])
    assert {(e["layout"], e["field"]) for e in err.value.details["errors"]} == {
        ("alt", "externalSlotId"),
        ("alt", "numLeds"),
    }
    assert _snapshot(repo.list_for_device(db, did)) == initial
