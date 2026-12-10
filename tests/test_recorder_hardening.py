"""Regressions for recorder lock discipline, RAM caps, resume and durability."""

from __future__ import annotations

import os
from contextlib import suppress
from pathlib import Path

import pytest

from myopyc.recorder import writer as writer_module
from myopyc.recorder.manifest import read_manifest, write_manifest
from myopyc.recorder.reader import SessionReader
from myopyc.recorder.writer import SessionRecorder, resume_recorder
from myopyc.streams.schema import StreamKind
from tests.conftest import make_emg

DEVICES = {
    "left": {"label": "Left", "mac": "SIM-LEFT", "name": "Simulated Myo"},
    "right": {"label": "Right", "mac": "SIM-RIGHT", "name": "Simulated Myo"},
}
EMG_KEY = ("left", StreamKind.EMG)


def _recorder(tmp_path: Path, **kwargs) -> SessionRecorder:
    # A huge flush interval keeps the writer thread out of deterministic tests.
    return SessionRecorder(tmp_path, DEVICES, flush_interval_s=999, **kwargs)


def _interrupted(tmp_path: Path, **kwargs) -> Path:
    recorder = _recorder(tmp_path, **kwargs)
    recorder.start()
    recorder.add(make_emg("left", count=2, t0=1_000_000_000))
    session_dir = recorder.stop()
    manifest = read_manifest(session_dir)
    manifest["status"] = "recording"
    manifest["stopped_utc"] = None
    write_manifest(session_dir, manifest)
    return session_dir


# ---------------------------------------------------------------- issue #14


def test_manifest_writes_never_hold_ingestion_lock(tmp_path: Path, monkeypatch) -> None:
    """start(), flush (with and without pending data) and stop() write off-lock."""

    recorder = _recorder(tmp_path)
    acquired: list[bool] = []
    real_write = writer_module.write_manifest

    def spy_write(session_dir: Path, manifest: dict) -> Path:
        # If add()'s lock were held here, this non-blocking acquire would fail.
        got = recorder._lock.acquire(blocking=False)
        acquired.append(got)
        if got:
            recorder._lock.release()
        return real_write(session_dir, manifest)

    monkeypatch.setattr(writer_module, "write_manifest", spy_write)
    recorder.start()
    recorder.add(make_emg("left", count=2, t0=1_000_000_000))
    recorder._flush_all()  # pending branch
    recorder._flush_all()  # empty-pending branch
    recorder.stop()

    assert acquired  # all manifest writes were intercepted
    assert all(acquired)


# ---------------------------------------------------------------- issue #12


def test_requeue_enforces_cap_while_add_stays_responsive(tmp_path: Path, monkeypatch) -> None:
    """A failed write that rebuffers data must still drop over-cap oldest arrays."""

    recorder = _recorder(tmp_path, max_ram_bytes=600)  # 6 streams -> 100 B per stream
    assert recorder._per_stream_cap == 100
    recorder.start()
    recorder.add(make_emg("left", count=4, start_seq=0, t0=1_000_000_000))  # 96 B

    real_write = recorder._write_chunk

    def failing_write(key, arrays):
        # add() can append samples while the (failing) disk write is in progress.
        recorder.add(make_emg("left", count=4, start_seq=4, t0=2_000_000_000))
        raise OSError("simulated persistent write failure")

    monkeypatch.setattr(recorder, "_write_chunk", failing_write)
    recorder._flush_all()

    with recorder._lock:
        assert recorder._buffer_bytes[EMG_KEY] <= recorder._per_stream_cap
        assert len(recorder._buffers[EMG_KEY]) == 1  # oldest requeued array dropped
        assert recorder._dropped[EMG_KEY] == 4
    gaps = [g for g in recorder._gaps if g["device"] == "left" and g["stream"] == "emg"]
    assert len(gaps) == 1
    assert gaps[0]["reason"] == "ram-buffer-overflow"
    assert gaps[0]["samples"] == 4
    assert gaps[0]["t_start_ns"] == 1_000_000_000

    monkeypatch.setattr(recorder, "_write_chunk", real_write)
    recorder.stop()

    emg = read_manifest(recorder.session_dir)["devices"]["left"]["streams"]["emg"]
    assert emg["samples"] == 4
    assert emg["dropped_samples"] == 4
    assert len(read_manifest(recorder.session_dir)["gaps"]) == 1


