"""Coordinate up to two armband sources and fan out samples to subscribers."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any, Literal

from myopyc.devices.adapter import DlMyoSource
from myopyc.devices.model import DeviceInfo, SampleBatch, unique_key
from myopyc.devices.simulator import SimulatedSource
from myopyc.streams.schema import StreamKind

log = logging.getLogger(__name__)

DeviceState = Literal[
    "idle", "connecting", "streaming", "reconnecting", "stopping", "stopped", "error"
]
SampleFn = Callable[[SampleBatch], None]

MAX_DEVICES = 2


class DeviceManager:
    """Own the live sources, their status and the subscriber fan-out."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sources: dict[str, Any] = {}
        self._info: dict[str, DeviceInfo] = {}
        self._state: dict[str, DeviceState] = {}
        self._detail: dict[str, str | None] = {}
        self._battery: dict[str, int | None] = {}
        self._counts: dict[str, dict[StreamKind, int]] = {}
        self._subscribers: list[SampleFn] = []

    # ------------------------------------------------------------------ accessors
    @property
    def keys(self) -> list[str]:
        with self._lock:
            return list(self._info)

    def info(self, key: str) -> DeviceInfo:
        return self._info[key]

    def state(self, key: str) -> DeviceState:
        return self._state.get(key, "idle")

    def detail(self, key: str) -> str | None:
        return self._detail.get(key)

    def battery(self, key: str) -> int | None:
        return self._battery.get(key)

    def counts(self, key: str) -> dict[StreamKind, int]:
        return dict(self._counts.get(key, {kind: 0 for kind in StreamKind}))

    def meta(self) -> dict[str, dict[str, Any]]:
        """Static device metadata for the session manifest."""

        with self._lock:
            return {
                key: {
                    "label": info.label,
                    "mac": info.mac,
                    "name": info.name,
                    "firmware": info.firmware,
                }
                for key, info in self._info.items()
            }

    def has(self, key: str) -> bool:
        return key in self._info

    # ------------------------------------------------------------------ wiring
    def subscribe(self, callback: SampleFn) -> None:
        # Guarded like every other shared-manager mutation: _emit() iterates a
        # copy of the subscriber list while device threads deliver batches.
        with self._lock:
            self._subscribers.append(callback)

    def _emit(self, batch: SampleBatch) -> None:
        with self._lock:
            # A source callback can arrive after remove() (e.g. DlMyoSource.stop()
            # timed out and the BLE thread is still delivering): skip the counts
            # update instead of re-inserting orphaned per-device state.
            if batch.device in self._sources:
                counts = self._counts.setdefault(batch.device, {kind: 0 for kind in StreamKind})
                counts[batch.kind] = counts.get(batch.kind, 0) + int(batch.data.size)
        for callback in list(self._subscribers):
            try:
                callback(batch)
            except Exception:
                log.exception("sample subscriber failed")

    def _on_status(self, key: str, state: str, detail: str | None) -> None:
        with self._lock:
            # Same removed-device guard as _emit(): a late status callback from
            # a still-running source thread must not resurrect state rows.
            if key not in self._sources:
                return
            self._state[key] = state  # type: ignore[assignment]
            self._detail[key] = detail
        log.info("%s: %s%s", key, state, f" ({detail})" if detail else "")

    def _on_battery(self, key: str, level: int) -> None:
        with self._lock:
            if key not in self._sources:
                return
            self._battery[key] = level

    def _register(self, info: DeviceInfo) -> None:
        with self._lock:
            self._info[info.key] = info
            self._state[info.key] = "idle"
            self._detail[info.key] = None
            self._battery[info.key] = None
            self._counts[info.key] = {kind: 0 for kind in StreamKind}

    def _unregister(self, key: str) -> None:
        with self._lock:
            self._sources.pop(key, None)
            self._info.pop(key, None)
            self._state.pop(key, None)
            self._detail.pop(key, None)
            self._battery.pop(key, None)
            self._counts.pop(key, None)

    # ------------------------------------------------------------------ device creation
    def add_simulated(self, label: str | None = None, *, mac: str | None = None) -> DeviceInfo:
        # The capacity check, registration and _sources write happen under one
        # lock hold: two concurrent adds could otherwise both pass the unlocked
        # MAX_DEVICES check (TOCTOU) and register a third device.
        with self._lock:
            if len(self._info) >= MAX_DEVICES:
                raise RuntimeError(f"at most {MAX_DEVICES} armbands can stream at once")
            label = label or f"Arm {len(self._info) + 1}"
            key = unique_key(label, set(self._info))
            info = DeviceInfo(
                key=key, label=label, mac=mac or f"SIM-{key.upper()}", name="Simulated Myo"
            )
            self._register(info)
            try:
                self._sources[key] = SimulatedSource(
                    info,
                    self._emit,
                    self._on_status,
                    seed=sum(ord(char) for char in key),
                    battery=self._on_battery,
                )
            except Exception:
                # Construction failed: roll back so no phantom entry occupies a
                # MAX_DEVICES slot (and remove() has nothing to stop).
                self._unregister(key)
                raise
            return info

    def add_ble(self, mac: str, label: str) -> DeviceInfo:
        # Same atomicity as add_simulated: check + register + _sources write
        # under one lock hold, racing neither the cap nor remove().
        with self._lock:
            if len(self._info) >= MAX_DEVICES:
                raise RuntimeError(f"at most {MAX_DEVICES} armbands can stream at once")
            key = unique_key(label, set(self._info))
            info = DeviceInfo(key=key, label=label, mac=mac, name="Myo")
            self._register(info)
            try:
                self._sources[key] = DlMyoSource(
                    info, self._emit, self._on_status, self._on_battery
                )
            except Exception:
                # Missing MAC / dl-myo extra: roll back so no phantom entry
                # occupies a MAX_DEVICES slot (and remove() has nothing to stop).
                self._unregister(key)
                raise
            return info

    # ------------------------------------------------------------------ lifecycle
    def start(self, key: str | None = None) -> None:
        keys = [key] if key else self.keys
        for device_key in keys:
            source = self._sources.get(device_key)
            if source is None:
                continue
            try:
                source.start()
            except Exception as exc:
                log.exception("could not start %s", device_key)
                self._on_status(device_key, "error", str(exc))

    def start_all(self) -> None:
        self.start()

    def stop(self, key: str | None = None) -> None:
        keys = [key] if key else self.keys
        for device_key in keys:
            source = self._sources.get(device_key)
            if source is None:
                continue
            try:
                source.stop()
            except Exception:
                log.exception("could not stop %s", device_key)

    def stop_all(self) -> None:
        self.stop()

    def remove(self, key: str) -> None:
        self.stop(key)
        with self._lock:
            self._sources.pop(key, None)
            self._info.pop(key, None)
            self._state.pop(key, None)
            self._detail.pop(key, None)
            self._battery.pop(key, None)
            self._counts.pop(key, None)
