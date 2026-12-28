"""Tests for directory watcher and file processing integration."""

import os
import shutil
import signal
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Lock, Thread

import pytest
from pypdf import PdfReader
from watchdog.events import FileCreatedEvent, FileDeletedEvent, FileModifiedEvent, FileMovedEvent

from conftest import (
    create_test_pdf,
    touch_and_wait_until_seen,
    wait_until,
    watching,
)
from duplexer.cli import create_process_callback
from duplexer.interleave import interleave_duplex
from duplexer.io_utils import read_file_state
from duplexer.watcher import FileWatcher, ProcessingHandler, _file_identity, _is_watching


@contextmanager
def _growing_under_an_old_modification_time(path: Path) -> Iterator[None]:
    """Keep appending to `path`, setting its modification time back after each write.

    That is what a copy does that sets the source's time before it has written the content.
    """
    an_hour_ago = time.time() - 3600
    backdated = Event()
    stop = Event()

    def grow():
        while not stop.is_set():
            with path.open("ab") as f:
                f.write(b"%")
            os.utime(path, (an_hour_ago, an_hour_ago))
            backdated.set()
            stop.wait(0.02)

    writer = Thread(target=grow, daemon=True)
    writer.start()
    try:
        # Without the old modification time in place, a check would skip the file for being recent.
        assert backdated.wait(timeout=5)
        yield
    finally:
        stop.set()
        writer.join()


def test_handler_waits_for_a_file_growing_under_an_old_modification_time(
    tmp_path, readiness_checks
):
    """Test that a file still growing isn't processed, however old its modification time."""
    scan = tmp_path / "scan.pdf"
    scan.write_bytes(b"%PDF-")
    processed: list[str] = []
    handler = ProcessingHandler(
        pattern="*.pdf",
        process_callback=lambda path: processed.append(path.name),
        require_ready_file=False,
        stability_seconds=0.2,
    )

    with _growing_under_an_old_modification_time(scan):
        handler._mark_pending(scan)  # as the copy's first event would; no others arrive here
        # Each failed check schedules the next, about a second's worth of them here.
        assert wait_until(lambda: readiness_checks.count(("scan.pdf", False)) >= 5)
        assert processed == []

    assert wait_until(lambda: processed == ["scan.pdf"])
    handler.shutdown()


def test_watcher_waits_for_a_file_growing_under_an_old_modification_time_at_startup(
    temp_dirs, readiness_checks
):
    """Test that the startup check doesn't take an old modification time as stable."""
    scan = temp_dirs["ingest"] / "scan.pdf"
    scan.write_bytes(b"%PDF-")
    processed: list[str] = []
    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=lambda path: processed.append(path.name),
        pattern="*.pdf",
        stability_seconds=0.2,
    )

    # Started by hand, not with `watching()`: the file stops growing while the watcher runs on.
    watcher_thread = Thread(target=watcher.watch, daemon=True)
    try:
        with _growing_under_an_old_modification_time(scan):
            watcher_thread.start()
            # The growth's events keep postponing the handler's own checks, so this is the
            # startup check's.
            assert wait_until(lambda: ("scan.pdf", False) in readiness_checks)
            assert processed == []

        assert wait_until(lambda: processed == ["scan.pdf"])
    finally:
        watcher.stop()
        watcher_thread.join(timeout=5)


def test_watcher_processes_files_waiting_at_startup_one_at_a_time(temp_dirs):
    """Test that the startup check doesn't hand files that were waiting to parallel timers.

    Callbacks running at the same time could pick the same free output name.
    """
    for name in ("a", "b", "c"):
        create_test_pdf(temp_dirs["ingest"] / f"{name}.pdf", ["F1", "B1"])
    running = 0
    most_at_once = 0
    processed: list[str] = []

    def callback(path: Path):
        nonlocal running, most_at_once
        running += 1
        most_at_once = max(most_at_once, running)
        # Give another callback a moment to start alongside this one.
        wait_until(lambda: running > 1, timeout=0.1)
        processed.append(path.name)
        running -= 1

    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=callback,
        pattern="*.pdf",
        stability_seconds=0.2,
    )
    with watching(watcher):
        assert wait_until(lambda: len(processed) == 3)

    assert processed == ["a.pdf", "b.pdf", "c.pdf"]
    assert most_at_once == 1


def test_scan_once_takes_a_negative_stability_interval_as_none(temp_dirs):
    """Test that a negative FILE_STABILITY_SECONDS, which the configuration accepts, still scans."""
    create_test_pdf(temp_dirs["ingest"] / "scan.pdf", ["F1", "B1"])
    processed: list[str] = []
    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=lambda path: processed.append(path.name),
        pattern="*.pdf",
        stability_seconds=-1.0,
    )

    assert watcher.scan_once() == 1
    assert processed == ["scan.pdf"]


def test_watcher_stopped_during_the_startup_wait_returns_promptly(temp_dirs, monkeypatch):
    """Test that a stop doesn't wait out the startup check's stability interval."""
    create_test_pdf(temp_dirs["ingest"] / "scan.pdf", ["F1", "B1"])
    processed: list[str] = []
    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=lambda path: processed.append(path.name),
        pattern="*.pdf",
        stability_seconds=10.0,
    )
    beat_attempts = _count_beat_attempts(watcher, monkeypatch)
    with watching(watcher) as watcher_thread:
        # `watch()` beats once before the startup wait, then once per round of it.
        assert wait_until(lambda: beat_attempts() >= 2)
        watcher.stop()
        watcher_thread.join(timeout=2.0)

        assert not watcher_thread.is_alive()
    assert processed == []


