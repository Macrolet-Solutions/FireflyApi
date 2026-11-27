"""End-to-end-ish integration test for the actor runtime.

Wires together the actor registry, a fake MQTT client, and a real
:class:`DbEventLog` against an in-memory SQLite. Verifies a full
registration -> init-slots ACK lifecycle produces the expected
``firefly_events`` rows.
"""

from __future__ import annotations

import json
from typing import Any

import pykka
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from firefly_api.db.models import (
    BatterySample,
    FireflyDevice,
    FireflyEvent,
    FireflyLedState,
    FireflySegment,
    FireflySlot,
    MqttBroker,
)
from firefly_api.firefly.actors import ActorRegistry, CommandSuccess, RuntimeSettings
from firefly_api.firefly.events import DbEventLog, EventType
from firefly_api.firefly.protocol import (
    ack_topic,
    keepalive_topic,
)
from tests.firefly_helpers import FakeMqttClient, submit_command


VERSION = "v01.04"


@pytest.fixture(autouse=True)
def _stop_pykka_actors() -> Any:
    yield
    pykka.ActorRegistry.stop_all(block=True, timeout=2.0)


def _seed(db: Session) -> FireflyDevice:
    broker = MqttBroker(name="b", host="h", port=1883)
    db.add(broker)
    db.flush()
    state = FireflyLedState(name="OFF", rgb="0x000000")
    db.add(state)
    db.flush()
    device = FireflyDevice(name="FF01", mqtt_broker_id=broker.id)
    db.add(device)
    db.flush()
    seg = FireflySegment(
        device_id=device.id,
        channel_num=1,
        segment_num_in_channel=1,
        first_led_index=1,
        last_led_index=100,
    )
    db.add(seg)
    db.flush()
    db.add(
        FireflySlot(
            device_id=device.id,
            segment_id=seg.id,
            slot_index=1,
            external_slot_id="FF01-S1",
            segment_position=1,
            num_leds=10,
        )
    )
    db.commit()
    return device


def test_full_registration_lifecycle_writes_expected_event_rows(
    session_factory: sessionmaker[Session],
) -> None:
    with session_factory() as db:
        device = _seed(db)
        device_id = device.id

    settings = RuntimeSettings(
        firefly_interface_version=VERSION,
        ack_timeout_ms=5000,
        ack_max_retries=0,
        keepalive_disconnect_after_seconds=60.0,
    )
    mqtt = FakeMqttClient()
    event_log = DbEventLog(session_factory)
    reg = ActorRegistry(
        mqtt_client=mqtt,
        session_factory=session_factory,
        settings=settings,
        event_log=event_log,
    )
    reg.start_all()
    try:
        actor = reg.get_actor("FF01")
        assert actor is not None
        mqtt.register_device(VERSION, "FF01")
        snap = actor.ask({"type": "get_snapshot"}, timeout=2)
        assert snap["pending_command_type"] == "register_response"
        ack = ack_topic(VERSION, "FF01")
        registration = mqtt.last_payload("/register-resp")
        mqtt.inject(ack, json.dumps({"event-id": registration["event-id"]}).encode())
        mqtt.inject(keepalive_topic(VERSION, "FF01"),
                   b'{"batt-v":12.345,"batt-soc":0,"batt-wh":1.234,"curr-task-id":"other","free-mem":180000}')
        snap = actor.ask({"type": "get_snapshot"}, timeout=2)
        assert snap["fsm"] == "idle"
        assert snap["current_task_id"] is None
        assert snap["telemetry"]["reported_task_id"] == "other"
        assert snap["telemetry"]["free_memory"] == 180000
        mqtt.inject(keepalive_topic(VERSION, "FF01"), b'{"batt-v":null,"curr-task-id":null}')
        latest = actor.ask({"type": "get_snapshot"}, timeout=2)
        assert latest["telemetry"]["batt_v"] is None
        assert latest["telemetry"]["batt_wh"] is None
        future = submit_command(actor, "submit_reinitialize")
        init = mqtt.last_payload("/init-slots")
        mqtt.inject(ack, json.dumps({"event-id": init["event-id"]}).encode())
        assert future.result(timeout=2) == CommandSuccess(
            event_id=init["event-id"], task_id=init["task-id"]
        )
    finally:
        reg.stop_all()

    with session_factory() as db:
        samples = db.scalars(select(BatterySample).order_by(BatterySample.id)).all()
        assert [(s.device_id, s.batt_v, s.batt_soc, s.batt_wh) for s in samples] == [
            (device_id, 12.345, 0, 1.234), (device_id, None, None, None),
        ]
        assert samples[0].received_at == snap["last_keepalive_at"].replace(tzinfo=None)
        rows = (
            db.scalars(
                select(FireflyEvent)
                .where(FireflyEvent.device_id == device_id)
                .order_by(FireflyEvent.id)
            )
            .all()
        )
    types = [r.event_type for r in rows]
    assert types.count(EventType.INIT_SLOTS_SENT) == 1
    assert types.count(EventType.ACK_RECEIVED) == 2
    assert EventType.KEEPALIVE_RECEIVED in types
    assert EventType.REGISTER_REQUEST_RECEIVED in types
    assert EventType.REGISTER_RESPONSE_SENT in types

    # Every outbound row's event_id appears in payload_json under "event-id".
    for row in rows:
        if row.event_type.endswith("_sent"):
            assert row.payload_json is not None
            assert row.payload_json.get("event-id") == row.event_id
