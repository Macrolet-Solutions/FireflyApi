"""HTTP tests for the §8 public API and §9 admin actions.

These tests wire a real :class:`ActorRegistry` and :class:`FireflyService`
onto the test app, using an :class:`AutoAckingMqttClient` so that every
outbound MQTT command auto-receives an ACK. Together with the actor's
threading-based timers, this lets us drive the full HTTP -> service ->
actor -> publish -> ACK -> future-resolution path through a synchronous
TestClient call.
"""

from __future__ import annotations

import time
from collections.abc import Generator
from typing import Any
from unittest.mock import patch

import pykka
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.orm import Session, sessionmaker

from firefly_api.db.models import FireflySlot
from firefly_api.firefly.actors import ActorRegistry, RuntimeSettings
from firefly_api.firefly.service import FireflyService
from tests.firefly_helpers import AutoAckingMqttClient, submit_command

VERSION = "v01.04"


# ----------------------------------------------------------------- fixtures ----


@pytest.fixture(autouse=True)
def _stop_pykka_actors() -> Generator[None, None, None]:
    yield
    pykka.ActorRegistry.stop_all(block=True, timeout=2.0)


@pytest.fixture
def settings() -> RuntimeSettings:
    return RuntimeSettings(
        firefly_interface_version=VERSION,
        ack_timeout_ms=200,
        ack_max_retries=1,
        keepalive_disconnect_after_seconds=60.0,
    )


@pytest.fixture
def seeded(
    client: TestClient,
    broker: dict,
    device: dict,
    segment: dict,
    led_state: dict,
) -> dict:
    """Seed a typical device with one slot and one LED state."""
    slot = client.post(
        f"/api/v1/admin/fireflies/{device['id']}/slots",
        json={
            "segment_id": segment["id"],
            "external_slot_id": "S-001",
            "segment_position": 1,
            "num_leds": 10,
        },
    ).json()
    dynamic_segment = client.post(
        f"/api/v1/admin/fireflies/{device['id']}/segments",
        json={
            "channel_num": 2,
            "segment_num_in_channel": 1,
            "first_led_index": 1,
            "last_led_index": 100,
            "mode": "dynamic",
        },
    ).json()
    return {
        "broker": broker,
        "device": device,
        "segment": segment,
        "dynamic_segment": dynamic_segment,
        "led_state": led_state,
        "slot": slot,
    }


@pytest.fixture
def runtime(
    client: TestClient,
    seeded: dict,  # noqa: ARG001 (forces device existence before runtime starts)
    session_factory: sessionmaker[Session],
    settings: RuntimeSettings,
) -> Generator[dict[str, Any], None, None]:
    """Install a real registry + service onto the test app's state."""
    mqtt = AutoAckingMqttClient(VERSION)
    registry = ActorRegistry(
        mqtt_client=mqtt, session_factory=session_factory, settings=settings
    )
    registry.start_all()
    service = FireflyService(
        registry=registry, session_factory=session_factory, settings=settings
    )
    client.app.state.firefly_service = service
    client.app.state.registry = registry
    client.app.state.mqtt_client = mqtt
    try:
        _register(registry, mqtt, seeded["device"]["name"])
        yield {"registry": registry, "mqtt": mqtt, "service": service}
    finally:
        registry.stop_all()
        client.app.state.firefly_service = None
        client.app.state.registry = None
        client.app.state.mqtt_client = None


def _register(registry: ActorRegistry, mqtt: AutoAckingMqttClient, name: str) -> None:
    mqtt.register_device(VERSION, name)
    actor = registry.get_actor(name)
    assert actor is not None
    _wait_until(lambda: actor.ask({"type": "get_snapshot"}, timeout=2)["fsm"] == "idle")


def _reinitialize(client: TestClient, seeded: dict) -> None:
    r = client.post(f"/api/v1/admin/fireflies/{seeded['device']['id']}:reinitialize", json={})
    assert r.status_code == 200, r.text