def test_scan_once_stopped_during_a_file_finishes_it_and_starts_no_other(temp_dirs):
    """Test that a stop signal during `--once` lets the running file finish and skips the rest."""
    create_test_pdf(temp_dirs["ingest"] / "a.pdf", ["F1", "B1"])
    create_test_pdf(temp_dirs["ingest"] / "b.pdf", ["F1", "B1"])
    finished: list[str] = []

    def process(path: Path) -> None:
        watcher.stop()  # as the signal handler does while this file is processed
        finished.append(path.name)

    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=process,
        pattern="*.pdf",
        stability_seconds=0.05,
    )

    assert watcher.scan_once() == 1
    assert finished == ["a.pdf"]


def test_watcher_scan_once(temp_dirs):
    """Test single scan of directory."""
    # Create test PDF
    test_pdf = temp_dirs["ingest"] / "test.pdf"
    create_test_pdf(test_pdf, ["F1", "F2", "B2", "B1"])

    processed = []

    def callback(path: Path):
        processed.append(path.name)

    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=callback,
        pattern="*.pdf",
        stability_seconds=0.05,
    )

    count = watcher.scan_once()

    assert count == 1
    assert "test.pdf" in processed


def test_watcher_ignores_ready_files(temp_dirs):
    """Test that .ready files are not processed as PDFs."""
    test_pdf = temp_dirs["ingest"] / "test.pdf"
    create_test_pdf(test_pdf, ["F1", "B1"])

    ready_file = temp_dirs["ingest"] / "test.pdf.ready"
    ready_file.touch()

    processed = []

    def callback(path: Path):
        processed.append(path.name)

    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=callback,
        pattern="*.pdf",
        stability_seconds=0.05,
    )

    count = watcher.scan_once()

    # Should process only test.pdf, not test.pdf.ready
    assert count == 1
    assert "test.pdf" in processed
    assert "test.pdf.ready" not in processed


def test_scan_once_skips_a_file_growing_under_an_old_modification_time(temp_dirs):
    """Test that a scan doesn't process a file still growing, however old its modification time."""
    scan = temp_dirs["ingest"] / "scan.pdf"
    scan.write_bytes(b"%PDF-")
    processed: list[str] = []
    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=lambda path: processed.append(path.name),
        pattern="*.pdf",
        stability_seconds=0.2,
    )

    with _growing_under_an_old_modification_time(scan):
        assert watcher.scan_once() == 0
    assert processed == []

    assert watcher.scan_once() == 1
    assert processed == ["scan.pdf"]


def test_watcher_require_ready_file(temp_dirs):
    """Test ready file requirement."""
    test_pdf = temp_dirs["ingest"] / "test.pdf"
    create_test_pdf(test_pdf, ["F1", "B1"])

    processed = []

    def callback(path: Path):
        processed.append(path.name)

    # Without ready file
    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=callback,
        pattern="*.pdf",
        stability_seconds=0.05,
        require_ready_file=True,
    )

    count = watcher.scan_once()
    assert count == 0

    # Add ready file
    ready_file = temp_dirs["ingest"] / "test.pdf.ready"
    ready_file.touch()

    count = watcher.scan_once()
    assert count == 1
    assert "test.pdf" in processed


def test_watcher_no_duplicate_processing(temp_dirs):
    """Test that files are not processed multiple times."""
    test_pdf = temp_dirs["ingest"] / "test.pdf"
    create_test_pdf(test_pdf, ["F1", "B1"])

    processed = []

    def callback(path: Path):
        processed.append(path.name)

    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=callback,
        pattern="*.pdf",
        stability_seconds=0.05,
    )

    # Scan twice
    count1 = watcher.scan_once()
    count2 = watcher.scan_once()

    assert count1 == 1
    assert count2 == 0  # Should not process again
    assert len(processed) == 1


def test_watcher_pattern_matching(temp_dirs):
    """Test that only files matching pattern are processed."""
    pdf1 = temp_dirs["ingest"] / "test.pdf"
    pdf2 = temp_dirs["ingest"] / "test.txt"

    create_test_pdf(pdf1, ["F1", "B1"])
    pdf2.write_text("not a pdf")

    processed = []

    def callback(path: Path):
        processed.append(path.name)

    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=callback,
        pattern="*.pdf",
        stability_seconds=0.05,
    )

    count = watcher.scan_once()

    assert count == 1
    assert "test.pdf" in processed
    assert "test.txt" not in processed


