"""Per-device Pykka actor implementing the §5 state machine.

The actor receives inbound MQTT messages (from the registry) and operator
commands (from the future Phase 3 HTTP layer), maintains its in-memory
runtime state, publishes outbound MQTT commands with ACK/retry/timeout
logic, and manages a keepalive watchdog.

Inbound message shape (all are plain ``dict``):

- ``{"type": "register_request", "request": RegistrationRequestIn,
   "request_version": str}``
- ``{"type": "ack", "event_id": str}``
- ``{"type": "error", "event_id": str, "error_code": str,
   "error_descr": str | None}``
- ``{"type": "keepalive"}``
- ``{"type": "watchdog_fired"}``
- ``{"type": "command_timeout", "event_id": str}``
- ``{"type": "submit_update_slot_state", "slots": [...],
   "timeout_ms": int, "result_future": Future}``
- ``{"type": "submit_update_all_slots", "to_state": str, "pattern": int,
   "pattern_value": int, "timeout_ms": int, "result_future": Future}``
- ``{"type": "submit_reinitialize", "timeout_ms": int, "result_future": Future}``
- ``{"type": "submit_load_slots", "prepare_slots": callable, "timeout_ms": int,
    "result_future": Future}``
- ``{"type": "reset", "result_future": Future}``
- ``{"type": "get_snapshot"}`` -> returns dict (for tests + status endpoint)
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from concurrent.futures import Future
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Any

import pykka
from sqlalchemy.exc import SQLAlchemyError

from firefly_api.core.errors import ConflictError, FireflyError, ValidationFailedError
from firefly_api.firefly.protocol.layouts import SlotLayouts
from firefly_api.firefly.protocol.topics import compact_slots_topic, extend_slots_topic, release_slots_topic, update_subslot_topic
from firefly_api.firefly.events import EventLog, EventRecord, EventType, NullEventLog
from firefly_api.firefly.mqtt import MqttPublisher
from firefly_api.firefly.protocol import (
    TASK_ID_RECOVERY_ERROR_CODES,
    InitSlotsSlot,
    KeepaliveIn,
    LedStateOut,
    RegistrationRequestIn,
    SegmentOut,
    UpdateSlotStateSlot,
    init_slots_topic,
    register_resp_topic,
    reset_topic,
    update_all_slots_topic,
    update_slot_state_topic,
)

logger = logging.getLogger(__name__)


# ----------------------------------------------------------- value types ----


class StateMachine(str, Enum):
    """§5.3 state machine state."""

    WAITING_ACK = "waiting_ack"
    IDLE = "idle"
    ACTIVE = "active"
    OFFLINE = "offline"


class ActorStatus(str, Enum):
    """§5.3 public status enum."""

    UNKNOWN = "unknown"
    ONLINE = "online"
    OFFLINE = "offline"
    REGISTER_ERROR = "register_error"
    AWAITING_SEGMENTS = "awaiting_segments"


class CommandType(str, Enum):
    REGISTER_RESPONSE = "register_response"
    INIT_SLOTS = "init_slots"
    UPDATE_SLOT_STATE = "update_slot_state"
    UPDATE_ALL_SLOTS = "update_all_slots"
    RELEASE = "release_slots"
    EXTEND = "extend_slots"
    SUBSLOT = "update_subslot"


@dataclass(frozen=True)
class DeviceConfig:
    """Snapshot of a device's persisted configuration passed at actor start."""

    device_id: int
    device_name: str
    device_type: str = "FireflyController"
    init_slots: tuple[InitSlotsSlot, ...] = ()
    registration_segments: tuple[SegmentOut, ...] = ()
    registration_states: tuple[LedStateOut, ...] = ()
    alt_slots: tuple[InitSlotsSlot, ...] = ()


@dataclass(frozen=True)
class RuntimeSettings:
    firefly_interface_version: str
    ack_timeout_ms: int = 7000
    ack_max_retries: int = 3
    # ``float`` rather than ``int`` so tests can use sub-second watchdogs.
    keepalive_disconnect_after_seconds: float = 300.0


@dataclass
class PendingCommand:
    command_type: CommandType
    event_id: str
    base_payload: dict[str, Any]
    topic: str
    timeout_ms: int
    max_retries: int
    retry_count: int = 0
    task_id: str | None = None  # task_id this command was published with
    result_future: Future | None = None
    accept_layout: Callable[[], None] | None = None


@dataclass
class CommandSuccess:
    event_id: str
    task_id: str | None = None