@pytest.fixture
def active_runtime(client: TestClient, seeded: dict, runtime: dict) -> dict:
    _reinitialize(client, seeded)
    return runtime


def _wait_until(predicate, timeout_s: float = 3.0, interval: float = 0.01) -> None:  # noqa: ANN001
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval)
    raise AssertionError("Timed out waiting for predicate.")


# ----------------------------------------------------- public endpoints ----


def test_picking_cart_slot_lifecycle(client, runtime, seeded):
    name = seeded["device"]["name"]
    public = f"/api/v1/public/fireflies/{name}"
    admin = f"/api/v1/admin/fireflies/{seeded['device']['id']}"
    mqtt = runtime["mqtt"]
    extra = client.post(f"{admin}/segments", json={
        "channel_num": 2, "segment_num_in_channel": 2, "first_led_index": 101, "last_led_index": 200,
        "mode": "dynamic",
    })
    assert extra.status_code == 201, extra.text
    _register(runtime["registry"], mqtt, name)
    seg = {"channelNum": 2, "segmentNumInChannel": 1}
    loaded = client.post(f"{public}/load-slots", json={"segments": [
        {**seg, "slots": [{"externalSlotId": "BOX", "numLeds": 20}],
         "altSlots": [{"externalSlotId": "BAR", "numLeds": 3}]}
    ]})
    assert loaded.status_code == 200, loaded.text
    task = loaded.json()["currentTaskId"]
    layout = mqtt.last_payload("/init-slots")
    assert layout["alt-slots"][0]["slot-inx"] == 1
    box = next(s["slot-inx"] for s in layout["slots"] if s["channel"] == 2)

    extension = {"segments": [{**seg, "slots": [{"externalSlotId": "BOX2", "numLeds": 10}]}]}
    extended = client.post(f"{public}/extend-slots", json=extension)
    assert extended.status_code == 200, extended.text
    delta = mqtt.last_payload("/extend-slots")
    assert delta["task-id"] == task and "alt-slots" not in delta
    assert [(s["slot-inx"], s["pos-in-segm"]) for s in delta["slots"]] == [(box + 1, 2)]

    state = seeded["led_state"]["name"]
    selector = {"externalSlotId": "BAR", "stateName": state}
    update = client.post(f"{public}/slots:update", json={
        "slots": [{"externalSlotId": "BOX", "stateName": state}], "altSlots": [selector], "turnOffRest": True,
    })
    assert update.status_code == 200
    selective = mqtt.last_payload("/update-slot-state")
    assert selective["turn-off-rest"] and selective["alt-slots"][0]["slot-inx"] == 1
    assert selective["slots"][0]["slot-inx"] == box
    compartment = {"bottomExternalSlotId": "BOX", "bottomInit": 0, "bottomNumLeds": 0,
                   "topInit": 11, "topNumLeds": 10, "backgroundRgb": "0x0000FF", "subslotRgb": "0x00FF00"}
    rejected = client.post(f"{public}/update-subslot", json={"slot": {**compartment, "topInit": 12}})
    assert rejected.status_code == 422
    assert not any(t.endswith("/update-subslot") for t in mqtt.topics())
    accepted = client.post(f"{public}/update-subslot", json={"slot": compartment, "altSlot": selector})
    assert accepted.status_code == 200, accepted.text
    wire = mqtt.last_payload("/update-subslot")
    assert wire["slot"]["top-num-leds"] == 10 and wire["slot"]["bottom-slot-inx"] == box
    assert wire["alt-slot"]["slot-inx"] == 1
    released = client.post(f"{public}/release-slots", json={})
    assert released.status_code == 200
    assert mqtt.last_payload("/release-slots") == {"event-id": released.json()["eventId"]}
    status = client.get(f"{public}/status").json()
    assert status["status"] == "online" and status["currentTaskId"] is None
    # Omitted alternatives must not leak into the next task's dynamic segment.
    loaded = client.post(f"{public}/load-slots", json=extension)
    assert loaded.status_code == 200 and loaded.json()["currentTaskId"] != task
    assert "alt-slots" not in mqtt.last_payload("/init-slots")