def test_watcher_detects_new_files_after_start(temp_dirs, tmp_path):
    """Test that watcher detects and processes files created after startup.

    This tests the actual continuous watching behavior with the watchdog observer,
    not just the scan_once() method.
    """
    # Create a test PDF outside the watched directory
    source_pdf = tmp_path / "source.pdf"
    create_test_pdf(source_pdf, ["F1", "F2", "B2", "B1"])

    # Track processed files
    processed = []

    def callback(path: Path):
        processed.append(path.name)

    # Start watcher with short stability time
    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=callback,
        pattern="*.pdf",
        stability_seconds=0.5,
    )

    with watching(watcher):
        # Verify directory is empty initially
        assert len(list(temp_dirs["ingest"].glob("*.pdf"))) == 0

        # Now copy the file into the watched directory
        dest_pdf = temp_dirs["ingest"] / "new_file.pdf"
        shutil.copy(source_pdf, dest_pdf)

        # Wait for file to be detected, stabilized, and processed
        assert wait_until(lambda: processed)

    # Verify file was processed
    assert processed == ["new_file.pdf"]


def test_watcher_processes_multiple_files_in_sequence(temp_dirs, tmp_path):
    """Test that watcher can process multiple files added over time.

    This catches issues where the watcher stops working after the first file
    or where event handlers aren't properly persistent.
    """
    # Create test PDFs outside the watched directory
    source_pdf1 = tmp_path / "source1.pdf"
    source_pdf2 = tmp_path / "source2.pdf"
    source_pdf3 = tmp_path / "source3.pdf"
    create_test_pdf(source_pdf1, ["F1", "B1"])
    create_test_pdf(source_pdf2, ["F1", "F2", "B2", "B1"])
    create_test_pdf(source_pdf3, ["F1", "F2", "F3", "B3", "B2", "B1"])

    processed = []

    def callback(path: Path):
        processed.append(path.name)

    # Start watcher
    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=callback,
        pattern="*.pdf",
        stability_seconds=0.5,
    )

    with watching(watcher):
        # Copy files one at a time, each once the one before is processed
        shutil.copy(source_pdf1, temp_dirs["ingest"] / "file1.pdf")
        assert wait_until(lambda: len(processed) == 1)

        shutil.copy(source_pdf2, temp_dirs["ingest"] / "file2.pdf")
        assert wait_until(lambda: len(processed) == 2)

        shutil.copy(source_pdf3, temp_dirs["ingest"] / "file3.pdf")
        assert wait_until(lambda: len(processed) == 3)

    assert processed == ["file1.pdf", "file2.pdf", "file3.pdf"]


def test_watcher_handles_rapid_file_modifications(temp_dirs, held_timers, readiness_checks):
    """Test that multiple modifications to same file don't cause duplicate processing.

    This tests the timer cancellation logic when a file is modified multiple times.
    """
    processed = []

    def callback(path: Path):
        processed.append(path.name)

    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=callback,
        pattern="*.pdf",
        stability_seconds=0.2,
    )

    with watching(watcher):
        handler = watcher.handler
        assert handler is not None
        dest_pdf = temp_dirs["ingest"] / "modified.pdf"

        # Rapidly modify the file multiple times
        create_test_pdf(dest_pdf, ["F1", "B1"])
        for _ in range(3):
            touch_and_wait_until_seen(handler, dest_pdf)

        # Each change replaced the check before it. One left running would check the file again.
        with handler.pending_lock:  # so no event replaces a check meanwhile
            running = [timer for timer in held_timers.timers if not timer.finished.is_set()]
            assert running == [handler.pending_files[dest_pdf]]

        held_timers.release()
        assert wait_until(lambda: processed)
        assert wait_until(lambda: not handler.pending_files)

    # Should only be processed once despite multiple modifications
    assert processed == ["modified.pdf"]
    assert readiness_checks == [("modified.pdf", True)]


def test_watcher_signal_handler_registration(temp_dirs):
    """Test that signal handlers are registered correctly on initialization."""
    # Save original handlers
    original_sigterm = signal.getsignal(signal.SIGTERM)
    original_sigint = signal.getsignal(signal.SIGINT)

    def callback(path: Path):
        pass

    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=callback,
        pattern="*.pdf",
        stability_seconds=0.05,
    )

    # Check that handlers were registered
    current_sigterm = signal.getsignal(signal.SIGTERM)
    current_sigint = signal.getsignal(signal.SIGINT)

    # Handlers should have changed from original
    assert current_sigterm != original_sigterm
    assert current_sigint != original_sigint

    # Verify the handlers point to the watcher's signal handler
    assert current_sigterm == watcher._signal_handler
    assert current_sigint == watcher._signal_handler

    # Restore original handlers for other tests
    signal.signal(signal.SIGTERM, original_sigterm)
    signal.signal(signal.SIGINT, original_sigint)


def test_watcher_stop_during_continuous_watch(temp_dirs):
    """Test that stop() method works during continuous watching."""
    processed = []

    def callback(path: Path):
        processed.append(path.name)

    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=callback,
        pattern="*.pdf",
        stability_seconds=0.05,
    )

    with watching(watcher) as watcher_thread:
        # Verify it's running
        assert watcher.running

        # Stop the watcher
        watcher.stop()

        # Thread should terminate
        watcher_thread.join(timeout=2.0)
        assert not watcher_thread.is_alive()
        assert not watcher.running


def test_watcher_observer_cleanup_on_stop(temp_dirs):
    """Test that watchdog observer is properly cleaned up on stop."""

    def callback(path: Path):
        pass

    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=callback,
        pattern="*.pdf",
        stability_seconds=0.05,
    )

    with watching(watcher) as watcher_thread:
        # Verify observer is running
        assert watcher.running
        assert watcher.observer is not None
        assert watcher.observer.is_alive()

        # Stop watcher
        watcher.stop()
        watcher_thread.join(timeout=2.0)
        assert not watcher_thread.is_alive()

        # Observer should be stopped and joined
        assert not watcher.running
        assert not watcher.observer.is_alive()