def test_requeue_drops_lone_buffer_exceeding_cap(tmp_path: Path, monkeypatch) -> None:
    """The single-over-cap policy also applies on the requeue path."""

    recorder = _recorder(tmp_path, max_ram_bytes=300)  # 50 B per stream < 96 B batch
    recorder.start()
    recorder.add(make_emg("left", count=4, t0=1_000_000_000))

    def failing_write(key, arrays):
        raise OSError("simulated write failure")

    monkeypatch.setattr(recorder, "_write_chunk", failing_write)
    recorder._flush_all()

    with recorder._lock:
        assert recorder._buffers[EMG_KEY] == []
        assert recorder._buffer_bytes[EMG_KEY] == 0
        assert recorder._dropped[EMG_KEY] == 4
    assert len(recorder._gaps) == 1
    recorder.stop()


# ---------------------------------------------------------------- issue #13


def test_resume_updates_and_preserves_chunking_metadata(tmp_path: Path) -> None:
    session_dir = _interrupted(tmp_path)

    resumed = resume_recorder(session_dir, flush_interval_s=0.5, max_ram_bytes=4096)
    manifest = read_manifest(session_dir)
    assert manifest["chunking"]["flush_interval_s"] == 0.5
    assert manifest["chunking"]["max_ram_bytes"] == 4096
    resumed.stop()

    # A later resume without overrides inherits the updated values, not defaults.
    again = resume_recorder(session_dir)
    try:
        assert again.flush_interval_s == 0.5
        assert again.max_ram_bytes == 4096
        manifest = read_manifest(session_dir)
        assert manifest["chunking"]["flush_interval_s"] == 0.5
        assert manifest["chunking"]["max_ram_bytes"] == 4096
    finally:
        again.stop()


# ---------------------------------------------------------------- issue #18


@pytest.mark.skipif(not Path("/proc/self/fd").exists(), reason="requires /proc for fd paths")
def test_flush_fsyncs_chunk_and_manifest_before_commit(tmp_path: Path, monkeypatch) -> None:
    recorder = _recorder(tmp_path)
    recorder.start()
    recorder.add(make_emg("left", count=2, t0=1_000_000_000))

    real_fsync = os.fsync
    synced: list[str] = []

    def spy_fsync(fd: int) -> None:
        with suppress(OSError):  # diagnostic only
            synced.append(os.readlink(f"/proc/self/fd/{fd}"))
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", spy_fsync)
    recorder._flush_all()
    recorder.stop()

    assert any(path.endswith("chunk-00000.npy") for path in synced)
    assert any(path.endswith("manifest.json.tmp") for path in synced)
    assert any(Path(path).name == "emg" for path in synced)  # chunk's directory
    assert any(Path(path).name == recorder.session_dir.name for path in synced)


# ---------------------------------------------------------------- issue #39


def test_write_manifest_failure_leaves_no_tmp_file(tmp_path: Path, monkeypatch) -> None:
    """Issue #39: a failed manifest write must not leave a stale .tmp file."""

    def failing_replace(src: object, dst: object) -> None:
        raise PermissionError("simulated permission failure")

    monkeypatch.setattr(os, "replace", failing_replace)
    with pytest.raises(PermissionError):
        write_manifest(tmp_path, {"status": "recording", "devices": {}})

    assert not (tmp_path / "manifest.json.tmp").exists()
    assert not (tmp_path / "manifest.json").exists()


# ---------------------------------------------------------------- issue #37