@dataclass
class CommandFailure:
    event_id: str
    error_code: str
    error_description: str
    details: dict[str, Any] = field(default_factory=dict)


CommandOutcome = CommandSuccess | CommandFailure


# ----------------------------------------------------------- the actor ----


class FireflyDeviceActor(pykka.ThreadingActor):
    """One actor per configured Firefly device."""

    use_daemon_thread = True

    def __init__(
        self,
        *,
        config: DeviceConfig,
        settings: RuntimeSettings,
        publisher: MqttPublisher,
        event_log: EventLog | None = None,
    ) -> None:
        super().__init__()
        self._config = config
        self._settings = settings
        self._publisher = publisher
        self._event_log: EventLog = event_log or NullEventLog()

        # State machine.
        self.fsm: StateMachine = StateMachine.OFFLINE
        self.status = ActorStatus.UNKNOWN if config.registration_segments else ActorStatus.AWAITING_SEGMENTS

        # Session state.
        self.current_task_id: str | None = None
        self.pending_command: PendingCommand | None = None
        self.slot_states: dict[int, dict[str, Any]] = {}
        self.alt_slot_states: dict[int, dict[str, Any]] = {}
        self.subslot: dict | None = None

        # Registration metadata observed from the device.
        self.firmware_version: str | None = None
        self.mac_address: str | None = None
        self.registered_at: datetime | None = None
        self.last_keepalive_at: datetime | None = None
        self.telemetry: KeepaliveIn | None = None

        # Timers.
        self._watchdog_timer: threading.Timer | None = None
        self._command_timeout_timer: threading.Timer | None = None

    # ----------------------------------------------------- lifecycle ----

    def on_start(self) -> None:
        self._arm_watchdog()

    def on_stop(self) -> None:
        self._cancel_watchdog()
        self._cancel_command_timeout()
        if self.pending_command and self.pending_command.result_future is not None:
            _fail_future(
                self.pending_command.result_future,
                CommandFailure(
                    event_id=self.pending_command.event_id,
                    error_code="actor_stopped",
                    error_description="Device actor was stopped.",
                ),
            )

    def on_failure(
        self,
        exception_type: type[BaseException],
        exception_value: BaseException,
        traceback: object,
    ) -> None:
        logger.exception(
            "FireflyDeviceActor for %s failed: %s",
            self._config.device_name,
            exception_value,
        )

    # ----------------------------------------------------- dispatch ----

    def on_receive(self, message: dict[str, Any]) -> Any:
        msg_type = message.get("type")
        handler = _DISPATCH.get(msg_type)
        if handler is None:
            logger.warning(
                "Actor %s received unknown message type %r", self._config.device_name, msg_type
            )
            return None
        return handler(self, message)

    # ----------------------------------------------------- helpers (state) ----

    def _set_state(
        self,
        fsm: StateMachine | None = None,
        status: ActorStatus | None = None,
    ) -> None:
        if fsm is not None:
            self.fsm = fsm
        if status is not None:
            self.status = status

    def _clear_session(self) -> None:
        """Wipe per-session in-memory state (§5.3 Resetting / Hard reset)."""
        self.current_task_id = None
        self.slot_states = {}
        self.alt_slot_states = {}
        self.subslot = None
        self._cancel_command_timeout()
        self.pending_command = None

    # ----------------------------------------------------- helpers (timers) ----

    def _arm_watchdog(self) -> None:
        self._cancel_watchdog()
        ref = self.actor_ref
        timer = threading.Timer(
            self._settings.keepalive_disconnect_after_seconds,
            _safe_tell,
            args=(ref, {"type": "watchdog_fired"}),
        )
        timer.daemon = True
        timer.start()
        self._watchdog_timer = timer

    def _cancel_watchdog(self) -> None:
        if self._watchdog_timer is not None:
            self._watchdog_timer.cancel()
            self._watchdog_timer = None

    def _arm_command_timeout(self, event_id: str, timeout_ms: int) -> None:
        self._cancel_command_timeout()
        ref = self.actor_ref
        timer = threading.Timer(
            timeout_ms / 1000.0,
            _safe_tell,
            args=(ref, {"type": "command_timeout", "event_id": event_id}),
        )
        timer.daemon = True
        timer.start()
        self._command_timeout_timer = timer

    def _cancel_command_timeout(self) -> None:
        if self._command_timeout_timer is not None:
            self._command_timeout_timer.cancel()
            self._command_timeout_timer = None

    # ----------------------------------------------------- helpers (publish) ----

    def _publish(self, topic: str, payload: dict[str, Any]) -> None:
        self._publisher.publish(topic, json.dumps(payload).encode("utf-8"))

    def _publish_with_new_event_id(
        self,
        topic: str,
        base_payload: dict[str, Any],
    ) -> str:
        event_id = str(uuid.uuid4())
        full = {"event-id": event_id, **base_payload}
        self._publish(topic, full)
        return event_id

    def _record(
        self,
        event_type: str,
        event_id: str,
        *,
        task_id: str | None = None,
        payload_json: dict[str, Any] | None = None,
        error_code: str | None = None,
        error_description: str | None = None,
    ) -> None:
        self._event_log.record(
            EventRecord(
                device_id=self._config.device_id,
                event_id=event_id,
                event_type=event_type,
                task_id=task_id,
                payload_json=payload_json,
                error_code=error_code,
                error_description=error_description,
            )
        )

    # ----------------------------------------------------- handlers ----

    def _handle_register_request(self, message: dict[str, Any]) -> None:
        if "config" in message:
            self._config = message["config"]
        request: RegistrationRequestIn = message["request"]
        request_version: str = message["request_version"]

        self._record(
            EventType.REGISTER_REQUEST_RECEIVED,
            event_id=str(uuid.uuid4()),
            payload_json=request.model_dump(by_alias=True),
        )

        # Registration is preemptive (§5.3). Discard any in-flight command.
        if self.pending_command and self.pending_command.result_future is not None:
            _fail_future(
                self.pending_command.result_future,
                CommandFailure(
                    event_id=self.pending_command.event_id,
                    error_code="device_re_registering",
                    error_description=(
                        "Device sent a fresh registration request; in-flight "
                        "command aborted."
                    ),
                ),
            )

        self._clear_session()
        self.firmware_version = request.firmware_version
        self.mac_address = request.device_mac

        if not self._config.registration_segments:
            self._publish_registration_error("No segments configured for this device.")
            self._set_state(StateMachine.OFFLINE, ActorStatus.AWAITING_SEGMENTS)
            return

        # Version mismatch -> register_error.
        if request_version != self._settings.firefly_interface_version:
            self._publish_registration_error(
                f"Unsupported interface version {request_version}; expected "
                f"{self._settings.firefly_interface_version}."
            )
            self._set_state(StateMachine.OFFLINE, ActorStatus.REGISTER_ERROR)
            return

        # Empty LED states -> register_error.
        if not self._config.registration_states:
            self._publish_registration_error(
                "No LED states configured for this installation."
            )
            self._set_state(StateMachine.OFFLINE, ActorStatus.REGISTER_ERROR)
            return

        # Successful registration. Publish register-resp and wait for ACK.
        base_payload = {
            "is-error": False,
            "error-descr": "",
            "device-type": self._config.device_type,
            "segments": [s.model_dump(by_alias=True) for s in self._config.registration_segments],
            "states": [s.model_dump(by_alias=True) for s in self._config.registration_states],
        }
        topic = register_resp_topic(
            self._settings.firefly_interface_version, self._config.device_name
        )
        event_id = self._publish_with_new_event_id(topic, base_payload)
        self._record(
            EventType.REGISTER_RESPONSE_SENT,
            event_id=event_id,
            payload_json={"event-id": event_id, **base_payload},
        )
        self.pending_command = PendingCommand(
            command_type=CommandType.REGISTER_RESPONSE,
            event_id=event_id,
            base_payload=base_payload,
            topic=topic,
            timeout_ms=self._settings.ack_timeout_ms,
            max_retries=self._settings.ack_max_retries,
        )
        self._arm_command_timeout(event_id, self._settings.ack_timeout_ms)
        self._set_state(StateMachine.WAITING_ACK, ActorStatus.UNKNOWN)

    def _publish_registration_error(self, description: str) -> None:
        event_id = str(uuid.uuid4())
        payload = {
            "is-error": True,
            "error-descr": description,
            "event-id": event_id,
            "device-type": self._config.device_type,
            "segments": [],
            "states": [],
        }
        topic = register_resp_topic(
            self._settings.firefly_interface_version, self._config.device_name
        )
        self._publish(topic, payload)
        self._record(
            EventType.REGISTER_RESPONSE_SENT,
            event_id=event_id,
            payload_json=payload,
            error_description=description,
        )

    def _handle_ack(self, message: dict[str, Any]) -> None:
        event_id = message["event_id"]
        self._record(
            EventType.ACK_RECEIVED,
            event_id=event_id,
            payload_json={"event-id": event_id},
        )
        pending = self.pending_command
        if pending is None or pending.event_id != event_id:
            logger.warning(
                "Actor %s: unexpected ACK event_id=%s pending=%s",
                self._config.device_name,
                event_id,
                pending.event_id if pending else None,
            )
            return

        self._cancel_command_timeout()
        self.pending_command = None

        if pending.command_type is CommandType.REGISTER_RESPONSE:
            self.registered_at = datetime.now(timezone.utc)
            self._arm_watchdog()
            self._set_state(StateMachine.IDLE, ActorStatus.ONLINE)
            return

        if pending.accept_layout:
            try:
                pending.accept_layout()
            except (FireflyError, SQLAlchemyError):
                logger.exception("Could not reconcile acknowledged layout for %s", self._config.device_name)
                self._clear_session()
                self._set_state(StateMachine.OFFLINE, ActorStatus.OFFLINE)
                if pending.result_future is not None:
                    _fail_future(pending.result_future, CommandFailure(event_id, "layout_sync_failed",
                                 "Device accepted the layout but local commit failed; register again."))
                return

        if pending.command_type is CommandType.RELEASE:
            self._clear_session()
            self._set_state(StateMachine.IDLE, ActorStatus.ONLINE)
            if pending.result_future is not None:
                _complete_future(pending.result_future, CommandSuccess(event_id))
            return

        if pending.command_type in (CommandType.INIT_SLOTS, CommandType.EXTEND):
            self.current_task_id = pending.task_id
            self._set_state(StateMachine.ACTIVE, ActorStatus.ONLINE)
            if pending.result_future is not None:
                _complete_future(
                    pending.result_future,
                    CommandSuccess(event_id=event_id, task_id=pending.task_id),
                )
            return

        if pending.command_type in (
            CommandType.UPDATE_SLOT_STATE,
            CommandType.UPDATE_ALL_SLOTS,
            CommandType.SUBSLOT,
        ):
            self._apply_slot_state_changes(pending)
            self._set_state(StateMachine.ACTIVE)
            if pending.result_future is not None:
                _complete_future(
                    pending.result_future,
                    CommandSuccess(event_id=event_id, task_id=self.current_task_id),
                )
            return

    def _handle_error(self, message: dict[str, Any]) -> None:
        event_id = message["event_id"]
        error_code = message["error_code"]
        error_descr = message.get("error_descr") or ""
        self._record(
            EventType.ERROR_RECEIVED,
            event_id=event_id,
            payload_json={
                "event-id": event_id,
                "error-code": error_code,
                "error-descr": error_descr,
            },
            error_code=error_code,
            error_description=error_descr,
        )
        pending = self.pending_command
        if pending is None or pending.event_id != event_id:
            logger.warning(
                "Actor %s: unexpected error event_id=%s pending=%s",
                self._config.device_name,
                event_id,
                pending.event_id if pending else None,
            )
            return

        self._cancel_command_timeout()

        # A task mismatch does not authorize replacing the controller's task.
        if error_code in TASK_ID_RECOVERY_ERROR_CODES:
            self._fail_pending(
                CommandFailure(
                    event_id=event_id,
                    error_code="task_id_recovery",
                    error_description=(
                        "Device rejected the command due to task_id "
                        "mismatch/missing; a fresh registration is required."
                    ),
                    details={"firefly_error_code": error_code},
                )
            )
            self._clear_session()
            self._set_state(StateMachine.OFFLINE, ActorStatus.OFFLINE)
            return

        # Other errors complete the command with a firefly_error.
        self._fail_pending(
            CommandFailure(
                event_id=event_id,
                error_code="firefly_error",
                error_description=error_descr or f"Device error {error_code}.",
                details={"firefly_error_code": error_code},
            )
        )
        if pending.command_type is CommandType.REGISTER_RESPONSE:
            self._set_state(StateMachine.OFFLINE, ActorStatus.REGISTER_ERROR)
        elif pending.command_type is CommandType.INIT_SLOTS:
            self._set_state(StateMachine.IDLE, ActorStatus.ONLINE)
        else:
            self._set_state(StateMachine.ACTIVE, ActorStatus.ONLINE)

    def _handle_keepalive(self, message: dict[str, Any]) -> None:
        received_at = message.get("received_at") or datetime.now(timezone.utc)
        telemetry: KeepaliveIn = message.get("telemetry") or KeepaliveIn()
        self.last_keepalive_at = received_at
        self.telemetry = telemetry
        self._event_log.record(EventRecord(
            device_id=self._config.device_id, event_id=str(uuid.uuid4()),
            event_type=EventType.KEEPALIVE_RECEIVED, created_at=received_at, telemetry=telemetry,
        ))
        self._arm_watchdog()  # reset

    def _handle_watchdog_fired(self, _message: dict[str, Any]) -> None:
        if self.fsm is StateMachine.OFFLINE and self.status in (
            ActorStatus.OFFLINE, ActorStatus.REGISTER_ERROR, ActorStatus.AWAITING_SEGMENTS
        ):
            # Already offline — nothing to do.
            return
        self._fail_pending(
            CommandFailure(
                event_id=self.pending_command.event_id if self.pending_command else "",
                error_code="device_offline",
                error_description="Keepalive watchdog fired; device considered offline.",
            )
        )
        self._clear_session()
        self._set_state(StateMachine.OFFLINE, ActorStatus.OFFLINE)

    def _handle_command_timeout(self, message: dict[str, Any]) -> None:
        event_id = message["event_id"]
        pending = self.pending_command
        if pending is None or pending.event_id != event_id:
            return

        if pending.retry_count < pending.max_retries:
            payload = {"event-id": event_id, **pending.base_payload}
            self._publish(pending.topic, payload)
            self._record(
                EventType.RETRY,
                event_id=event_id,
                task_id=pending.task_id,
                payload_json=payload,
            )
            pending.retry_count += 1
            self._arm_command_timeout(event_id, pending.timeout_ms)
            return

        # Retries exhausted.
        self._record(
            EventType.TIMEOUT,
            event_id=event_id,
            task_id=pending.task_id,
            error_description=(
                f"No ACK after {pending.max_retries + 1} attempts."
            ),
        )
        self._fail_pending(
            CommandFailure(
                event_id=event_id,
                error_code="firefly_ack_timeout",
                error_description=(
                    f"No ACK after {pending.max_retries + 1} attempts."
                ),
            )
        )
        self._clear_session()
        self._set_state(StateMachine.OFFLINE, ActorStatus.OFFLINE)

    def _handle_submit_update_slot_state(self, message: dict[str, Any]) -> None:
        future: Future = message["result_future"]
        timeout_ms: int = message.get("timeout_ms") or self._settings.ack_timeout_ms

        if not self._ready_for_command(future, StateMachine.ACTIVE):
            return

        slots: list[UpdateSlotStateSlot] = message["slots"]
        base_payload: dict[str, Any] = {
            "task-id": self.current_task_id,
            "slots": [s.model_dump(by_alias=True) for s in slots],
        }
        if message.get("alt_slots"):
            base_payload["alt-slots"] = [s.model_dump(by_alias=True) for s in message["alt_slots"]]
        if message.get("turn_off_rest"):
            base_payload["turn-off-rest"] = True
        topic = update_slot_state_topic(
            self._settings.firefly_interface_version, self._config.device_name
        )
        event_id = self._publish_with_new_event_id(topic, base_payload)
        self._record(
            EventType.UPDATE_SLOT_STATE_SENT,
            event_id=event_id,
            task_id=self.current_task_id,
            payload_json={"event-id": event_id, **base_payload},
        )
        self.pending_command = PendingCommand(
            command_type=CommandType.UPDATE_SLOT_STATE,
            event_id=event_id,
            base_payload=base_payload,
            topic=topic,
            timeout_ms=timeout_ms,
            max_retries=self._settings.ack_max_retries,
            task_id=self.current_task_id,
            result_future=future,
        )
        self._arm_command_timeout(event_id, timeout_ms)
        self._set_state(StateMachine.WAITING_ACK)

    def _handle_submit_update_all_slots(self, message: dict[str, Any]) -> None:
        future: Future = message["result_future"]
        timeout_ms: int = message.get("timeout_ms") or self._settings.ack_timeout_ms

        if not self._ready_for_command(future, StateMachine.ACTIVE):
            return

        base_payload: dict[str, Any] = {
            "task-id": self.current_task_id,
            "to-state": message["to_state"],
            "pattern": message.get("pattern", 0),
            "pattern-value": message.get("pattern_value", 0),
        }
        topic = update_all_slots_topic(
            self._settings.firefly_interface_version, self._config.device_name
        )
        event_id = self._publish_with_new_event_id(topic, base_payload)
        self._record(
            EventType.UPDATE_ALL_SLOTS_SENT,
            event_id=event_id,
            task_id=self.current_task_id,
            payload_json={"event-id": event_id, **base_payload},
        )
        self.pending_command = PendingCommand(
            command_type=CommandType.UPDATE_ALL_SLOTS,
            event_id=event_id,
            base_payload=base_payload,
            topic=topic,
            timeout_ms=timeout_ms,
            max_retries=self._settings.ack_max_retries,
            task_id=self.current_task_id,
            result_future=future,
        )
        self._arm_command_timeout(event_id, timeout_ms)
        self._set_state(StateMachine.WAITING_ACK)

    def _handle_submit_reinitialize(self, message: dict[str, Any]) -> None:
        future: Future = message["result_future"]
        timeout_ms: int = message.get("timeout_ms") or self._settings.ack_timeout_ms

        if not self._ready_for_command(future, StateMachine.IDLE):
            return
        if not self._config.init_slots and not self._config.alt_slots:
            _fail_future(
                future,
                CommandFailure(
                    event_id="",
                    error_code="not_configured",
                    error_description="Device has no slots configured.",
                ),
            )
            return
        self._start_init_slots_command(timeout_ms=timeout_ms, future=future)

    def _handle_submit_load_slots(self, message: dict[str, Any]) -> None:
        future: Future = message["result_future"]
        timeout_ms: int = message.get("timeout_ms") or self._settings.ack_timeout_ms

        if not self._ready_for_command(future, StateMachine.IDLE):
            return

        layouts, commit = message["prepare_slots"]()
        self._start_init_slots_command(timeout_ms=timeout_ms, future=future, layouts=layouts)
        assert self.pending_command is not None
        self.pending_command.accept_layout = self._accept_layout(layouts, commit)

    def _accept_layout(self, layouts: SlotLayouts, commit: Callable[[], None]) -> Callable[[], None]:
        def accept() -> None:
            commit()
            self._config = replace(self._config, init_slots=layouts.main, alt_slots=layouts.alt)
        return accept

    def _handle_task_operation(self, message: dict[str, Any]) -> None:
        future: Future = message["result_future"]
        if not self._ready_for_command(future, StateMachine.ACTIVE):
            return
        command = CommandType(message["type"])
        accept = None
        payload: dict[str, Any] = {}
        if command is CommandType.EXTEND:
            layouts, commit = message["prepare_slots"]()
            old_main, old_alt = self._config.init_slots, self._config.alt_slots
            if layouts.main[:len(old_main)] != old_main or layouts.alt[:len(old_alt)] != old_alt:
                raise ConflictError("Stored layout differs from the active task.", error_code="layout_changed")
            delta = SlotLayouts(layouts.main[len(old_main):], layouts.alt[len(old_alt):])
            if not (delta.main or delta.alt):
                raise ValidationFailedError("No slots to append.", error_code="empty_slots_list")
            payload = {"task-id": self.current_task_id, **delta.explicit()}
            topic_fn = extend_slots_topic
            accept = self._accept_layout(layouts, commit)
        elif command is CommandType.SUBSLOT:
            slot = message["slot"]
            bottom = next((s for s in self._config.init_slots if s.slot_inx == slot["bottom-slot-inx"]), None)
            if bottom is None:
                raise ValidationFailedError("Bottom slot not present in active task.", error_code="invalid_subslot")
            levels = {s.ch_segm: abs(s.last_led_inx - s.first_led_inx) + 1
                      for s in self._config.registration_segments if s.channel == bottom.channel}
            if bottom.ch_segm + 1 not in levels or len(set(levels.values())) != 1:
                raise ValidationFailedError("Projection requires equal-length levels and an upper segment.",
                                            error_code="invalid_subslot")
            for side in ("bottom", "top"):
                start, count = slot[f"{side}-init"], slot[f"{side}-num-leds"]
                if start and (not count or start + count - 1 > bottom.num_leds):
                    raise ValidationFailedError(f"{side} highlight exceeds the slot.", error_code="invalid_subslot")
            payload = {"task-id": self.current_task_id, "slot": slot}
            if message.get("alt_slot"):
                alt = message["alt_slot"]
                if not any(s.slot_inx == alt.slot_inx for s in self._config.alt_slots):
                    raise ValidationFailedError("Alternative slot not in active task.", error_code="invalid_subslot")
                payload["alt-slot"] = alt.model_dump(by_alias=True)
            topic_fn = update_subslot_topic
        else:
            topic_fn = release_slots_topic
        topic = topic_fn(self._settings.firefly_interface_version, self._config.device_name)
        timeout = message.get("timeout_ms") or self._settings.ack_timeout_ms
        event_id = self._publish_with_new_event_id(topic, payload)
        self._record(command.value + "_sent", event_id, task_id=self.current_task_id,
                     payload_json={"event-id": event_id, **payload})
        self.pending_command = PendingCommand(command, event_id, payload, topic, timeout,
                                              self._settings.ack_max_retries, task_id=self.current_task_id,
                                              result_future=future, accept_layout=accept)
        self._arm_command_timeout(event_id, timeout)
        self._set_state(StateMachine.WAITING_ACK)

    def _handle_reset(self, message: dict[str, Any]) -> None:
        """§5.3 Hard reset: fire-and-forget MQTT publish + session wipe."""
        future: Future = message["result_future"]
        # Cancel any pending command, fail its caller with device_resetting.
        if self.pending_command and self.pending_command.result_future is not None:
            _fail_future(
                self.pending_command.result_future,
                CommandFailure(
                    event_id=self.pending_command.event_id,
                    error_code="device_resetting",
                    error_description=(
                        "Operator triggered a hard reset; in-flight command aborted."
                    ),
                ),
            )
        self._clear_session()
        # Publish the empty reset payload. Generate an event_id for log
        # traceability only (no ACK is expected).
        event_id = str(uuid.uuid4())
        topic = reset_topic(
            self._settings.firefly_interface_version, self._config.device_name
        )
        self._publish(topic, {})
        self._record(EventType.RESET_SENT, event_id=event_id, payload_json={})
        status = ActorStatus.OFFLINE if self._config.registration_segments else ActorStatus.AWAITING_SEGMENTS
        self._set_state(StateMachine.OFFLINE, status)
        _complete_future(future, CommandSuccess(event_id=event_id))

    def _handle_segments_changed(self, message: dict[str, Any]) -> None:
        config: DeviceConfig = message["config"]
        if bool(self._config.registration_segments) == bool(config.registration_segments):
            return
        self._config = config
        if config.registration_segments:
            self._set_state(StateMachine.OFFLINE, ActorStatus.UNKNOWN)
            self._arm_watchdog()
        else:
            self._fail_pending(CommandFailure(
                event_id=self.pending_command.event_id if self.pending_command else "",
                error_code="awaiting_segments",
                error_description="No segments configured for this device.",
            ))
            self._clear_session()
            self._set_state(StateMachine.OFFLINE, ActorStatus.AWAITING_SEGMENTS)

    def _handle_get_snapshot(self, _message: dict[str, Any]) -> dict[str, Any]:
        return {
            "device_id": self._config.device_id,
            "device_name": self._config.device_name,
            "fsm": self.fsm.value,
            "status": self.status.value,
            "current_task_id": self.current_task_id,
            "pending_command_type": (
                self.pending_command.command_type.value
                if self.pending_command is not None
                else None
            ),
            "pending_event_id": (
                self.pending_command.event_id if self.pending_command is not None else None
            ),
            "pending_retry_count": (
                self.pending_command.retry_count if self.pending_command is not None else None
            ),
            "firmware_version": self.firmware_version,
            "mac_address": self.mac_address,
            "registered_at": self.registered_at,
            "last_keepalive_at": self.last_keepalive_at,
            "telemetry": self.telemetry.model_dump() if self.telemetry is not None else None,
            "slot_states": dict(self.slot_states),
            "alt_slot_states": dict(self.alt_slot_states),
            "subslot": self.subslot,
        }

    # ----------------------------------------------------- helpers (commands) ----

    def _ready_for_command(self, future: Future, required: StateMachine) -> bool:
        if self.fsm is required:
            return True
        if self.pending_command is not None:
            code, reason = "command_pending", "Another command is waiting for ACK."
        elif self.status is ActorStatus.REGISTER_ERROR:
            code, reason = "register_error", "Device registration failed."
        elif self.status is ActorStatus.AWAITING_SEGMENTS:
            code, reason = "awaiting_segments", "No segments configured for this device."
        elif self.fsm is StateMachine.ACTIVE:
            code, reason = "task_active", "Cannot start a new task while a task is active."
        elif self.fsm is StateMachine.IDLE:
            code, reason = "no_active_task", "Device is registered but has no active task."
        else:
            code, reason = "device_offline", "A successful device registration is required."
        _fail_future(future, CommandFailure(event_id="", error_code=code, error_description=reason))
        return False

    def _start_init_slots_command(
        self,
        *,
        timeout_ms: int,
        future: Future | None = None,
        layouts: SlotLayouts | None = None,
    ) -> None:
        task_id = str(uuid.uuid4())
        layouts = layouts or SlotLayouts(self._config.init_slots, self._config.alt_slots)
        compact = layouts.compact(self._config.registration_segments)
        base_payload = {"task-id": task_id, **(compact if compact is not None else
                        {"num-slots": len(layouts.main), **layouts.explicit()})}
        topic = (compact_slots_topic if compact is not None else init_slots_topic)(
            self._settings.firefly_interface_version, self._config.device_name
        )
        event_id = self._publish_with_new_event_id(topic, base_payload)
        self._record(
            "init_slots_compact_sent" if compact is not None else EventType.INIT_SLOTS_SENT,
            event_id=event_id,
            task_id=task_id,
            payload_json={"event-id": event_id, **base_payload},
        )
        self.pending_command = PendingCommand(
            command_type=CommandType.INIT_SLOTS,
            event_id=event_id,
            base_payload=base_payload,
            topic=topic,
            timeout_ms=timeout_ms,
            max_retries=self._settings.ack_max_retries,
            task_id=task_id,
            result_future=future,
        )
        self._arm_command_timeout(event_id, timeout_ms)
        self._set_state(StateMachine.WAITING_ACK)

    def _apply_slot_state_changes(self, pending: PendingCommand) -> None:
        if pending.base_payload.get("turn-off-rest") or pending.command_type in (CommandType.SUBSLOT, CommandType.UPDATE_ALL_SLOTS):
            self.slot_states.clear()
            self.alt_slot_states.clear()
            self.subslot = None
        if pending.command_type in (CommandType.UPDATE_SLOT_STATE, CommandType.SUBSLOT):
            alternates = pending.base_payload.get("alt-slots", [])
            if pending.command_type is CommandType.SUBSLOT:
                self.subslot = pending.base_payload["slot"]
                if "alt-slot" in pending.base_payload:
                    alternates = [pending.base_payload["alt-slot"]]
            for states, entries in ((self.slot_states, pending.base_payload.get("slots", [])),
                                    (self.alt_slot_states, alternates)):
                for slot in entries:
                    states[slot["slot-inx"]] = {"to_state": slot["to-state"], "pattern": slot["pattern"],
                                                "pattern_value": slot["pattern-value"]}
        elif pending.command_type is CommandType.UPDATE_ALL_SLOTS:
            entry = {
                "to_state": pending.base_payload.get("to-state"),
                "pattern": pending.base_payload.get("pattern"),
                "pattern_value": pending.base_payload.get("pattern-value"),
            }
            for s in self._config.init_slots:
                self.slot_states[int(s.slot_inx)] = dict(entry)
            for s in self._config.alt_slots:
                self.alt_slot_states[s.slot_inx] = dict(entry)

    def _fail_pending(self, failure: CommandFailure) -> None:
        pending = self.pending_command
        if pending is None:
            return
        if pending.result_future is not None:
            _fail_future(pending.result_future, failure)
        self.pending_command = None