def test_watcher_stability_check_uses_configured_seconds(temp_dirs, tmp_path):
    """Test that stability check uses the configured stability_seconds, not hardcoded value."""
    source_pdf = tmp_path / "source.pdf"
    create_test_pdf(source_pdf, ["F1", "B1"])

    processed = []
    process_times = []

    def callback(path: Path):
        processed.append(path.name)
        process_times.append(time.monotonic())

    # Use a longer stability period
    stability_time = 1.5
    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=callback,
        pattern="*.pdf",
        stability_seconds=stability_time,
    )

    with watching(watcher):
        # Copy file and record when
        start_time = time.monotonic()
        dest_pdf = temp_dirs["ingest"] / "test.pdf"
        shutil.copy(source_pdf, dest_pdf)

        assert wait_until(lambda: processed, timeout=stability_time + 5)

    # Should have been processed
    assert processed == ["test.pdf"]

    # Check that processing happened after stability period
    elapsed = process_times[0] - start_time
    # Should be at least stability_time (with small tolerance for scheduling)
    assert elapsed >= stability_time - 0.2, (
        f"Processing happened too early: {elapsed:.2f}s < {stability_time}s"
    )


def test_watcher_processes_pdf_when_ready_file_arrives_later(
    temp_dirs, tmp_path, held_timers, readiness_checks
):
    """Test that a .ready file created after its PDF's check still gets the PDF processed."""
    source_pdf = tmp_path / "source.pdf"
    create_test_pdf(source_pdf, ["F1", "B1"])

    processed = []

    def callback(path: Path):
        processed.append(path.name)

    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=callback,
        pattern="*.pdf",
        stability_seconds=0.3,
        require_ready_file=True,
    )

    scan = temp_dirs["ingest"] / "scan.pdf"
    with watching(watcher):
        handler = watcher.handler
        assert handler is not None
        shutil.copy(source_pdf, scan)
        assert wait_until(lambda: scan in handler.pending_files)
        held_timers.release()
        # The PDF's check runs and finds no .ready file
        assert wait_until(lambda: ("scan.pdf", False) in readiness_checks)
        assert wait_until(lambda: scan not in handler.pending_files)
        assert processed == []

        held_timers.hold()
        (temp_dirs["ingest"] / "scan.pdf.ready").touch()
        # The .ready file's event schedules the next check
        assert wait_until(lambda: scan in handler.pending_files)
        held_timers.release()
        assert wait_until(lambda: processed)

    assert processed == ["scan.pdf"]


def test_handler_checks_again_when_file_is_not_stable_yet(tmp_path):
    """Test that a check finding a recently changed file schedules another check."""
    test_pdf = tmp_path / "test.pdf"
    create_test_pdf(test_pdf, ["F1", "B1"])

    processed = []
    handler = ProcessingHandler(
        pattern="*.pdf",
        process_callback=lambda path: processed.append(path.name),
        require_ready_file=False,
        stability_seconds=0.3,
    )

    # Called right after the write, as if no event had reset the timer since
    handler._check_file_ready(test_pdf)
    assert processed == []

    assert wait_until(lambda: processed == ["test.pdf"])


def test_handler_ignores_pdf_moved_into_a_subfolder(temp_dirs):
    """Test that archiving a scan doesn't queue it again; macOS reports such moves to the handler."""
    archived = temp_dirs["archive"] / "scan.pdf"
    create_test_pdf(archived, ["F1", "B1"])
    handler = ProcessingHandler(
        pattern="*.pdf",
        process_callback=lambda path: None,
        require_ready_file=False,
        stability_seconds=0.3,
    )

    handler.on_moved(FileMovedEvent(str(temp_dirs["ingest"] / "scan.pdf"), str(archived)))

    assert handler.pending_files == {}


def _archiving_callback(archive: Path, processed: list[int]):
    """Stand in for process_pdf_file: record the page count, then move the file out of /ingest."""

    def callback(path: Path):
        processed.append(len(PdfReader(path).pages))
        path.rename(archive / f"{len(processed)}.pdf")

    return callback


def test_scan_once_processes_a_reused_name_after_the_file_left(temp_dirs):
    """Test that a later scan with the name of an archived one is processed."""
    scan = temp_dirs["ingest"] / "scan.pdf"
    processed: list[int] = []
    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=_archiving_callback(temp_dirs["archive"], processed),
        pattern="*.pdf",
        stability_seconds=0.05,
    )

    create_test_pdf(scan, ["F1", "B1"])
    assert watcher.scan_once() == 1

    create_test_pdf(scan, ["F1", "F2", "B2", "B1"])
    assert watcher.scan_once() == 1

    assert processed == [2, 4]
    assert watcher.processed_files == set()


