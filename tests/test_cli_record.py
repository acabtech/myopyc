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
