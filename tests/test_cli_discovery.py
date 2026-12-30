"""CLI tests for the non-interactive record auto-discovery device cap."""

from __future__ import annotations

from myopyc.cli import _discover_ble_devices
from myopyc.config import AppConfig
from myopyc.devices.discovery import DiscoveredMyo


def _patch_discovery(monkeypatch, found: list[DiscoveredMyo], released: list[str]) -> None:
    async def fake_discover() -> list[DiscoveredMyo]:
        return found

    async def fake_release(mac: str) -> bool:
        released.append(mac)
        return True

    monkeypatch.setattr("myopyc.devices.discovery.discover_myos", fake_discover)
    monkeypatch.setattr("myopyc.devices.discovery.release_bluez_connection", fake_release)


def test_discovery_caps_devices_at_max(monkeypatch, capsys) -> None:
    """Only the first MAX_DEVICES armbands connect; extras are skipped.

    Regression test for issue #68: the full discovery list used to reach
    DeviceManager.add_ble, whose RuntimeError aborted `myopyc record` after
    the BlueZ release side effects had already run for every found device.
    """
    macs = [f"aa:aa:00:00:00:0{i}" for i in range(1, 4)]
    found = [DiscoveredMyo(mac, f"Myo {i}", connected=True) for i, mac in enumerate(macs, 1)]
    released: list[str] = []
    _patch_discovery(monkeypatch, found, released)
    monkeypatch.setattr("myopyc.cli.time.sleep", lambda _s: None)

    devices = _discover_ble_devices(AppConfig())

    err = capsys.readouterr().err
    assert "skipping 1 of 3 discovered armbands" in err
    assert "at most 2 armbands can stream at once" in err
    assert devices == [
        (macs[0], "Left"),
        (macs[1], "Right"),
    ]
    # Side effects only for the kept armbands: the extra one is never released.
    assert released == macs[:2]


def test_discovery_keeps_everything_under_cap(monkeypatch, capsys) -> None:
    """Two or fewer discovered armbands connect with no truncation notice."""
    macs = ["aa:aa:00:00:00:01", "aa:aa:00:00:00:02"]
    found = [DiscoveredMyo(mac, f"Myo {i}", connected=False) for i, mac in enumerate(macs, 1)]
    released: list[str] = []
    _patch_discovery(monkeypatch, found, released)

    devices = _discover_ble_devices(AppConfig())

    assert capsys.readouterr().err == ""
    assert devices == [
        (macs[0], "Left"),
        (macs[1], "Right"),
    ]
    assert released == []