def test_handler_processes_a_reused_name_after_the_file_left(temp_dirs):
    """Test that the handler doesn't ignore events for a name whose file it archived."""
    scan = temp_dirs["ingest"] / "scan.pdf"
    processed: list[int] = []
    handler = ProcessingHandler(
        pattern="*.pdf",
        process_callback=_archiving_callback(temp_dirs["archive"], processed),
        require_ready_file=False,
        stability_seconds=0.05,
    )

    create_test_pdf(scan, ["F1", "B1"])
    handler._mark_pending(scan)  # as the file's events would
    assert wait_until(lambda: processed == [2])

    create_test_pdf(scan, ["F1", "F2", "B2", "B1"])
    handler._mark_pending(scan)  # as the new file's events would
    assert wait_until(lambda: processed == [2, 4])
    handler.shutdown()  # waits for the file being processed to be forgotten

    assert handler.processed_files == set()


def test_handler_checks_a_file_that_took_the_name_during_processing(temp_dirs, tmp_path):
    """Test that a new file arriving while its name is being processed isn't lost.

    Its events arrive while the path is still marked as processed, so they are ignored.
    """
    scan = temp_dirs["ingest"] / "scan.pdf"
    next_scan = tmp_path / "next.pdf"
    create_test_pdf(next_scan, ["F1", "F2", "B2", "B1"])
    processed: list[int] = []
    archive_and_process = _archiving_callback(temp_dirs["archive"], processed)

    def callback(path: Path):
        archive_and_process(path)
        if next_scan.exists():
            next_scan.rename(path)
            handler._mark_pending(path)  # the event, while the path counts as processed

    handler = ProcessingHandler(
        pattern="*.pdf",
        process_callback=callback,
        require_ready_file=False,
        stability_seconds=0.05,
    )

    create_test_pdf(scan, ["F1", "B1"])
    handler._mark_pending(scan)  # as the file's events would

    assert wait_until(lambda: processed == [2, 4])


def test_handler_notices_a_file_that_arrives_as_a_run_ends(temp_dirs, tmp_path, monkeypatch):
    """Test that a file moved in just after the run looked for one isn't ignored.

    It sends a single event. Nothing would process it if that were handled before the name is free.
    """
    scan = temp_dirs["ingest"] / "scan.pdf"
    next_scan = tmp_path / "next.pdf"
    create_test_pdf(next_scan, ["F1", "F2", "B2", "B1"])
    processed: list[int] = []
    handler = ProcessingHandler(
        pattern="*.pdf",
        process_callback=_archiving_callback(temp_dirs["archive"], processed),
        require_ready_file=False,
        stability_seconds=0.05,
    )

    def look_then_arrive(path: Path):
        identity = _file_identity(path)
        if identity is None and next_scan.exists():
            next_scan.rename(path)
            event = Thread(target=handler.on_created, args=(FileCreatedEvent(str(path)),))
            event.start()
            event.join(timeout=0.2)  # long enough to be handled, unless it waits for the lock
        return identity

    monkeypatch.setattr("duplexer.watcher._file_identity", look_then_arrive)
    create_test_pdf(scan, ["F1", "B1"])
    handler._mark_pending(scan)  # as the file's events would

    assert wait_until(lambda: processed == [2, 4])
    handler.shutdown()


