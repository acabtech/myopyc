"""CLI tests for ``myopyc record`` duration flags and exit codes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from myopyc.cli import build_parser, main
from myopyc.config import AppConfig


@pytest.mark.parametrize(("flag", "value"), [("--max-seconds", "0"), ("--seconds", "-1")])
def test_record_rejects_non_positive_seconds(flag: str, value: str, tmp_path: Path, capsys) -> None:
    code = main(["record", flag, value, "--simulate", "1", "--output-dir", str(tmp_path)])
    assert code == 2
    err = capsys.readouterr().err
    assert "--max-seconds must be a positive number of seconds" in err


def test_record_accepts_max_seconds_flag(tmp_path: Path, capsys, monkeypatch) -> None:
    # Avoid long sleeps: a strictly increasing fake clock means the recording
    # deadline can never survive a second loop check, regardless of how many
    # calls the simulator/manager consume before the deadline is computed.
    calls = {"n": 0}

    def fake_monotonic() -> float:
        value = float(calls["n"])
        calls["n"] += 1
        return value

    monkeypatch.setattr("myopyc.cli.time.monotonic", fake_monotonic)
    monkeypatch.setattr("myopyc.cli.time.sleep", lambda _s: None)

    code = main(
        [
            "record",
            "--max-seconds",
            "0.5",
            "--simulate",
            "1",
            "--output-dir",
            str(tmp_path),
        ]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "recording 0.5s to" in out
    # The summary JSON is pretty-printed after the human lines: raw-decode the
    # first object that starts after the "recording ..." line.
    summary_start = out.index("{")
    summary, _ = json.JSONDecoder().raw_decode(out[summary_start:])
    assert summary["status"] == "stopped"


def test_record_honors_explicit_zero_flush_interval(tmp_path: Path, monkeypatch) -> None:
    """`--flush-interval 0` is an explicit value, not a missing one."""

    calls = {"n": 0}

    def fake_monotonic() -> float:
        value = float(calls["n"])
        calls["n"] += 1
        return value

    monkeypatch.setattr("myopyc.cli.time.monotonic", fake_monotonic)
    monkeypatch.setattr("myopyc.cli.time.sleep", lambda _s: None)

    def fake_load_config() -> AppConfig:
        config = AppConfig()
        config.recorder.flush_interval_s = 7.0
        return config

    monkeypatch.setattr("myopyc.cli.load_config", fake_load_config)

    from myopyc.recorder.writer import SessionRecorder

    real_recorder = SessionRecorder
    captured: dict[str, Any] = {}

    def capture_recorder(*args: Any, **kwargs: Any) -> Any:
        captured.update(kwargs)
        return real_recorder(*args, **kwargs)

    monkeypatch.setattr("myopyc.recorder.writer.SessionRecorder", capture_recorder)

    code = main(
        [
            "record",
            "--max-seconds",
            "0.5",
            "--simulate",
            "1",
            "--output-dir",
            str(tmp_path),
            "--flush-interval",
            "0",
        ]
    )
    assert code == 0
    assert captured["flush_interval_s"] == 0.0


@pytest.mark.parametrize("command", ["record", "gui"])
@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("AA:BB:CC", "--ble expects MAC=label"),
        ("=Left", "invalid --ble value"),
        ("AA:BB=", "invalid --ble value"),
    ],
)
def test_invalid_ble_value_is_argparse_error(
    command: str, value: str, message: str, capsys
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main([command, "--ble", value])

    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "usage:" in err
    assert "argument --ble:" in err
    assert message in err


def test_ble_values_are_converted_during_parsing() -> None:
    args = build_parser().parse_args(
        ["record", "--ble", "AA:BB=Left", "--ble", "CC:DD=Right=2", "--simulate", "1"]
    )
    assert args.ble == [("AA:BB", "Left"), ("CC:DD", "Right=2")]


# ---------------------------------------------------------------- issue #30


def test_gui_only_flags_allowed_without_subcommand(monkeypatch) -> None:
    """`myopyc --simulate ...` defaults to gui instead of aborting on parse."""

    captured: dict[str, Any] = {}

    def fake_gui(args) -> int:
        captured.update(vars(args))
        return 0

    monkeypatch.setattr("myopyc.cli._cmd_gui", fake_gui)

    code = main(["--simulate", "1", "--ble", "AA:BB=Left", "--debug"])

    assert code == 0
    assert captured["simulate"] == 1
    assert captured["ble"] == [("AA:BB", "Left")]
    assert captured["debug"] is True
    assert captured["func"].__name__ == "fake_gui"


def test_bare_simulate_flag_means_one_device(monkeypatch) -> None:
    captured: dict[str, Any] = {}
    monkeypatch.setattr("myopyc.cli._cmd_gui", lambda args: captured.update(vars(args)) or 0)

    assert main(["--simulate"]) == 0
    assert captured["simulate"] == 1


def test_unknown_args_still_rejected_without_subcommand() -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--definitely-not-a-flag"])
    assert excinfo.value.code == 2


def test_unknown_args_still_rejected_on_subcommand(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["sessions", "--definitely-not-a-flag"])
    assert excinfo.value.code == 2


# ---------------------------------------------------------------- issue #38


@pytest.mark.parametrize(
    ("argv", "command"),
    [
        (["inspect", "session", "--debug"], "inspect"),
        (["inspect", "--debug", "session"], "inspect"),
        (["export", "session", "--debug"], "export"),
        (["export", "--debug", "session"], "export"),
        (["sessions", "--debug"], "sessions"),
        (["devices", "--debug"], "devices"),
        (["gui", "--debug"], "gui"),
        (["record", "--debug"], "record"),
    ],
)
def test_debug_flag_accepted_on_all_subcommands(argv: list[str], command: str) -> None:
    args = build_parser().parse_args(argv)
    assert args.debug is True
    assert args.command == command


def test_debug_defaults_false_on_non_gui_subcommands() -> None:
    args = build_parser().parse_args(["sessions"])
    assert args.debug is False


def test_sessions_expands_user_in_output_dir(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """#44: `sessions` expands `~` in output_dir like `record` does."""
    monkeypatch.setenv("HOME", str(tmp_path))
    main(["sessions", "--output-dir", "~/nonexistent-sessions"])
    out = capsys.readouterr().out
    assert "~" not in out
    assert str(tmp_path / "nonexistent-sessions") in out