def test_flush_manifest_failure_rolls_back_chunk_registration(tmp_path: Path, monkeypatch) -> None:
    """Issue #37: chunks are registered only once their manifest write succeeds."""

    recorder = _recorder(tmp_path)
    recorder.start()
    recorder.add(make_emg("left", count=2, start_seq=0, t0=1_000_000_000))

    real_write = writer_module.write_manifest

    def failing_write(session_dir: Path, manifest: dict) -> Path:
        raise OSError("simulated disk full")

    monkeypatch.setattr(writer_module, "write_manifest", failing_write)
    with pytest.raises(OSError):
        recorder._flush_all()

    chunk_dir = recorder.session_dir / "devices" / "left" / "emg"
    assert list(chunk_dir.glob("chunk-*.npy")) == []  # no orphan on disk
    with recorder._lock:
        assert recorder._chunks[EMG_KEY] == []  # in-memory registration rolled back
        assert recorder._chunk_index[EMG_KEY] == 0
        assert recorder._written[EMG_KEY] == 0
        assert sum(a.size for a in recorder._buffers[EMG_KEY]) == 2  # requeued

    # A later flush retries and commits manifest + chunk together.
    monkeypatch.setattr(writer_module, "write_manifest", real_write)
    recorder._flush_all()
    recorder.stop()

    manifest = read_manifest(recorder.session_dir)
    emg = manifest["devices"]["left"]["streams"]["emg"]
    assert emg["samples"] == 2
    assert [Path(chunk["file"]).name for chunk in emg["chunks"]] == ["chunk-00000.npy"]
    assert sorted(p.name for p in chunk_dir.glob("chunk-*.npy")) == ["chunk-00000.npy"]


# ---------------------------------------------------------------- issue #33


def test_stop_records_incomplete_status_when_buffers_cannot_be_flushed(
    tmp_path: Path, monkeypatch
) -> None:
    """Issue #33: finalising with unflushable samples must not report 'stopped'."""

    recorder = _recorder(tmp_path)
    recorder.start()
    recorder.add(make_emg("left", count=2, start_seq=0, t0=1_000_000_000))

    def failing_write(key, arrays):
        raise OSError("simulated disk full")

    monkeypatch.setattr(recorder, "_write_chunk", failing_write)
    session_dir = recorder.stop()

    manifest = read_manifest(session_dir)
    assert manifest["status"] == "stopped_incomplete"
    assert manifest["pending_samples"] == 2
    assert manifest["devices"]["left"]["streams"]["emg"]["samples"] == 0

    # Downstream tooling surfaces the distinct status instead of a clean stop.
    assert SessionReader(session_dir).summary()["status"] == "stopped_incomplete"


# ---------------------------------------------------------------- issue #46


def test_stopped_incomplete_session_can_be_resumed(tmp_path: Path, monkeypatch) -> None:
    """Issue #46: sessions stop() finalised as incomplete can be resumed."""

    recorder = _recorder(tmp_path)
    recorder.start()
    recorder.add(make_emg("left", count=2, start_seq=0, t0=1_000_000_000))

    def failing_write(key, arrays):
        raise OSError("simulated disk full")

    monkeypatch.setattr(recorder, "_write_chunk", failing_write)
    session_dir = recorder.stop()
    assert read_manifest(session_dir)["status"] == "stopped_incomplete"

    # Disk space freed: the continuation must resume cleanly.
    resumed = resume_recorder(session_dir, flush_interval_s=0.05)
    try:
        resumed.add(make_emg("left", count=2, start_seq=2, t0=1_200_000_000))
    finally:
        resumed.stop()

    manifest = read_manifest(session_dir)
    assert manifest["status"] == "stopped"
    # The stale pre-resume pending count described never-flushed samples.
    assert "pending_samples" not in manifest
    assert manifest["devices"]["left"]["streams"]["emg"]["samples"] == 2
    data = SessionReader(session_dir).load_stream("left", StreamKind.EMG)
    assert data["seq"].tolist() == [2, 3]