@pytest.mark.parametrize("require_ready_file", [False, True])
def test_a_scan_sent_again_meanwhile_waits_for_the_running_one(
    temp_dirs, held_timers, monkeypatch, require_ready_file
):
    """Test that a scan deleted and sent again while it is processed gets one run, afterwards.

    A second run alongside would publish it twice. In ready-file mode, it would also take the
    earlier scan's ready file for its own and process an incomplete upload.
    """
    scan = temp_dirs["ingest"] / "scan.pdf"
    ready_file = temp_dirs["ingest"] / "scan.pdf.ready"
    source = temp_dirs["completed"].parent / "again.pdf"
    create_test_pdf(source, ["F1", "F2", "B2", "B1"])
    content = source.read_bytes()
    started = Event()
    finish = Event()

    def interleave(input_path: Path, output_path: Path, **options) -> None:
        interleave_duplex(input_path, output_path, **options)
        started.set()
        assert finish.wait(timeout=5)

    monkeypatch.setattr("duplexer.cli.interleave_duplex", interleave)
    callback = create_process_callback(
        output_dir=temp_dirs["completed"],
        archive_dir=temp_dirs["archive"],
        failed_dir=temp_dirs["failed"],
        output_suffix="",
        reverse_backs=True,
        insert_blank_lastback=False,
    )
    handler = ProcessingHandler("*.pdf", callback, require_ready_file, stability_seconds=0.05)

    create_test_pdf(scan, ["F1", "B1"])
    if require_ready_file:
        ready_file.touch()
    first_run = Thread(target=handler._check_file_ready, args=(scan, read_file_state(scan)))
    time.sleep(0.06)  # the scan is stable
    first_run.start()
    assert started.wait(timeout=5)

    scan.unlink()
    handler.on_deleted(FileDeletedEvent(str(scan)))
    scan.write_bytes(content[: len(content) // 2])
    handler.on_created(FileCreatedEvent(str(scan)))
    assert handler.pending_files == {}

    finish.set()
    first_run.join(timeout=5)
    # The upload completes only now.
    scan.write_bytes(content)
    handler.on_modified(FileModifiedEvent(str(scan)))
    if require_ready_file:
        ready_file.touch()
        handler.on_created(FileCreatedEvent(str(ready_file)))
    held_timers.release()
    assert wait_until(lambda: (temp_dirs["archive"] / "scan.pdf").exists())
    handler.shutdown()

    outputs = sorted(temp_dirs["completed"].glob("*.pdf"))
    assert [(p.name, len(PdfReader(p).pages)) for p in outputs] == [
        ("scan.pdf", 2),
        ("scan_1.pdf", 4),
    ]
    assert list(temp_dirs["failed"].iterdir()) == []


def test_handler_processes_a_reused_name_after_a_stuck_file_was_deleted(temp_dirs):
    """Test that a file that couldn't be moved stops blocking its name once someone deletes it."""
    scan = temp_dirs["ingest"] / "scan.pdf"
    processed: list[str] = []
    handler = ProcessingHandler(
        pattern="*.pdf",
        process_callback=lambda path: processed.append(path.name),  # leaves the file in place
        require_ready_file=False,
        stability_seconds=0.05,
    )

    create_test_pdf(scan, ["F1", "B1"])
    handler._mark_pending(scan)  # as the file's events would
    assert wait_until(lambda: scan in handler.processed_files)

    scan.unlink()
    handler.on_deleted(FileDeletedEvent(str(scan)))
    create_test_pdf(scan, ["F1", "F2", "B2", "B1"])
    handler._mark_pending(scan)  # as the new file's events would

    assert wait_until(lambda: processed == ["scan.pdf", "scan.pdf"])


def test_handler_processes_a_reused_name_after_a_stuck_file_was_renamed(temp_dirs):
    """Test that renaming a file that couldn't be moved frees its name, as deleting it does."""
    scan = temp_dirs["ingest"] / "scan.pdf"
    processed: list[str] = []
    handler = ProcessingHandler(
        pattern="*.pdf",
        process_callback=lambda path: processed.append(path.name),  # leaves the file in place
        require_ready_file=False,
        stability_seconds=0.05,
    )

    create_test_pdf(scan, ["F1", "B1"])
    handler._mark_pending(scan)  # as the file's events would
    assert wait_until(lambda: scan in handler.processed_files)

    stuck = temp_dirs["ingest"] / "stuck.txt"
    scan.rename(stuck)
    handler.on_moved(FileMovedEvent(str(scan), str(stuck)))
    create_test_pdf(scan, ["F1", "F2", "B2", "B1"])
    handler._mark_pending(scan)  # as the new file's events would

    assert wait_until(lambda: processed == ["scan.pdf", "scan.pdf"])


def test_watcher_processes_a_file_that_settles_after_startup(temp_dirs, monkeypatch):
    """Test that a file still being written at startup is processed without a further event."""
    import duplexer.io_utils

    scan = temp_dirs["ingest"] / "scan.pdf"
    create_test_pdf(scan, ["F1", "B1"])  # its events happen before the watcher starts

    # The first check finds the upload still in progress, however long the watcher took to start.
    real_is_file_ready = duplexer.io_utils.is_file_ready
    checks: list[Path] = []

    def is_file_ready(file_path: Path, *args) -> bool:
        checks.append(file_path)
        return len(checks) > 1 and real_is_file_ready(file_path, *args)

    monkeypatch.setattr(duplexer.io_utils, "is_file_ready", is_file_ready)

    processed: list[str] = []
    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=lambda path: processed.append(path.name),
        pattern="*.pdf",
        stability_seconds=0.1,
    )
    with watching(watcher):
        assert wait_until(lambda: processed)

    assert processed == ["scan.pdf"]


def test_handler_leaves_a_path_alone_that_is_no_longer_a_file(temp_dirs):
    """Test that a queued path replaced by a directory isn't processed."""
    scan = temp_dirs["ingest"] / "scan.pdf"
    scan.mkdir()

    processed: list[str] = []
    handler = ProcessingHandler(
        pattern="*.pdf",
        process_callback=lambda path: processed.append(path.name),
        require_ready_file=False,
        stability_seconds=0.05,
    )
    handler._check_file_ready(scan)  # as the queued check would, once it fires

    assert processed == []
    assert handler.pending_files == {}


def test_watcher_leaves_a_directory_matching_the_pattern_alone(temp_dirs):
    """Test that a directory named like a PDF isn't processed."""
    folder = temp_dirs["ingest"] / "folder.pdf"
    folder.mkdir()
    create_test_pdf(folder / "inside.pdf", ["F1", "B1"])

    processed: list[str] = []
    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=lambda path: processed.append(path.name),
        pattern="*.pdf",
        stability_seconds=0.05,
    )

    assert watcher.scan_once() == 0
    assert processed == []


def test_watch_returns_after_the_running_file(temp_dirs, tmp_path):
    """Test that a stop lets the file being processed finish before `watch()` returns."""
    first = temp_dirs["ingest"] / "first.pdf"
    heartbeat = tmp_path / "duplexer.alive"
    started = Event()
    release = Event()
    events: list[str] = []

    def callback(path: Path):
        events.append(f"start {path.name}")
        started.set()
        release.wait(timeout=30)
        events.append(f"end {path.name}")

    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=callback,
        pattern="*.pdf",
        stability_seconds=0.1,
        heartbeat_file=heartbeat,
    )

    with watching(watcher) as watcher_thread:
        try:
            assert heartbeat.exists()
            create_test_pdf(first, ["F1", "B1"])
            assert started.wait(timeout=10)

            watcher.stop()
            # The heartbeat goes when the watch loop has woken up and is shutting down.
            assert wait_until(lambda: not heartbeat.exists())
            watcher_thread.join(timeout=0.5)
            assert watcher_thread.is_alive()
        finally:
            release.set()

        watcher_thread.join(timeout=5)
        assert not watcher_thread.is_alive()
    assert events == ["start first.pdf", "end first.pdf"]