def test_extension_lost_ack_does_not_commit_new_external_ids(client, seeded, active_runtime):
    public = f"/api/v1/public/fireflies/{seeded['device']['name']}"
    mqtt = active_runtime["mqtt"]
    mqtt.auto_ack = False
    response = client.post(f"{public}/extend-slots", json={"timeoutMs": 40, "segments": [{
        "channelNum": 2, "segmentNumInChannel": 1,
        "slots": [{"externalSlotId": "NOT-ACKED", "numLeds": 3}],
    }]})
    assert response.status_code == 504
    attempts = [payload for topic, payload in mqtt.published if topic.endswith("/extend-slots")]
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    saved = client.get(f"/api/v1/admin/fireflies/{seeded['device']['id']}/slots").json()
    assert all(s["external_slot_id"] != "NOT-ACKED" for s in saved)


def test_latest_telemetry_and_history_window(client, runtime, seeded, session_factory):
    from datetime import datetime, timedelta, timezone

    from firefly_api.db.models import BatterySample, FireflyDevice
    from firefly_api.firefly.protocol import keepalive_topic

    name = seeded["device"]["name"]
    runtime["mqtt"].inject(keepalive_topic(VERSION, name), b'{"batt-soc":0,"curr-task-id":"reported"}')
    status = client.get(f"/api/v1/public/fireflies/{name}/status").json()
    assert status["currentTaskId"] is None
    assert status["telemetry"] == {
        "battSoc": 0, "battV": None, "battWh": None, "freeMemory": None, "reportedTaskId": "reported",
    }

    device_id = seeded["device"]["id"]
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    with session_factory() as db:
        other = FireflyDevice(name="FF-OTHER", mqtt_broker_id=seeded["broker"]["id"])
        db.add(other)
        db.flush()
        for device, minutes in [(device_id, 30), (device_id, 0), (device_id, 60), (other.id, 10)]:
            db.add(BatterySample(device_id=device, received_at=start + timedelta(minutes=minutes),
                                 batt_soc=minutes, batt_v=None, batt_wh=1.2))
        db.commit()
    response = client.get(f"/api/v1/admin/fireflies/{device_id}/battery-history",
                          params={"endAt": "2026-01-01T02:00:00+01:00", "hours": 1})
    assert response.status_code == 200, response.text
    window = response.json()
    assert window["startAt"] == "2026-01-01T00:00:00.000Z"
    assert window["samples"] == [
        {"receivedAt": "2026-01-01T00:00:00.000Z", "battSoc": 0, "battV": None},
        {"receivedAt": "2026-01-01T00:30:00.000Z", "battSoc": 30, "battV": None},
    ]


def test_new_device_without_segments_reports_configuration_status_without_runtime(
    client: TestClient, device: dict
) -> None:
    response = client.get(f"/api/v1/public/fireflies/{device['name']}/status")
    assert response.status_code == 200
    assert response.json()["status"] == "awaiting_segments"
    assert response.json()["registeredAt"] is None