# ---------------------------------------------------------------- issue #68


class _FakeManager:
    """Records add_ble calls so the CLI device cap can be asserted."""

    def __init__(self) -> None:
        self.added: list[tuple[str, str]] = []

    @property
    def keys(self) -> list[str]:
        return [f"arm{i}" for i in range(len(self.added))]

    def add_ble(self, mac: str, label: str) -> None:
        self.added.append((mac, label))

    def add_simulated(self, label: str | None = None, **_kwargs: Any) -> None:
        self.added.append((f"SIM-{len(self.added)}", label or f"Arm {len(self.added) + 1}"))

    def meta(self) -> dict[str, dict[str, str]]:
        return {
            f"arm{i}": {"label": label, "mac": mac} for i, (mac, label) in enumerate(self.added)
        }

    def subscribe(self, _callback: Any) -> None:
        pass

    def start_all(self) -> None:
        pass

    def stop_all(self) -> None:
        pass


def test_record_caps_ble_list_at_max_devices(tmp_path: Path, monkeypatch, capsys) -> None:
    """An oversized --ble list is truncated to MAX_DEVICES, not a traceback.

    Before #68 the third add_ble raised RuntimeError uncaught, aborting
    `record` after the first two devices had already been registered.
    """
    monkeypatch.setattr("myopyc.devices.manager.DeviceManager", _FakeManager)
    calls = {"n": 0}

    def fake_monotonic() -> float:
        value = float(calls["n"])
        calls["n"] += 1
        return value

    monkeypatch.setattr("myopyc.cli.time.monotonic", fake_monotonic)
    monkeypatch.setattr("myopyc.cli.time.sleep", lambda _s: None)

    code = main(
        [
            "record",
            "--max-seconds",
            "0.5",
            "--output-dir",
            str(tmp_path),
            "--ble",
            "aa:aa:00:00:00:01=Left",
            "--ble",
            "aa:aa:00:00:00:02=Right",
            "--ble",
            "aa:aa:00:00:00:03=Extra",
        ]
    )

    assert code == 0
    err = capsys.readouterr().err
    assert "skipping 1 of 3 armbands" in err
    assert "at most 2 armbands can stream at once" in err


def test_record_skips_ble_when_simulate_fills_cap(monkeypatch, capsys, tmp_path: Path) -> None:
    """--simulate 2 plus --ble entries never hits the add_ble RuntimeError."""
    monkeypatch.setattr("myopyc.devices.manager.DeviceManager", _FakeManager)
    calls = {"n": 0}

    def fake_monotonic() -> float:
        value = float(calls["n"])
        calls["n"] += 1
        return value

    monkeypatch.setattr("myopyc.cli.time.monotonic", fake_monotonic)
    monkeypatch.setattr("myopyc.cli.time.sleep", lambda _s: None)

    code = main(
        [
            "record",
            "--max-seconds",
            "0.5",
            "--simulate",
            "2",
            "--output-dir",
            str(tmp_path),
            "--ble",
            "aa:aa:00:00:00:03=Extra",
        ]
    )

    assert code == 0
    err = capsys.readouterr().err
    assert "skipping 1 of 1 armbands" in err
    assert "at most 2 armbands can stream at once" in err