def test_watcher_returns_after_a_second_stop_signal_while_the_observer_stops(temp_dirs):
    """Test that a stop signal arriving while the observer stops doesn't stop it again.

    The observer's stop() holds locks that aren't reentrant. A second signal, such as Ctrl+C after
    `docker stop`, runs its handler on the thread that is inside that call.
    """
    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=lambda path: None,
        stability_seconds=0.05,
    )
    signals_during_stop: list[int] = []

    with watching(watcher) as watcher_thread:
        observer = watcher.observer
        assert observer is not None
        stop_observer = observer.stop
        inside_stop = Lock()  # not reentrant, as the observer's own

        def stop() -> None:
            # A timeout instead of the deadlock, so the test fails rather than hangs.
            assert inside_stop.acquire(timeout=2), "stopped the observer inside its own stop()"
            try:
                if not signals_during_stop:
                    signals_during_stop.append(signal.SIGINT)
                    watcher._signal_handler(signal.SIGINT, None)
                stop_observer()
            finally:
                inside_stop.release()

        observer.stop = stop
        watcher._signal_handler(signal.SIGTERM, None)

        watcher_thread.join(timeout=5)
        assert not watcher_thread.is_alive()
    assert signals_during_stop == [signal.SIGINT]
    assert not observer.is_alive()


def test_watcher_stop_lets_no_check_start_a_file(temp_dirs, monkeypatch):
    """Test that a check due right after a stop, before the watch loop wakes up, does nothing."""
    import duplexer.io_utils

    scan = temp_dirs["ingest"] / "scan.pdf"
    create_test_pdf(scan, ["F1", "B1"])
    monkeypatch.setattr(duplexer.io_utils, "is_file_ready", lambda *args: True)
    processed: list[str] = []
    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=lambda path: processed.append(path.name),
        stability_seconds=0.05,
    )
    handler = watcher.handler = ProcessingHandler(
        pattern="*.pdf",
        process_callback=watcher.process_callback,
        require_ready_file=False,
        stability_seconds=0.05,
    )

    watcher.stop()
    handler._check_file_ready(scan)  # as a timer that fired just after the stop

    assert processed == []


def test_handler_starts_no_file_when_stopped_during_its_readiness_check(temp_dirs, monkeypatch):
    """Test that a stop signal arriving while a file's readiness is checked keeps it unprocessed."""
    import duplexer.io_utils

    scan = temp_dirs["ingest"] / "scan.pdf"
    create_test_pdf(scan, ["F1", "B1"])
    processed: list[str] = []
    handler = ProcessingHandler(
        pattern="*.pdf",
        process_callback=lambda path: processed.append(path.name),
        require_ready_file=False,
        stability_seconds=0.05,
    )

    def is_file_ready(*args) -> bool:
        handler.stop_new_checks()  # as the signal handler, run by the thread doing this check
        return True

    monkeypatch.setattr(duplexer.io_utils, "is_file_ready", is_file_ready)
    handler._check_file_ready(scan)

    assert processed == []


def test_handler_shutdown_waits_for_the_running_file_and_cancels_pending_checks(
    temp_dirs, monkeypatch
):
    """Test that shutdown waits for the file being processed and cancels checks not yet due."""
    import duplexer.io_utils

    first, pending = (temp_dirs["ingest"] / f"{name}.pdf" for name in ("a", "b"))
    for path in (first, pending):
        create_test_pdf(path, ["F1", "B1"])
    monkeypatch.setattr(duplexer.io_utils, "is_file_ready", lambda *args: True)
    started = Event()
    release = Event()
    events: list[str] = []

    def callback(path: Path):
        events.append(f"start {path.name}")
        if path == first:
            started.set()
            release.wait(timeout=30)
        events.append(f"end {path.name}")

    handler = ProcessingHandler(
        pattern="*.pdf",
        process_callback=callback,
        require_ready_file=False,
        stability_seconds=30.0,
    )
    Thread(target=handler._check_file_ready, args=(first,), daemon=True).start()
    assert started.wait(timeout=10)
    handler._mark_pending(pending)
    timer = handler.pending_files[pending]

    stopper = Thread(target=handler.shutdown, daemon=True)
    stopper.start()
    try:
        assert wait_until(lambda: not timer.is_alive(), timeout=10)  # well before it is due
        stopper.join(timeout=0.3)
        assert stopper.is_alive()
    finally:
        release.set()

    stopper.join(timeout=5)
    assert not stopper.is_alive()
    handler._mark_pending(pending)  # as an event that arrives after shutdown
    assert handler.pending_files == {}
    assert events == ["start a.pdf", "end a.pdf"]


