"""Test fixtures and utilities."""

import os
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from pypdf import PdfReader, PdfWriter
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

import duplexer.io_utils
import duplexer.watcher
from duplexer.io_utils import FileState
from duplexer.watcher import FileWatcher, ProcessingHandler


def wait_until(condition: Callable[[], object], timeout: float = 5.0) -> bool:
    """Poll `condition` until it holds or `timeout` seconds pass, and return whether it held.

    Tests wait through this rather than sleep for a fixed time, so they don't fail on a slow runner
    or wait longer than needed on a fast one. Waiting for something that shouldn't happen, give it
    a short timeout.
    """
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


@contextmanager
def watching(watcher: FileWatcher) -> Iterator[threading.Thread]:
    """Run `watcher.watch()` on a thread, from when it has listed the files waiting at startup.

    From then on, a file the test creates reaches the watcher only through the observer's events,
    which the observer delivers from before that list.
    """
    listed = threading.Event()
    list_files = watcher._matching_files

    def matching_files() -> list[Path]:
        files = list_files()
        listed.set()
        return files

    watcher._matching_files = matching_files
    thread = threading.Thread(target=watcher.watch, daemon=True)
    thread.start()
    try:
        assert listed.wait(timeout=5)
        yield thread
    finally:
        watcher.stop()
        thread.join(timeout=5)


class HeldTimers:
    """The watcher's check timers, held back while the test holds them."""

    def __init__(self) -> None:
        self.timers: list[threading.Timer] = []  # every timer held, in order
        self._waiting: list[threading.Timer] = []
        self._holding = True
        self._lock = threading.Lock()

    def add(self, timer: threading.Timer) -> None:
        with self._lock:
            if self._holding:
                self.timers.append(timer)
                self._waiting.append(timer)
                return
        threading.Thread.start(timer)

    def hold(self) -> None:
        """Hold the timers created from now on, until `release()`."""
        with self._lock:
            self._holding = True

    def release(self) -> None:
        """Start the held timers, and new ones as usual from now on."""
        with self._lock:
            self._holding = False
            waiting, self._waiting = self._waiting, []
        for timer in waiting:
            threading.Thread.start(timer)


@pytest.fixture
def held_timers(monkeypatch) -> HeldTimers:
    """Keep the watcher's checks from running until the test calls `release()`.

    Changes the test makes meanwhile can only replace checks, never race one that is due.
    """
    held = HeldTimers()

    class HeldTimer(threading.Timer):
        def start(self) -> None:
            held.add(self)

    monkeypatch.setattr(duplexer.watcher.threading, "Timer", HeldTimer)
    return held


def touch_and_wait_until_seen(handler: ProcessingHandler, path: Path) -> None:
    """Give `path` a new modification time, then wait until a check against it is scheduled."""
    touched = path.stat().st_mtime_ns + 1_000_000_000
    os.utime(path, ns=(touched, touched))

    def check_scheduled() -> bool:
        timer = handler.pending_files.get(path)
        state = tuple(timer.args)[1] if timer is not None else None
        return isinstance(state, FileState) and state.mtime_ns == touched

    assert wait_until(check_scheduled)


@pytest.fixture
def readiness_checks(monkeypatch) -> list[tuple[str, bool]]:
    """Record each readiness check the watcher makes, as (file name, result), in order."""
    real_is_file_ready = duplexer.io_utils.is_file_ready
    checks: list[tuple[str, bool]] = []

    def is_file_ready(file_path: Path, *args) -> bool:
        ready = real_is_file_ready(file_path, *args)
        checks.append((file_path.name, ready))
        return ready

    monkeypatch.setattr(duplexer.io_utils, "is_file_ready", is_file_ready)
    return checks


def create_labeled_page(width: float, height: float, label: str) -> PdfWriter:
    """
    Create a PDF page with a text label using reportlab.

    Args:
        width: Page width in points
        height: Page height in points
        label: Text to display on the page

    Returns:
        PdfWriter with a single labeled page
    """
    import io

    # Create PDF in memory
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=(width, height))

    # Draw label in center
    c.setFont("Helvetica-Bold", 48)
    text_width = c.stringWidth(label, "Helvetica-Bold", 48)
    x = (width - text_width) / 2
    y = height / 2
    c.drawString(x, y, label)

    c.save()

    # Convert to PdfWriter
    buffer.seek(0)
    reader = PdfReader(buffer)
    writer = PdfWriter()
    writer.add_page(reader.pages[0])

    return writer


def create_test_pdf(output_path: Path, page_labels: list[str]) -> None:
    """
    Create a test PDF with labeled pages.

    Args:
        output_path: Where to write the PDF
        page_labels: List of labels for each page (e.g., ["F1", "F2", "B2", "B1"])
    """
    writer = PdfWriter()

    for label in page_labels:
        page_writer = create_labeled_page(letter[0], letter[1], label)
        writer.add_page(page_writer.pages[0])

    with open(output_path, "wb") as f:
        writer.write(f)


@pytest.fixture
def temp_dirs(tmp_path):
    """Create temporary directory structure for testing."""
    ingest = tmp_path / "ingest"
    completed = tmp_path / "completed"
    archive = ingest / "archive"
    failed = ingest / "failed"

    ingest.mkdir()
    completed.mkdir()
    archive.mkdir()
    failed.mkdir()

    return {
        "root": tmp_path,
        "ingest": ingest,
        "completed": completed,
        "archive": archive,
        "failed": failed,
    }


@pytest.fixture
def sample_duplex_pdf(tmp_path):
    """Create a sample duplex-scanned PDF: F1, F2, F3, B3, B2, B1."""
    pdf_path = tmp_path / "sample.pdf"
    create_test_pdf(pdf_path, ["F1", "F2", "F3", "B3", "B2", "B1"])
    return pdf_path


@pytest.fixture
def odd_page_pdf(tmp_path):
    """Create a PDF with odd page count: F1, F2, B2, B1."""
    pdf_path = tmp_path / "odd.pdf"
    create_test_pdf(pdf_path, ["F1", "F2", "F3", "B3", "B2"])
    return pdf_path


@pytest.fixture
def even_no_reverse_pdf(tmp_path):
    """Create a PDF with backs not reversed: F1, F2, B1, B2."""
    pdf_path = tmp_path / "no_reverse.pdf"
    create_test_pdf(pdf_path, ["F1", "F2", "B1", "B2"])
    return pdf_path


@pytest.fixture
def zero_page_pdf(tmp_path):
    """Create a valid PDF without pages."""
    pdf_path = tmp_path / "zero_pages.pdf"
    with open(pdf_path, "wb") as f:
        PdfWriter().write(f)
    return pdf_path


@pytest.fixture
def broken_page_tree_pdf(tmp_path):
    """Create a PDF that opens, but whose page tree is not a dictionary."""
    from pypdf.generic import NameObject, NumberObject

    writer = PdfWriter()
    writer.add_blank_page(width=letter[0], height=letter[1])
    writer._root_object[NameObject("/Pages")] = NumberObject(5)
    pdf_path = tmp_path / "broken_page_tree.pdf"
    with open(pdf_path, "wb") as f:
        writer.write(f)
    return pdf_path
