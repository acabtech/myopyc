"""Real Myo source built on the ``dl-myo`` package (dongleless BLE).

``dl-myo`` is an optional dependency (``pip install 'myopyc[hardware]'``). The
adapter runs ``dl-myo``'s asyncio client on a private thread so the Qt event
loop and the recorder never wait on Bluetooth.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from collections.abc import Callable

import numpy as np

from myopyc.devices.discovery import release_bluez_connection
from myopyc.devices.model import DeviceInfo, SampleBatch
from myopyc.streams.schema import (
    EMG_DTYPE,
    EVENT_DTYPE,
    EVENT_TYPE_IDS_BY_POSE_NAME,
    IMU_DTYPE,
    StreamKind,
)

log = logging.getLogger(__name__)

EmitFn = Callable[[SampleBatch], None]
StatusFn = Callable[[str, str, str | None], None]
BatteryFn = Callable[[str, int], None]

# Two consecutive ~200 Hz EMG samples per notification => 5 ms per sample.
_EMG_PERIOD_NS = 5_000_000

_INSTALL_HINT = (
    "dl-myo is not installed. Install the hardware extra: pip install 'myopyc[hardware]'"
)

# Reconnect policy for dropped BLE links. Kept as module-level defaults so the
# adapter's behavior is explicit, testable, and easy to tune in one place.
RECONNECT_BASE_DELAY_S = 2.0
RECONNECT_MAX_DELAY_S = 30.0
RECONNECT_BACKOFF_FACTOR = 2.0


def reconnect_delay_s(attempt: int) -> float:
    """Backoff delay for a 1-based reconnect attempt, capped at the policy max."""

    n = max(1, int(attempt))
    delay = RECONNECT_BASE_DELAY_S * (RECONNECT_BACKOFF_FACTOR ** (n - 1))
    return min(RECONNECT_MAX_DELAY_S, delay)


def dl_myo_available() -> bool:
    try:
        import myo  # noqa: F401
    except Exception:
        return False
    return True


class DlMyoSource:
    """Stream raw EMG and IMU from one physical Myo via ``dl-myo``."""

    def __init__(
        self,
        info: DeviceInfo,
        emit: EmitFn,
        status: StatusFn | None = None,
        battery: BatteryFn | None = None,
    ) -> None:
        if not info.mac:
            raise ValueError("a MAC address is required for a real Myo")
        if not dl_myo_available():
            raise RuntimeError(_INSTALL_HINT)
        self.info = info
        self._emit = emit
        self._status = status or (lambda *_: None)
        self._battery = battery or (lambda *_: None)
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_event: asyncio.Event | None = None
        self._stop_requested = False
        self._emg_seq = 0
        self._imu_seq = 0
        self._event_seq = 0
        # Last IMU quaternion, captured as the orientation payload for EVENT
        # rows (the classifier/motion notifications carry no orientation).
        self._last_orientation: tuple[float, float, float, float] | None = None

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            # A previous stop() timed out; don't silently no-op on a wedged thread.
            log.warning("Myo %s start ignored; BLE thread still alive", self.info.mac)
            self._status(self.info.key, "stopping", "previous stop did not finish")
            return
        self._stop_requested = False
        self._thread = threading.Thread(
            target=self._thread_main, name=f"myo-{self.info.key}", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_requested = True
        loop = self._loop
        stop_event = self._stop_event
        if loop and stop_event and loop.is_running():
            loop.call_soon_threadsafe(stop_event.set)
        if self._thread:
            self._thread.join(timeout=8.0)
            if self._thread.is_alive():
                # Thread survived the join timeout; report the wedged state
                # instead of claiming "stopped" (start() would no-op anyway).
                log.warning("Myo %s BLE thread did not stop within timeout", self.info.mac)
                self._status(self.info.key, "stopping", "stop timed out; BLE thread still running")
                return
        self._status(self.info.key, "stopped", None)

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    # ------------------------------------------------------------------ thread
    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        # Create the stop event up front (not after a successful setup): stop()
        # must be able to wake the thread even while it is still inside
        # discovery/connect retry loops, before _session() ever reaches
        # ``await self._stop_event.wait()``.
        self._stop_event = asyncio.Event()
        try:
            attempt = 0
            while not self._stop_requested:
                try:
                    streamed = loop.run_until_complete(self._session())
                    if self._stop_requested or streamed:
                        break
                    # Session ended without streaming and without an exception.
                    # Treat as a transient failure so we do not spin hot.
                    raise RuntimeError("session ended before streaming")
                except Exception as exc:
                    if self._stop_requested:
                        break
                    attempt += 1
                    delay = reconnect_delay_s(attempt)
                    log.warning(
                        "Myo %s dropped (%s); reconnecting in %.0fs (attempt %d)",
                        self.info.mac,
                        exc,
                        delay,
                        attempt,
                    )
                    self._status(self.info.key, "reconnecting", str(exc))
                    self._sleep_before_reconnect(delay)
        finally:
            self._loop = None
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            finally:
                loop.close()

    def _sleep_before_reconnect(self, delay_s: float) -> None:
        """Wait before retrying, but wake promptly when stop is requested."""

        deadline = time.monotonic() + max(0.0, delay_s)
        while not self._stop_requested:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.25, remaining))

    async def _stoppable_sleep(self, delay_s: float) -> None:
        """Await ``delay_s`` inside the session loop, but wake on stop.

        ``stop()`` sets the loop's stop event via ``call_soon_threadsafe``; a
        plain ``asyncio.sleep`` would ignore it, keeping the thread inside
        discovery/connect retries (and later streaming) after stop() reported
        the device as stopped. Raises ``RuntimeError`` so the retry loop and
        the reconnect loop unwind promptly and the join in ``stop()`` succeeds.
        """

        stop_event = self._stop_event
        if stop_event is None:  # pragma: no cover - defensive
            await asyncio.sleep(delay_s)
            return
        wait_task = asyncio.ensure_future(stop_event.wait())
        sleep_task = asyncio.ensure_future(asyncio.sleep(delay_s))
        try:
            await asyncio.wait(
                {wait_task, sleep_task},
                timeout=delay_s,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            wait_task.cancel()
            sleep_task.cancel()
        if self._stop_requested:
            raise RuntimeError(f"Myo {self.info.mac} stop requested during setup")

    async def _session(self) -> bool:
        """Run one connect/stream session.

        Returns ``True`` when the stream reached the healthy streaming state at
        least once. The reconnect loop uses this to distinguish "dropped after a
        good session" from "never connected", while still retrying in both cases.
        """
        from myo import Myo, MyoClient
        from myo.types import (
            AggregatedData,
            ClassifierEvent,
            ClassifierMode,
            EMGData,
            EMGMode,
            FVData,
            IMUData,
            IMUMode,
            MotionEvent,
            SleepMode,
        )

        source = self

        class Client(MyoClient):
            async def on_classifier_event(self, ce: ClassifierEvent) -> None:
                source._on_classifier_event(ce)

            async def on_aggregated_data(self, ad: AggregatedData) -> None:
                return None

            async def on_emg_data(self, emg: EMGData) -> None:
                source._on_emg(emg)

            async def on_emg_data_aggregated(self, eds) -> None:
                return None

            async def on_fv_data(self, fvd: FVData) -> None:
                return None

            async def on_imu_data(self, imu: IMUData) -> None:
                source._on_imu(imu)

            async def on_motion_event(self, me: MotionEvent) -> None:
                return None

        self._status(self.info.key, "connecting", self.info.mac)
        myo = await Myo.with_mac(self.info.mac)
        if myo is None:
            # A paired Myo that BlueZ already holds a connection to stops
            # advertising, so the discovery scan never sees it. Ask BlueZ to
            # release the connection, then retry discovery patiently: the
            # armband may be asleep and only resumes advertising after it
            # wakes (movement) or a few seconds after being disconnected.
            await self._release_bluez_connection()
            self._status(self.info.key, "connecting", "retrying discovery")
            for attempt in range(5):
                # Stop-aware wait: a stop request during discovery must abort
                # the retry loop instead of leaving the thread scanning (and
                # later streaming) after stop() already reported "stopped".
                if self._stop_requested:
                    return False
                await self._stoppable_sleep(3.0)
                myo = await Myo.with_mac(self.info.mac)
                if myo is not None:
                    break
                self._status(self.info.key, "connecting", f"discovery retry {attempt + 2}/6")
        if myo is None:
            raise RuntimeError(f"Myo {self.info.mac} not found")

        client = Client()
        client.m = myo
        # An armband that was just disconnected by BlueZ (or woken from sleep)
        # often refuses the first connection attempt; bleak surfaces this as a
        # connect TimeoutError. Retry patiently before giving up.
        last_connect_error: Exception | None = None
        for attempt in range(3):
            try:
                await client.connect()
                last_connect_error = None
                break
            except TimeoutError as exc:
                last_connect_error = exc
                self._status(self.info.key, "connecting", f"connect retry {attempt + 1}/3")
                # Stop-aware wait, as in the discovery retry loop above.
                if self._stop_requested:
                    raise RuntimeError(f"Myo {self.info.mac} stop requested") from exc
                await self._stoppable_sleep(3.0)
        if last_connect_error is not None:
            raise RuntimeError(
                f"Myo {self.info.mac} connect failed: {last_connect_error}"
            ) from last_connect_error
        try:
            await client.setup(
                classifier_mode=ClassifierMode.ENABLED,
                emg_mode=EMGMode.SEND_RAW,
                imu_mode=IMUMode.SEND_DATA,
            )
            # Keep-alive: never let the armband sleep while we stream, so a
            # stationary arm doesn't silently kill the session mid-record.
            try:
                await client.set_sleep_mode(SleepMode.NEVER_SLEEP)
            except Exception:
                log.debug("could not set NEVER_SLEEP for %s", self.info.mac, exc_info=True)
            await client.start()

            battery_task = asyncio.create_task(self._battery_loop(client))
            self._status(self.info.key, "streaming", "raw EMG + IMU")
            assert self._stop_event is not None
            await self._stop_event.wait()
            battery_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await battery_task
            self._status(self.info.key, "stopping", None)
            return True
        finally:
            # Restore normal sleep behaviour before disconnecting.
            with contextlib.suppress(Exception):
                await client.set_sleep_mode(SleepMode.NORMAL)
            try:
                await client.stop()
            except Exception:
                log.debug("stop() failed for %s", self.info.mac, exc_info=True)
            await client.disconnect()

    # ------------------------------------------------------------------ bluez

    async def _release_bluez_connection(self) -> bool:
        """Disconnect an OS-level (BlueZ) connection to this Myo.

        When a paired armband is connected by the OS (e.g. after pairing with
        bluetoothctl), it stops advertising and ``dl-myo``'s discovery scan
        cannot find it. Asking BlueZ to disconnect via D-Bus lets the device
        resume advertising so a normal connect can proceed.
        """
        return await release_bluez_connection(self.info.mac or "")

    # ------------------------------------------------------------------ battery
    async def _battery_loop(self, client) -> None:
        """Report the battery level, then re-read it every ~60 s.

        Runs as a background task next to the stream loop so a slow/failing
        battery read can never block EMG/IMU delivery. A failed read keeps the
        previously reported level rather than blanking the UI.
        """

        while True:
            try:
                level = await client.battery_level()
                self._battery(self.info.key, int(level))
            except Exception:
                log.debug("battery level unavailable for %s", self.info.mac, exc_info=True)
            await asyncio.sleep(60.0)

    # ------------------------------------------------------------------ decoding
    def _on_emg(self, emg) -> None:
        t_ns = time.monotonic_ns()
        rows = np.empty(2, dtype=EMG_DTYPE)
        # Each notification carries two consecutive 200 Hz samples; the packet
        # arrives after sample2, so stamp sample1 one period earlier and keep
        # rows monotonically ordered within the packet.
        rows["t_ns"] = (t_ns - _EMG_PERIOD_NS, t_ns)
        rows["seq"] = (self._emg_seq, self._emg_seq + 1)
        for channel in range(8):
            rows[f"ch{channel + 1}"] = (emg.sample1[channel], emg.sample2[channel])
        self._emg_seq += 2
        self._emit(SampleBatch(self.info.key, StreamKind.EMG, rows))

    def _on_imu(self, imu) -> None:
        row = np.empty(1, dtype=IMU_DTYPE)
        row["t_ns"] = time.monotonic_ns()
        row["seq"] = self._imu_seq
        row["qw"] = imu.orientation.w
        row["qx"] = imu.orientation.x
        row["qy"] = imu.orientation.y
        row["qz"] = imu.orientation.z
        row["ax"], row["ay"], row["az"] = imu.accelerometer
        row["gx"], row["gy"], row["gz"] = imu.gyroscope
        self._last_orientation = (
            float(row["qw"][0]),
            float(row["qx"][0]),
            float(row["qy"][0]),
            float(row["qz"][0]),
        )
        self._imu_seq += 1
        self._emit(SampleBatch(self.info.key, StreamKind.IMU, row))

    # ------------------------------------------------------------------ events
    def _on_classifier_event(self, ce) -> None:
        """Decode a classifier notification into an EVENT batch, if it is a pose.

        Only ``POSE`` events map to the recorded gesture vocabulary; arm
        sync/unlock/status events are noise for downstream analysis and are
        dropped. Unknown pose names (new firmware) also drop rather than
        recording a misleading code.
        """
        from myo.types import ClassifierEventType

        if ce.t is not ClassifierEventType.POSE:
            return
        row = np.empty(1, dtype=EVENT_DTYPE)
        row["t_ns"] = time.monotonic_ns()
        row["seq"] = self._event_seq
        type_id = EVENT_TYPE_IDS_BY_POSE_NAME.get(ce.pose.name)
        if type_id is None:
            log.debug("unmapped pose %s from %s; dropping", ce.pose.name, self.info.mac)
            return
        row["type"] = type_id
        if self._last_orientation is not None:
            row["ow"], row["ox"], row["oy"], row["oz"] = self._last_orientation
        else:
            # Identity quaternion: no IMU sample seen yet. All four payload
            # fields are set explicitly — the row buffer is np.empty, so any
            # field left untouched would carry uninitialized memory.
            row["ow"] = 1.0
            row["ox"] = 0.0
            row["oy"] = 0.0
            row["oz"] = 0.0
        self._event_seq += 1
        self._emit(SampleBatch(self.info.key, StreamKind.EVENT, row))