def test_segment_configuration_gates_registration(
    client: TestClient, runtime: dict, broker: dict
) -> None:
    name = "FF-NEW"
    created = client.post("/api/v1/admin/fireflies", json={"name": name, "mqtt_broker_id": broker["id"]})
    assert created.status_code == 201
    path = f"/api/v1/admin/fireflies/{created.json()['id']}"
    status_path = f"/api/v1/public/fireflies/{name}/status"
    assert client.get(status_path).json()["status"] == "awaiting_segments"
    assert client.post(f"{path}:start-actor").status_code == 200
    mqtt = runtime["mqtt"]
    mqtt.register_device(VERSION, name)
    actor = runtime["registry"].get_actor(name)
    actor.ask({"type": "watchdog_fired"}, timeout=2)
    assert mqtt.last_payload("/register-resp")["is-error"] is True
    assert client.get(status_path).json()["status"] == "awaiting_segments"
    segment = client.post(f"{path}/segments", json={
        "channel_num": 1, "segment_num_in_channel": 1, "first_led_index": 1, "last_led_index": 10,
    })
    assert segment.status_code == 201
    assert client.get(status_path).json()["status"] == "unknown"
    _register(runtime["registry"], mqtt, name)
    assert client.get(status_path).json()["status"] == "online"
    assert client.delete(f"{path}/segments/{segment.json()['id']}").status_code == 204
    assert client.get(status_path).json()["status"] == "awaiting_segments"