# ----------------------------------------------------- module helpers ----


def _complete_future(future: Future, value: Any) -> None:
    if not future.done():
        future.set_result(value)


def _fail_future(future: Future, failure: CommandFailure) -> None:
    if not future.done():
        future.set_result(failure)


def _safe_tell(actor_ref: pykka.ActorRef, message: dict[str, Any]) -> None:
    """Tell an actor, swallowing errors if the actor is already stopped."""
    try:
        actor_ref.tell(message)
    except pykka.ActorDeadError:
        pass


# Dispatch table; declared at module scope so it isn't rebuilt on every
# message.
_DISPATCH: dict[str, Any] = {
    "release_slots": FireflyDeviceActor._handle_task_operation,
    "extend_slots": FireflyDeviceActor._handle_task_operation,
    "update_subslot": FireflyDeviceActor._handle_task_operation,
    "segments_changed": FireflyDeviceActor._handle_segments_changed,
    "register_request": FireflyDeviceActor._handle_register_request,
    "ack": FireflyDeviceActor._handle_ack,
    "error": FireflyDeviceActor._handle_error,
    "keepalive": FireflyDeviceActor._handle_keepalive,
    "watchdog_fired": FireflyDeviceActor._handle_watchdog_fired,
    "command_timeout": FireflyDeviceActor._handle_command_timeout,
    "submit_update_slot_state": FireflyDeviceActor._handle_submit_update_slot_state,
    "submit_update_all_slots": FireflyDeviceActor._handle_submit_update_all_slots,
    "submit_reinitialize": FireflyDeviceActor._handle_submit_reinitialize,
    "submit_load_slots": FireflyDeviceActor._handle_submit_load_slots,
    "reset": FireflyDeviceActor._handle_reset,
    "get_snapshot": FireflyDeviceActor._handle_get_snapshot,
}
