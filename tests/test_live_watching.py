"""Integration test for live file watching."""

import shutil
from pathlib import Path

from conftest import (
    create_test_pdf,
    touch_and_wait_until_seen,
    wait_until,
    watching,
)
from duplexer.watcher import FileWatcher


def test_live_file_watching(temp_dirs, tmp_path):
    """Test that watcher detects and processes files added after startup."""
    # Create a test PDF outside the watched directory
    source_pdf = tmp_path / "source.pdf"
    create_test_pdf(source_pdf, ["F1", "F2", "B2", "B1"])

    # Track processed files
    processed = []

    def callback(path: Path):
        processed.append(path.name)
        # Simulate processing by creating output
        output = temp_dirs["completed"] / f"{path.stem}.duplex{path.suffix}"
        output.write_text("processed")

    # Start watcher with very short stability time for faster test
    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=callback,
        pattern="*.pdf",
        stability_seconds=0.2,
    )

    with watching(watcher):
        # Now copy the file into the watched directory
        dest_pdf = temp_dirs["ingest"] / "test.pdf"
        shutil.copy(source_pdf, dest_pdf)

        # Wait for file to be stable and processed
        assert wait_until(lambda: (temp_dirs["completed"] / "test.duplex.pdf").exists())

    assert processed == ["test.pdf"]


def test_watcher_processes_uppercase_extensions(temp_dirs, tmp_path):
    """Test that `*.pdf` also takes the `.PDF` that many scanners write, waiting or new."""
    source_pdf = tmp_path / "source.pdf"
    create_test_pdf(source_pdf, ["F1", "B1"])
    shutil.copy(source_pdf, temp_dirs["ingest"] / "WAITING.PDF")
    processed = []

    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=lambda path: processed.append(path.name),
        pattern="*.pdf",
        stability_seconds=0.2,
    )
    with watching(watcher):
        assert wait_until(lambda: processed == ["WAITING.PDF"])
        shutil.copy(source_pdf, temp_dirs["ingest"] / "NEW.PDF")
        assert wait_until(lambda: processed == ["WAITING.PDF", "NEW.PDF"])


def test_live_file_watching_with_modification(temp_dirs, held_timers, readiness_checks):
    """Test that watcher processes file after it becomes stable."""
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

        # Create a file and keep modifying it, each time once the watcher has seen the change
        test_file = temp_dirs["ingest"] / "growing.pdf"
        create_test_pdf(test_file, ["F1", "B1"])
        for _i in range(3):
            touch_and_wait_until_seen(handler, test_file)

        # Each change replaced the check before it. One left running would check the file again.
        with handler.pending_lock:  # so no event replaces a check meanwhile
            running = [timer for timer in held_timers.timers if not timer.finished.is_set()]
            assert running == [handler.pending_files[test_file]]

        held_timers.release()
        assert wait_until(lambda: processed)
        assert wait_until(lambda: not handler.pending_files)

    # Should be processed exactly once after becoming stable
    assert processed == ["growing.pdf"]
    assert readiness_checks == [("growing.pdf", True)]


def test_live_watching_processes_file_renamed_inside_ingest(temp_dirs):
    """Test that an upload renamed into place inside the folder, as many clients do, is processed."""
    processed = []

    # Written before the watcher starts, so only the rename can trigger the PDF
    partial = temp_dirs["ingest"] / "x.pdf.part"
    create_test_pdf(partial, ["F1", "B1"])

    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=lambda path: processed.append(path.name),
        pattern="*.pdf",
        stability_seconds=0.3,
    )
    with watching(watcher):
        partial.rename(temp_dirs["ingest"] / "x.pdf")

        assert wait_until(lambda: processed)

    assert processed == ["x.pdf"]


def test_live_watching_processes_pdf_when_ready_file_is_renamed_into_place(
    temp_dirs, tmp_path, held_timers, readiness_checks
):
    """Test that renaming to a .ready name in ready-file mode releases the PDF, like creating it."""
    source_pdf = tmp_path / "source.pdf"
    create_test_pdf(source_pdf, ["F1", "B1"])
    processed = []

    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=lambda path: processed.append(path.name),
        pattern="*.pdf",
        stability_seconds=0.3,
        require_ready_file=True,
    )
    scan = temp_dirs["ingest"] / "scan.pdf"
    with watching(watcher):
        handler = watcher.handler
        assert handler is not None
        shutil.copy(source_pdf, scan)
        marker = temp_dirs["ingest"] / "scan.pdf.ready.tmp"
        marker.touch()
        assert wait_until(lambda: scan in handler.pending_files)
        held_timers.release()
        # The PDF's check runs and finds no .ready file
        assert wait_until(lambda: ("scan.pdf", False) in readiness_checks)
        assert wait_until(lambda: scan not in handler.pending_files)
        assert processed == []

        held_timers.hold()
        marker.rename(temp_dirs["ingest"] / "scan.pdf.ready")
        # The rename's event schedules the next check
        assert wait_until(lambda: scan in handler.pending_files)
        held_timers.release()
        assert wait_until(lambda: processed)

    assert processed == ["scan.pdf"]
