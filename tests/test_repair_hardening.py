"""Regressions for repair validation and manifest path containment."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from myopyc.recorder.manifest import read_manifest, write_manifest
from myopyc.recorder.reader import SessionReader
from myopyc.recorder.repair import QUARANTINE_DIR, repair_session
from myopyc.streams.schema import EMG_DTYPE
from tests.test_repair import _record_two_flushes

FUTURE = "future_stream"


def _outside_array(path: Path) -> Path:
    rows = np.zeros(2, dtype=EMG_DTYPE)
    rows["seq"] = [100, 101]
    np.save(path, rows)
    return path


def _inject_chunk(session_dir: Path, stream: str, rel: str, samples: int = 2) -> None:
    manifest = read_manifest(session_dir)
    streams = manifest["devices"]["left"]["streams"]
    entry = streams.setdefault(stream, {"chunks": [], "samples": 0, "dropped_samples": 0})
    entry["chunks"].append({"file": rel, "samples": samples, "bytes": 48})
    entry["samples"] = int(entry.get("samples", 0)) + samples
    write_manifest(session_dir, manifest)


# ---------------------------------------------------------------- issue #15


def test_unknown_stream_kind_truncated_chunk_is_quarantined(tmp_path: Path) -> None:
    session_dir = _record_two_flushes(tmp_path)
    stream_dir = session_dir / "devices" / "left" / FUTURE
    stream_dir.mkdir(parents=True, exist_ok=True)
    chunk = _outside_array(stream_dir / "chunk-00000.npy")
    chunk.write_bytes(chunk.read_bytes()[:20])  # valid header, no body
    rel = chunk.relative_to(session_dir).as_posix()
    _inject_chunk(session_dir, FUTURE, rel)

    report = repair_session(session_dir)

    assert report.changed is True
    assert rel in report.mismatched
    assert not chunk.exists()
    assert (session_dir / QUARANTINE_DIR / Path(rel)).is_file()
    manifest = read_manifest(session_dir)
    entry = manifest["devices"]["left"]["streams"][FUTURE]
    assert entry["chunks"] == []
    assert entry["samples"] == 0
    assert report.dropped_samples[f"left/{FUTURE}"] == 2


def test_unknown_stream_kind_readable_chunk_survives(tmp_path: Path) -> None:
    """Unknown kinds keep dtype flexibility: any readable .npy is still valid."""

    session_dir = _record_two_flushes(tmp_path)
    stream_dir = session_dir / "devices" / "left" / FUTURE
    stream_dir.mkdir(parents=True, exist_ok=True)
    chunk = stream_dir / "chunk-00000.npy"
    np.save(chunk, np.arange(6, dtype=np.int32))  # not any known stream dtype
    rel = chunk.relative_to(session_dir).as_posix()
    _inject_chunk(session_dir, FUTURE, rel)

    report = repair_session(session_dir)

    assert report.mismatched == []
    assert chunk.is_file()
    entry = read_manifest(session_dir)["devices"]["left"]["streams"][FUTURE]
    assert len(entry["chunks"]) == 1
    assert entry["samples"] == 2


# ---------------------------------------------------------------- issue #19


def test_repair_persists_dropped_samples_in_manifest(tmp_path: Path) -> None:
    """Lost chunks must show up in summaries, not just in the repair report."""

    session_dir = _record_two_flushes(tmp_path)
    manifest = read_manifest(session_dir)
    stream = manifest["devices"]["left"]["streams"]["emg"]
    stream["dropped_samples"] = 7
    lost_chunk = stream["chunks"][-1]
    write_manifest(session_dir, manifest)
    (session_dir / lost_chunk["file"]).unlink()

    report = repair_session(session_dir)
    lost_samples = int(lost_chunk["samples"])

    assert report.dropped_samples["left/emg"] == lost_samples
    repaired = read_manifest(session_dir)["devices"]["left"]["streams"]["emg"]
    assert repaired["samples"] == 2
    assert repaired["dropped_samples"] == 7 + lost_samples
    row = next(
        row for row in SessionReader(session_dir).summary()["streams"] if row["stream"] == "emg"
    )
    assert row["dropped"] == 7 + lost_samples

    # Repair is idempotent: the loss is recorded once, not accumulated again.
    assert repair_session(session_dir).changed is False
    again = read_manifest(session_dir)["devices"]["left"]["streams"]["emg"]
    assert again["dropped_samples"] == 7 + lost_samples


# ---------------------------------------------------------------- issue #25


def test_repair_records_gap_for_unlisted_chunk(tmp_path: Path) -> None:
    session_dir = _record_two_flushes(tmp_path)
    manifest = read_manifest(session_dir)
    lost = dict(manifest["devices"]["left"]["streams"]["emg"]["chunks"][-1])
    write_manifest(session_dir, manifest)
    (session_dir / lost["file"]).unlink()

    repair_session(session_dir)
    repaired = read_manifest(session_dir)

    gaps = [gap for gap in repaired["gaps"] if gap.get("reason") == "repair-unlisted"]
    assert len(gaps) == 1
    assert gaps[0]["device"] == "left"
    assert gaps[0]["stream"] == "emg"
    assert gaps[0]["samples"] == int(lost["samples"])
    assert gaps[0]["t_start_ns"] == lost["t_start_ns"]
    assert gaps[0]["t_end_ns"] == lost["t_end_ns"]
    entry = repaired["devices"]["left"]["streams"]["emg"]
    assert entry["dropped_samples"] == sum(
        gap["samples"] for gap in repaired["gaps"] if gap.get("stream") == "emg"
    )
    row = next(
        row for row in SessionReader(session_dir).summary()["streams"] if row["stream"] == "emg"
    )
    assert row["dropped"] == entry["dropped_samples"]


def test_repair_records_gap_for_quarantined_chunk(tmp_path: Path) -> None:
    session_dir = _record_two_flushes(tmp_path)
    manifest = read_manifest(session_dir)
    lost = dict(manifest["devices"]["left"]["streams"]["emg"]["chunks"][-1])
    path = session_dir / lost["file"]
    path.write_bytes(path.read_bytes()[:20])  # valid header, no body

    report = repair_session(session_dir)
    gaps = [
        gap
        for gap in read_manifest(session_dir)["gaps"]
        if gap.get("reason") == "repair-quarantined"
    ]

    assert len(gaps) == 1
    assert gaps[0]["samples"] == int(lost["samples"])
    assert gaps[0]["t_start_ns"] == lost["t_start_ns"]
    assert gaps[0]["t_end_ns"] == lost["t_end_ns"]
    assert report.dropped_samples["left/emg"] == int(lost["samples"])


def test_repair_records_gap_for_untrusted_chunk_path(tmp_path: Path) -> None:
    session_dir = _record_two_flushes(tmp_path)
    _outside_array(tmp_path / "outside.npy")
    _inject_chunk(session_dir, "emg", "../outside.npy")  # injected chunks lack a span

    repair_session(session_dir)
    gaps = [
        gap for gap in read_manifest(session_dir)["gaps"] if gap.get("reason") == "repair-unlisted"
    ]

    assert len(gaps) == 1
    assert gaps[0]["samples"] == 2
    assert gaps[0]["t_start_ns"] == 0
    assert gaps[0]["t_end_ns"] == 0


# ---------------------------------------------------------------- issue #17


@pytest.mark.parametrize("escape", ["absolute", "relative", "symlink"])
def test_escaping_manifest_chunk_paths_are_unlisted_not_read(tmp_path: Path, escape: str) -> None:
    session_dir = _record_two_flushes(tmp_path)
    outside = _outside_array(tmp_path / "outside.npy")

    if escape == "absolute":
        rel = str(outside)
    elif escape == "relative":
        rel = "../outside.npy"
    else:
        link = session_dir / "devices" / "left" / "emg" / "escape.npy"
        link.symlink_to(outside)
        rel = link.relative_to(session_dir).as_posix()

    _inject_chunk(session_dir, "emg", rel)
    report = repair_session(session_dir)

    assert report.changed is True
    assert rel in report.mismatched
    assert report.quarantined == []
    assert outside.is_file()  # never touched, moved or deleted
    entry = read_manifest(session_dir)["devices"]["left"]["streams"]["emg"]
    assert [Path(c["file"]).name for c in entry["chunks"]] == [
        "chunk-00000.npy",
        "chunk-00001.npy",
    ]
    assert entry["samples"] == 5  # only the two real chunks survive
    assert SessionReader(session_dir).load_stream("left", "emg").size == 5


def test_reader_refuses_escaping_chunk_path(tmp_path: Path) -> None:
    session_dir = _record_two_flushes(tmp_path)
    _outside_array(tmp_path / "outside.npy")
    _inject_chunk(session_dir, "emg", "../outside.npy")

    reader = SessionReader(session_dir)
    with pytest.raises(ValueError, match="outside session"):
        list(reader.iter_chunks("left", "emg"))
    with pytest.raises(ValueError, match="outside session"):
        reader.load_stream("left", "emg")
    assert (tmp_path / "outside.npy").is_file()


# ---------------------------------------------------------------- issue #43
def test_null_chunks_list_does_not_crash_repair_reader_or_resume(tmp_path: Path) -> None:
    """A manifest with explicit JSON null for `chunks` is treated as empty."""

    from myopyc.recorder.writer import resume_recorder

    session = _record_two_flushes(tmp_path)
    manifest = read_manifest(session)
    stream = manifest["devices"]["left"]["streams"]["emg"]
    stream["chunks"] = None  # truncated / manually-edited / corrupted
    write_manifest(session, manifest)

    # Reader must not raise TypeError: 'NoneType' object is not iterable.
    reader = SessionReader(session)
    assert reader.chunks("left", "emg") == []

    # Repair must not crash, rewrites chunks as [], marks changed.
    report = repair_session(session)
    assert report.changed is True
    reloaded = read_manifest(session)
    assert reloaded["devices"]["left"]["streams"]["emg"]["chunks"] == []

    # Re-writing a nulled chunks list on resume must not crash.
    session2 = _record_two_flushes(tmp_path / "second")
    m2 = read_manifest(session2)
    m2["devices"]["left"]["streams"]["emg"]["chunks"] = None
    write_manifest(session2, m2)
    recorder = resume_recorder(session2)
    recorder.stop()


# ---------------------------------------------------------------- issue #49


def test_manifest_write_failure_keeps_quarantined_chunks_in_place(
    tmp_path: Path, monkeypatch
) -> None:
    """Issue #49: quarantine moves commit only after the manifest rewrite succeeds."""

    session_dir = _record_two_flushes(tmp_path)
    manifest = read_manifest(session_dir)
    lost = dict(manifest["devices"]["left"]["streams"]["emg"]["chunks"][-1])
    path = session_dir / lost["file"]
    path.write_bytes(path.read_bytes()[:20])  # valid header, no body
    on_disk_before = (session_dir / "manifest.json").read_bytes()

    def failing_write(session_dir, manifest):
        raise OSError("simulated disk full")

    monkeypatch.setattr("myopyc.recorder.repair.write_manifest", failing_write)
    with pytest.raises(OSError, match="simulated disk full"):
        repair_session(session_dir)

    # Nothing moved: the chunk file still matches the durable manifest entry.
    assert path.is_file()
    assert not (session_dir / QUARANTINE_DIR).exists()
    assert (session_dir / "manifest.json").read_bytes() == on_disk_before

    # The next run re-derives the same decisions and counts the loss once.
    monkeypatch.setattr("myopyc.recorder.repair.write_manifest", write_manifest)
    assert repair_session(session_dir).changed is True
    assert not path.exists()
    assert (session_dir / QUARANTINE_DIR / lost["file"]).is_file()
    repaired = read_manifest(session_dir)
    entry = repaired["devices"]["left"]["streams"]["emg"]
    assert entry["dropped_samples"] == int(lost["samples"])

    # And the repair is idempotent afterwards (no double-counted loss).
    assert repair_session(session_dir).changed is False
    assert read_manifest(session_dir)["devices"]["left"]["streams"]["emg"][
        "dropped_samples"
    ] == int(lost["samples"])