def test_update_firefly_slots_happy_path(
    client: TestClient, seeded: dict, active_runtime: dict
) -> None:
    r = client.post(
        f"/api/v1/public/fireflies/{seeded['device']['name']}/slots:update",
        json={
            "slots": [
                {
                    "externalSlotId": "S-001",
                    "stateName": seeded["led_state"]["name"],
                    "pattern": "slot_ends",
                    "patternValue": 5,
                }
            ],
            "clientRequestId": "client-123",
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["deviceName"] == seeded["device"]["name"]
    assert body["status"] == "updated"
    assert body["eventId"]
    assert body["currentTaskId"]
    assert body["clientRequestId"] == "client-123"


@pytest.mark.parametrize(
    ("command", "mqtt_suffix"),
    [
        ("update", "/update-slot-state"),
        ("update-all", "/update-all-slots"),
        ("load", "/init-slots"),
        ("reinitialize", "/init-slots"),
        ("test", "/update-slot-state"),
    ],
)
def test_command_response_uses_ack_task_without_snapshot(
    client: TestClient, seeded: dict, runtime: dict[str, Any],
    command: str, mqtt_suffix: str,
) -> None:
    name = seeded["device"]["name"]
    device_id = seeded["device"]["id"]
    state = seeded["led_state"]["name"]
    requests = {
        "update": (
            f"/api/v1/public/fireflies/{name}/slots:update",
            {"slots": [{"externalSlotId": "S-001", "stateName": state}]},
        ),
        "update-all": (
            f"/api/v1/public/fireflies/{name}/slots:update-all",
            {"stateName": state},
        ),
        "load": (
            f"/api/v1/public/fireflies/{name}/load-slots",
            {"segments": [{"channelNum": 2, "segmentNumInChannel": 1, "slots": []}]},
        ),
        "reinitialize": (f"/api/v1/admin/fireflies/{device_id}:reinitialize", {}),
        "test": (
            f"/api/v1/admin/fireflies/{device_id}/slots:test",
            {"slots": [{"slotId": seeded["slot"]["id"], "stateName": state}]},
        ),
    }
    url, body = requests[command]
    if command not in ("load", "reinitialize"):
        _reinitialize(client, seeded)
    with patch.object(
        runtime["service"], "_snapshot",
        side_effect=AssertionError("Command response must not request a snapshot"),
    ):
        response = client.post(url, json=body)
    assert response.status_code == 200, response.text
    payload = runtime["mqtt"].last_payload(mqtt_suffix)
    assert response.json()["currentTaskId"] == payload["task-id"]
    assert response.json()["eventId"] == payload["event-id"]


@pytest.mark.parametrize("admin", [False, True])
def test_slot_update_mapping_avoids_orm_loads_and_preserves_order(
    client: TestClient, seeded: dict, active_runtime: dict, admin: bool,
) -> None:
    device_id = seeded["device"]["id"]
    response = client.post(
        f"/api/v1/admin/fireflies/{device_id}/slots",
        json={
            "segment_id": seeded["segment"]["id"],
            "external_slot_id": "S-002",
            "segment_position": 2,
            "num_leds": 10,
        },
    )
    assert response.status_code == 201, response.text
    second_slot = response.json()
    id_key = "slotId" if admin else "externalSlotId"
    first_id = seeded["slot"]["id"] if admin else "S-001"
    second_id = second_slot["id"] if admin else "S-002"
    slots = [
        {id_key: slot_id, "stateName": seeded["led_state"]["name"], "patternValue": value}
        for value, slot_id in enumerate([second_id, first_id, second_id])
    ]
    url = (
        f"/api/v1/admin/fireflies/{device_id}/slots:test" if admin
        else f"/api/v1/public/fireflies/{seeded['device']['name']}/slots:update"
    )

    def reject_slot_load(*_args) -> None:
        raise AssertionError("Slot mapping must not materialize ORM objects")

    event.listen(FireflySlot, "load", reject_slot_load)
    try:
        response = client.post(url, json={"slots": slots})
    finally:
        event.remove(FireflySlot, "load", reject_slot_load)
    assert response.status_code == 200, response.text
    payload = active_runtime["mqtt"].last_payload("/update-slot-state")
    assert [slot["slot-inx"] for slot in payload["slots"]] == [2, 1, 2]
    assert [slot["pattern-value"] for slot in payload["slots"]] == [0, 1, 2]


def test_update_firefly_slots_unknown_external_slot_id(
    client: TestClient, seeded: dict, runtime: dict[str, Any]
) -> None:
    r = client.post(
        f"/api/v1/public/fireflies/{seeded['device']['name']}/slots:update",
        json={
            "slots": [
                {
                    "externalSlotId": "DOES-NOT-EXIST",
                    "stateName": seeded["led_state"]["name"],
                }
            ]
        },
    )
    assert r.status_code == 422
    assert r.json()["errorCode"] == "invalid_external_slot_id"


def test_update_firefly_slots_unknown_state(
    client: TestClient, seeded: dict, runtime: dict[str, Any]
) -> None:
    r = client.post(
        f"/api/v1/public/fireflies/{seeded['device']['name']}/slots:update",
        json={
            "slots": [
                {"externalSlotId": "S-001", "stateName": "NOT-A-STATE"}
            ]
        },
    )
    assert r.status_code == 422
    assert r.json()["errorCode"] == "invalid_state_name"


def test_update_firefly_slots_invalid_pattern_name(
    client: TestClient, seeded: dict, runtime: dict[str, Any]
) -> None:
    r = client.post(
        f"/api/v1/public/fireflies/{seeded['device']['name']}/slots:update",
        json={
            "slots": [
                {
                    "externalSlotId": "S-001",
                    "stateName": seeded["led_state"]["name"],
                    "pattern": "blink_fast",
                }
            ]
        },
    )
    assert r.status_code == 422
    assert r.json()["errorCode"] == "invalid_pattern"


def test_update_firefly_slots_unknown_device(
    client: TestClient, seeded: dict, runtime: dict[str, Any]
) -> None:
    r = client.post(
        "/api/v1/public/fireflies/FF99/slots:update",
        json={
            "slots": [
                {
                    "externalSlotId": "S-001",
                    "stateName": seeded["led_state"]["name"],
                }
            ]
        },
    )
    assert r.status_code == 404
    assert r.json()["errorCode"] == "device_not_found"


def test_update_all_slots_happy_path(
    client: TestClient, seeded: dict, active_runtime: dict
) -> None:
    r = client.post(
        f"/api/v1/public/fireflies/{seeded['device']['name']}/slots:update-all",
        json={
            "stateName": seeded["led_state"]["name"],
            "pattern": "full",
            "patternValue": 0,
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "updated"


def test_get_device_status_returns_online_without_task_after_registration(
    client: TestClient, seeded: dict, runtime: dict[str, Any]
) -> None:
    r = client.get(
        f"/api/v1/public/fireflies/{seeded['device']['name']}/status"
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["deviceName"] == seeded["device"]["name"]
    assert body["status"] == "online"
    assert body["currentTaskId"] is None


@pytest.mark.parametrize("endpoint", ["slots:update", "slots:update-all"])
def test_idle_update_rejected_without_starting_task(
    client: TestClient, seeded: dict, runtime: dict, endpoint: str,
) -> None:
    state = seeded["led_state"]["name"]
    body = ({"slots": [{"externalSlotId": "S-001", "stateName": state}]}
            if endpoint == "slots:update" else {"stateName": state})
    topics = runtime["mqtt"].topics()
    r = client.post(f"/api/v1/public/fireflies/{seeded['device']['name']}/{endpoint}", json=body)
    assert r.status_code == 409
    assert r.json()["errorCode"] == "no_active_task"
    assert runtime["mqtt"].topics() == topics


def test_load_slots_dynamic_segment_refreshes_init_slots_and_update_mapping(
    client: TestClient, seeded: dict, runtime: dict[str, Any]
) -> None:
    r = client.post(
        f"/api/v1/public/fireflies/{seeded['device']['name']}/load-slots",
        json={
            "segments": [
                {
                    "channelNum": 2,
                    "segmentNumInChannel": 1,
                    "slots": [
                        {"externalSlotId": "BOX-001", "numLeds": 12},
                        {"externalSlotId": "BOX-002", "numLeds": 18},
                    ],
                }
            ]
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "loaded"

    slots_resp = client.get(f"/api/v1/admin/fireflies/{seeded['device']['id']}/slots")
    assert slots_resp.status_code == 200, slots_resp.text
    slots = slots_resp.json()
    assert [(slot["external_slot_id"], slot["slot_index"]) for slot in slots] == [
        ("S-001", 1),
        ("BOX-001", 2),
        ("BOX-002", 3),
    ]
    assert [
        slot["segment_position"]
        for slot in slots
        if slot["external_slot_id"].startswith("BOX")
    ] == [1, 2]
    assert all(
        slot["label"] == slot["external_slot_id"]
        for slot in slots
        if slot["external_slot_id"].startswith("BOX")
    )

    init_payload = runtime["mqtt"].last_payload("/init-slots")
    assert init_payload["num-slots"] == 3
    assert init_payload["slots"][-2:] == [
        {
            "slot-inx": 2,
            "channel": 2,
            "ch-segm": 1,
            "pos-in-segm": 1,
            "num-leds": 12,
        },
        {
            "slot-inx": 3,
            "channel": 2,
            "ch-segm": 1,
            "pos-in-segm": 2,
            "num-leds": 18,
        },
    ]

    update_resp = client.post(
        f"/api/v1/public/fireflies/{seeded['device']['name']}/slots:update",
        json={
            "slots": [
                {
                    "externalSlotId": "BOX-002",
                    "stateName": seeded["led_state"]["name"],
                }
            ]
        },
    )
    assert update_resp.status_code == 200, update_resp.text
    update_payload = runtime["mqtt"].last_payload("/update-slot-state")
    assert update_payload["slots"][0]["slot-inx"] == 3


def test_load_slots_empty_slots_clears_dynamic_segment(
    client: TestClient, seeded: dict, runtime: dict[str, Any]
) -> None:
    r_load = client.post(
        f"/api/v1/public/fireflies/{seeded['device']['name']}/load-slots",
        json={
            "segments": [
                {
                    "channelNum": 2,
                    "segmentNumInChannel": 1,
                    "slots": [{"externalSlotId": "BOX-001", "numLeds": 12}],
                }
            ]
        },
    )
    assert r_load.status_code == 200, r_load.text

    # A fresh registration ends the first task, so clearing is valid again.
    _register(runtime["registry"], runtime["mqtt"], seeded["device"]["name"])
    r_clear = client.post(
        f"/api/v1/public/fireflies/{seeded['device']['name']}/load-slots",
        json={
            "segments": [
                {
                    "channelNum": 2,
                    "segmentNumInChannel": 1,
                    "slots": [],
                }
            ]
        },
    )
    assert r_clear.status_code == 200, r_clear.text

    slots_resp = client.get(f"/api/v1/admin/fireflies/{seeded['device']['id']}/slots")
    assert slots_resp.status_code == 200, slots_resp.text
    assert [slot["external_slot_id"] for slot in slots_resp.json()] == ["S-001"]
    assert runtime["mqtt"].last_payload("/init-slots")["num-slots"] == 1

    update_resp = client.post(
        f"/api/v1/public/fireflies/{seeded['device']['name']}/slots:update",
        json={
            "slots": [
                {
                    "externalSlotId": "BOX-001",
                    "stateName": seeded["led_state"]["name"],
                }
            ]
        },
    )
    assert update_resp.status_code == 422
    assert update_resp.json()["errorCode"] == "invalid_external_slot_id"


@pytest.mark.parametrize("reason", ["task_active", "device_offline", "command_pending"])
def test_rejected_commands_preserve_slot_mapping(
    client: TestClient, seeded: dict, runtime: dict, reason: str,
) -> None:
    name = seeded["device"]["name"]
    admin = f"/api/v1/admin/fireflies/{seeded['device']['id']}"
    public = f"/api/v1/public/fireflies/{name}"
    layout = {"channelNum": 2, "segmentNumInChannel": 1,
              "slots": [{"externalSlotId": "KEEP", "numLeds": 12}]}
    loaded = client.post(f"{public}/load-slots", json={"segments": [layout]})
    assert loaded.status_code == 200, loaded.text
    if reason == "device_offline":
        assert client.post(f"{admin}:reset").status_code == 200
    elif reason == "command_pending":
        runtime["mqtt"].auto_ack = False
        submit_command(runtime["registry"].get_actor(name), "submit_update_all_slots",
                       to_state=seeded["led_state"]["name"], timeout_ms=10000)

    before = client.get(f"{admin}/slots")
    assert before.status_code == 200
    assert any(slot["external_slot_id"] == "KEEP" for slot in before.json())
    topics = runtime["mqtt"].topics()
    for url, body in [(f"{public}/load-slots", {"segments": [{**layout, "slots": []}]}),
                      (f"{admin}:reinitialize", {})]:
        r = client.post(url, json=body)
        assert r.status_code == 409, r.text
        assert r.json()["errorCode"] == reason
    assert runtime["mqtt"].topics() == topics
    assert client.get(f"{admin}/slots").json() == before.json()
    if reason == "task_active":
        r = client.post(f"{public}/slots:update", json={"slots": [
            {"externalSlotId": "KEEP", "stateName": seeded["led_state"]["name"]},
        ]})
        assert r.status_code == 200, r.text
        assert r.json()["currentTaskId"] == loaded.json()["currentTaskId"]
        assert runtime["mqtt"].last_payload("/update-slot-state")["slots"][0]["slot-inx"] == 2


def test_load_slots_rejects_static_segment(
    client: TestClient, seeded: dict, runtime: dict[str, Any]
) -> None:
    r = client.post(
        f"/api/v1/public/fireflies/{seeded['device']['name']}/load-slots",
        json={
            "segments": [
                {
                    "channelNum": 1,
                    "segmentNumInChannel": 1,
                    "slots": [{"externalSlotId": "BOX-001", "numLeds": 12}],
                }
            ]
        },
    )
    assert r.status_code == 422
    assert r.json()["errorCode"] == "dynamic_slot_layout_invalid"


# ------------------------------------------------ admin command endpoints ----


def test_reinitialize_happy_path(
    client: TestClient, seeded: dict, runtime: dict[str, Any]
) -> None:
    r = client.post(
        f"/api/v1/admin/fireflies/{seeded['device']['id']}:reinitialize",
        json={"timeoutMs": 500},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["deviceId"] == seeded["device"]["id"]
    assert body["status"] == "reinitialized"
    assert body["currentTaskId"]


def test_reset_publishes_and_returns(
    client: TestClient, seeded: dict, runtime: dict[str, Any]
) -> None:
    r = client.post(
        f"/api/v1/admin/fireflies/{seeded['device']['id']}:reset",
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "reset_published"
    assert body["eventId"]
    mqtt = runtime["mqtt"]
    assert any(t.endswith("/reset") for t in mqtt.topics())


def test_slots_test_admin_endpoint(
    client: TestClient, seeded: dict, active_runtime: dict
) -> None:
    r = client.post(
        f"/api/v1/admin/fireflies/{seeded['device']['id']}/slots:test",
        json={
            "slots": [
                {
                    "slotId": seeded["slot"]["id"],
                    "stateName": seeded["led_state"]["name"],
                    "pattern": "full",
                }
            ],
            "timeoutMs": 200,
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "updated"
    assert body["deviceName"] == seeded["device"]["name"]
    # clientRequestId is not part of the admin shape.
    assert "clientRequestId" not in body


# ------------------------------------------------ actor lifecycle endpoints ----


def test_start_actor_already_running(
    client: TestClient, seeded: dict, runtime: dict[str, Any]
) -> None:
    r = client.post(
        f"/api/v1/admin/fireflies/{seeded['device']['id']}:start-actor",
    )
    assert r.status_code == 200, r.text
    assert r.json()["actorStatus"] == "already_running"


def test_stop_then_start_actor(
    client: TestClient, seeded: dict, runtime: dict[str, Any]
) -> None:
    r = client.post(
        f"/api/v1/admin/fireflies/{seeded['device']['id']}:stop-actor",
    )
    assert r.status_code == 200, r.text
    assert r.json()["actorStatus"] == "stopped"

    r = client.post(
        f"/api/v1/admin/fireflies/{seeded['device']['id']}:start-actor",
    )
    assert r.status_code == 200, r.text
    assert r.json()["actorStatus"] == "started"


def test_stop_actor_idempotent(
    client: TestClient, seeded: dict, runtime: dict[str, Any]
) -> None:
    client.post(
        f"/api/v1/admin/fireflies/{seeded['device']['id']}:stop-actor",
    )
    r = client.post(
        f"/api/v1/admin/fireflies/{seeded['device']['id']}:stop-actor",
    )
    assert r.status_code == 200
    assert r.json()["actorStatus"] == "already_stopped"


# ------------------------------------------------ runtime-not-started guard ----


def test_public_endpoint_when_runtime_not_started(
    client: TestClient, seeded: dict
) -> None:
    """Without a runtime installed, public endpoints return 503."""
    r = client.post(
        f"/api/v1/public/fireflies/{seeded['device']['name']}/slots:update",
        json={
            "slots": [
                {
                    "externalSlotId": "S-001",
                    "stateName": seeded["led_state"]["name"],
                }
            ]
        },
    )
    assert r.status_code == 503
    assert r.json()["errorCode"] == "runtime_not_started"


# ------------------------------------------------ broker test-connection ----


def test_broker_test_connection_unreachable_returns_502(
    client: TestClient, broker: dict
) -> None:
    # Force the broker to point at an unreachable port. We use 127.0.0.1:1
    # so no real network call leaves the box; paho will fail quickly.
    client.put(
        f"/api/v1/admin/mqtt-brokers/{broker['id']}",
        json={**broker, "host": "127.0.0.1", "port": 1, "password": None},
    )
    r = client.post(
        f"/api/v1/admin/mqtt-brokers/{broker['id']}:test-connection",
    )
    assert r.status_code == 502, r.text
    body = r.json()
    assert body["brokerId"] == broker["id"]
    assert body["success"] is False
    assert body["errorCode"] in {"broker_unreachable", "broker_protocol_error"}
