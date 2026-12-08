"""Integration test for live file watching."""

import shutil
import time
from pathlib import Path
from threading import Thread

from conftest import create_test_pdf
from duplexer.watcher import FileWatcher


def test_live_file_watching(temp_dirs, tmp_path):
    """Test that watcher detects and processes files added after startup."""
    # Create a test PDF outside the watched directory
    source_pdf = tmp_path / "source.pdf"
    create_test_pdf(source_pdf, ["F1", "F2", "B2", "B1"])

    # Track processed files
    processed = []
    process_completed = []

    def callback(path: Path):
        processed.append(path.name)
        # Simulate processing by creating output
        output = temp_dirs["completed"] / f"{path.stem}.duplex{path.suffix}"
        output.write_text("processed")
        process_completed.append(True)

    # Start watcher with very short stability time for faster test
    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=callback,
        pattern="*.pdf",
        stability_seconds=0.5,
        poll_interval=0.5,
    )

    # Run watcher in background thread
    watcher_thread = Thread(target=watcher.watch, daemon=True)
    watcher_thread.start()

    # Give watcher time to initialize
    time.sleep(1)

    # Now copy the file into the watched directory
    dest_pdf = temp_dirs["ingest"] / "test.pdf"
    shutil.copy(source_pdf, dest_pdf)

    # Wait for file to be stable and processed (stability + processing time)
    max_wait = 5
    start_time = time.time()
    while len(processed) == 0 and (time.time() - start_time) < max_wait:
        time.sleep(0.2)

    # Stop watcher
    watcher.stop()
    time.sleep(0.5)

    # Verify file was processed
    assert len(processed) == 1, f"Expected 1 file processed, got {len(processed)}"
    assert "test.pdf" in processed
    assert (temp_dirs["completed"] / "test.duplex.pdf").exists()


def test_live_file_watching_with_modification(temp_dirs, tmp_path):
    """Test that watcher processes file after it becomes stable."""
    processed = []

    def callback(path: Path):
        processed.append(path.name)

    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=callback,
        pattern="*.pdf",
        stability_seconds=0.5,
    )

    # Run watcher in background
    watcher_thread = Thread(target=watcher.watch, daemon=True)
    watcher_thread.start()
    time.sleep(1)

    # Create a file and keep modifying it
    test_file = temp_dirs["ingest"] / "growing.pdf"
    create_test_pdf(test_file, ["F1", "B1"])

    # Modify it a few times
    for _i in range(3):
        time.sleep(0.2)
        test_file.touch()

    # Now wait for stability + processing
    time.sleep(1.5)

    watcher.stop()
    time.sleep(0.5)

    # Should be processed exactly once after becoming stable
    assert len(processed) == 1
    assert "growing.pdf" in processed


def _wait_for(condition, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while not condition() and time.time() < deadline:
        time.sleep(0.1)


def test_live_watching_processes_file_renamed_inside_ingest(temp_dirs):
    """Test that an upload renamed into place inside the folder, as many clients do, is processed."""
    processed = []

    watcher = FileWatcher(
        input_dir=temp_dirs["ingest"],
        process_callback=lambda path: processed.append(path.name),
        pattern="*.pdf",
        stability_seconds=0.3,
    )
    watcher_thread = Thread(target=watcher.watch, daemon=True)
    watcher_thread.start()
    time.sleep(0.5)

    try:
        partial = temp_dirs["ingest"] / "x.pdf.part"
        create_test_pdf(partial, ["F1", "B1"])
        time.sleep(0.5)  # Let the .part file's events pass, so only the rename can trigger the PDF
        partial.rename(temp_dirs["ingest"] / "x.pdf")

        _wait_for(lambda: processed)
    finally:
        watcher.stop()
        watcher_thread.join(timeout=5)

    assert processed == ["x.pdf"]


def test_live_watching_processes_pdf_when_ready_file_is_renamed_into_place(temp_dirs, tmp_path):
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
    watcher_thread = Thread(target=watcher.watch, daemon=True)
    watcher_thread.start()
    time.sleep(0.5)

    try:
        shutil.copy(source_pdf, temp_dirs["ingest"] / "scan.pdf")
        marker = temp_dirs["ingest"] / "scan.pdf.ready.tmp"
        marker.touch()
        time.sleep(0.8)  # The PDF's check runs and finds no .ready file
        assert processed == []

        marker.rename(temp_dirs["ingest"] / "scan.pdf.ready")

        _wait_for(lambda: processed)
    finally:
        watcher.stop()
        watcher_thread.join(timeout=5)

    assert processed == ["scan.pdf"]
