"""CLI tests for the interactive device picker's selection-count guard."""

from __future__ import annotations

from myopyc.cli import _interactive_device_picker
from myopyc.config import AppConfig
from myopyc.devices.discovery import DiscoveredMyo


def _patch_discovery(monkeypatch, found: list[DiscoveredMyo]) -> None:
    async def fake_discover() -> list[DiscoveredMyo]:
        return found

    monkeypatch.setattr("myopyc.devices.discovery.discover_myos", fake_discover)
    monkeypatch.setattr(
        "myopyc.devices.discovery.merge_saved_bindings",
        lambda discovered, saved: discovered,
    )


def test_picker_rejects_more_than_max_devices(monkeypatch, capsys) -> None:
    """Selecting three armbands re-prompts instead of raising IndexError."""
    found = [
        DiscoveredMyo("aa:aa:00:00:00:01", "Myo L", connected=False),
        DiscoveredMyo("aa:aa:00:00:00:02", "Myo R", connected=False),
        DiscoveredMyo("aa:aa:00:00:00:03", "Myo X", connected=False),
    ]
    _patch_discovery(monkeypatch, found)
    answers = iter(["1 2 3", "1 2"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))

    devices = _interactive_device_picker(AppConfig())

    out = capsys.readouterr().out
    assert "you can select at most 2 armbands" in out
    assert devices == [
        ("aa:aa:00:00:00:01", "Left"),
        ("aa:aa:00:00:00:02", "Right"),
    ]


def test_picker_accepts_two_unbound_picks(monkeypatch, capsys) -> None:
    found = [
        DiscoveredMyo("aa:aa:00:00:00:01", "Myo L", connected=False),
        DiscoveredMyo("aa:aa:00:00:00:02", "Myo R", connected=False),
    ]
    _patch_discovery(monkeypatch, found)
    answers = iter(["1 2"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))

    devices = _interactive_device_picker(AppConfig())

    out = capsys.readouterr().out
    assert "you can select at most" not in out
    assert devices == [
        ("aa:aa:00:00:00:01", "Left"),
        ("aa:aa:00:00:00:02", "Right"),
    ]