def _count_beat_attempts(watcher: FileWatcher, monkeypatch) -> Callable[[], int]:
    """Count the watcher's finished attempts to beat, whether or not they touched the heartbeat."""
    real_beat = watcher._beat
    attempts = 0

    def beat() -> None:
        nonlocal attempts
        real_beat()
        attempts += 1

    monkeypatch.setattr(watcher, "_beat", beat)
    return lambda: attempts


def _assert_no_more_beats(heartbeat: Path, beat_attempts: Callable[[], int]) -> int:
    """Assert that the watcher's next beat attempt leaves the heartbeat alone; return its time."""
    # An attempt already under way may still touch it.
    under_way = beat_attempts() + 1
    assert wait_until(lambda: beat_attempts() >= under_way)
    last_beat = heartbeat.stat().st_mtime_ns
    next_one = beat_attempts() + 1
    assert wait_until(lambda: beat_attempts() >= next_one)
    assert heartbeat.stat().st_mtime_ns == last_beat
    return last_beat


def test_watcher_beats_while_watching_and_stops_after_stop(temp_dirs, tmp_path):
    """Test that the heartbeat file keeps being touched while watching, and is gone after stop()."""
    heartbeat = tmp_path / "duplexer.alive"
    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=lambda path: None,
        heartbeat_file=heartbeat,
    )
    with watching(watcher) as thread:
        assert wait_until(heartbeat.exists)
        first_beat = heartbeat.stat().st_mtime_ns
        assert wait_until(
            lambda: heartbeat.exists() and heartbeat.stat().st_mtime_ns > first_beat, timeout=5
        )
    assert not thread.is_alive()
    assert not heartbeat.exists()


@pytest.mark.parametrize("dies", ["observer", "emitter"])
def test_watcher_stops_beating_when_it_receives_no_more_events(
    temp_dirs, tmp_path, monkeypatch, dies
):
    """Test that a watcher whose observer or emitter has ended no longer looks alive.

    An emitter ends on its own when the watched directory is removed, while the observer's own
    thread keeps running.
    """
    heartbeat = tmp_path / "duplexer.alive"
    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=lambda path: None,
        heartbeat_file=heartbeat,
    )
    beat_attempts = _count_beat_attempts(watcher, monkeypatch)
    with watching(watcher):
        assert wait_until(heartbeat.exists)
        assert watcher.observer is not None
        threads = [watcher.observer] if dies == "observer" else list(watcher.observer.emitters)
        assert threads
        for dying in threads:
            dying.stop()
            dying.join(timeout=5)
        _assert_no_more_beats(heartbeat, beat_attempts)


def test_watcher_stops_beating_when_its_emitter_dies_during_the_startup_wait(
    temp_dirs, tmp_path, monkeypatch
):
    """Test that the startup wait for waiting files beats, but only while events are delivered."""
    heartbeat = tmp_path / "duplexer.alive"
    create_test_pdf(temp_dirs["ingest"] / "scan.pdf", ["F1", "B1"])
    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=lambda path: None,
        stability_seconds=30,
        heartbeat_file=heartbeat,
    )
    beat_attempts = _count_beat_attempts(watcher, monkeypatch)
    with watching(watcher):
        assert wait_until(heartbeat.exists)
        first_beat = heartbeat.stat().st_mtime_ns
        # Still within the 30-second wait, so these beats come from it.
        assert wait_until(lambda: heartbeat.stat().st_mtime_ns > first_beat)
        assert watcher.observer is not None
        for emitter in list(watcher.observer.emitters):
            emitter.stop()
            emitter.join(timeout=5)
        _assert_no_more_beats(heartbeat, beat_attempts)


def test_watcher_stops_beating_while_event_handling_is_stuck(temp_dirs, tmp_path, monkeypatch):
    """Test that the heartbeat stops while event handling holds the handler's lock, and resumes."""
    heartbeat = tmp_path / "duplexer.alive"
    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=lambda path: None,
        heartbeat_file=heartbeat,
    )
    beat_attempts = _count_beat_attempts(watcher, monkeypatch)
    with watching(watcher):
        assert wait_until(heartbeat.exists)
        assert watcher.handler is not None
        with watcher.handler.pending_lock:  # as a handler stuck in a stat call would hold it
            last_beat = _assert_no_more_beats(heartbeat, beat_attempts)
        assert wait_until(lambda: heartbeat.stat().st_mtime_ns > last_beat)


def test_is_watching_survives_a_stop_while_it_checks_the_emitters():
    """Test the check against a stop signal that clears the emitters in the middle of it."""

    class Emitter:
        def is_alive(self) -> bool:
            observer.emitters.clear()  # as observer.stop() does, from another thread
            return True

    class Observer:
        def __init__(self):
            self.emitters = {Emitter(), Emitter()}

        def is_alive(self) -> bool:
            return True

    observer = Observer()
    assert _is_watching(observer)  # type: ignore[arg-type]


def test_scan_once_writes_no_heartbeat(temp_dirs, tmp_path):
    """Test that `--once` leaves no heartbeat behind: it isn't a long-running watcher."""
    heartbeat = tmp_path / "duplexer.alive"
    create_test_pdf(temp_dirs["ingest"] / "scan.pdf", ["F1", "B1"])
    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=lambda path: None,
        stability_seconds=0.2,
        heartbeat_file=heartbeat,
    )

    assert watcher.scan_once() == 1
    assert not heartbeat.exists()
