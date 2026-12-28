"""Tests for process_pdf_file function."""

import os
import shutil
import stat
from pathlib import Path

import pytest
from pypdf import PdfReader, PdfWriter

import duplexer.cli
import duplexer.interleave
from conftest import create_test_pdf
from duplexer.cli import process_pdf_file


def _process(input_pdf: Path, temp_dirs: dict[str, Path]) -> None:
    process_pdf_file(
        file_path=input_pdf,
        output_dir=temp_dirs["completed"],
        archive_dir=temp_dirs["archive"],
        failed_dir=temp_dirs["failed"],
        output_suffix=".duplex",
        reverse_backs=True,
        insert_blank_lastback=False,
    )


def _page_count(pdf: Path) -> int:
    return len(PdfReader(pdf).pages)


def _pdfs(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.glob("*.pdf"))


class _Killed(BaseException):
    """Stands in for the process being killed: no handler in process_pdf_file catches it."""


def test_process_pdf_file_success(temp_dirs):
    """Test successful PDF processing."""
    # Create input PDF
    input_pdf = temp_dirs["ingest"] / "test.pdf"
    create_test_pdf(input_pdf, ["F1", "F2", "B2", "B1"])

    process_pdf_file(
        file_path=input_pdf,
        output_dir=temp_dirs["completed"],
        archive_dir=temp_dirs["archive"],
        failed_dir=temp_dirs["failed"],
        output_suffix=".duplex",
        reverse_backs=True,
        insert_blank_lastback=False,
    )

    # Check output exists
    output_pdf = temp_dirs["completed"] / "test.duplex.pdf"
    assert output_pdf.exists()

    # Check original archived
    archived = temp_dirs["archive"] / "test.pdf"
    assert archived.exists()
    assert not input_pdf.exists()


def test_process_pdf_file_invalid_pdf(temp_dirs):
    """Test handling of invalid PDF."""
    # Create invalid PDF
    input_pdf = temp_dirs["ingest"] / "invalid.pdf"
    input_pdf.write_text("not a pdf")

    process_pdf_file(
        file_path=input_pdf,
        output_dir=temp_dirs["completed"],
        archive_dir=temp_dirs["archive"],
        failed_dir=temp_dirs["failed"],
        output_suffix=".duplex",
        reverse_backs=True,
        insert_blank_lastback=False,
    )

    # Check moved to failed
    failed_pdf = temp_dirs["failed"] / "invalid.pdf"
    assert failed_pdf.exists()
    assert not input_pdf.exists()

    # No output created
    output_pdf = temp_dirs["completed"] / "invalid.duplex.pdf"
    assert not output_pdf.exists()


def test_failed_scan_gets_a_note_with_the_reason(temp_dirs):
    """Someone who looks for a missing document sees the folder, not the container's log."""
    input_pdf = temp_dirs["ingest"] / "scan.pdf"
    create_test_pdf(input_pdf, ["F1", "F2", "B1"])
    _process(input_pdf, temp_dirs)
    input_pdf.write_text("not a pdf")
    _process(input_pdf, temp_dirs)

    failed = temp_dirs["failed"]
    assert "Page count 3 is odd" in (failed / "scan.pdf.txt").read_text()
    assert "Failed to read PDF" in (failed / "scan_1.pdf.txt").read_text()


def test_note_of_a_retried_scan_is_replaced_when_it_fails_again(temp_dirs):
    """The name is free again after the retry, so the old note would explain the wrong failure."""
    input_pdf = temp_dirs["ingest"] / "scan.pdf"
    create_test_pdf(input_pdf, ["F1", "F2", "B1"])
    _process(input_pdf, temp_dirs)
    (temp_dirs["failed"] / "scan.pdf").unlink()
    input_pdf.write_text("not a pdf")
    _process(input_pdf, temp_dirs)

    assert sorted(p.name for p in temp_dirs["failed"].iterdir()) == ["scan.pdf", "scan.pdf.txt"]
    assert "Failed to read PDF" in (temp_dirs["failed"] / "scan.pdf.txt").read_text()


def test_failed_scan_is_moved_even_if_the_note_cannot_be_written(temp_dirs, caplog):
    """The note is an extra: without it, the input must still leave /ingest."""
    input_pdf = temp_dirs["ingest"] / "scan.pdf"
    ready_file = temp_dirs["ingest"] / "scan.pdf.ready"
    input_pdf.write_text("not a pdf")
    ready_file.touch()
    (temp_dirs["failed"] / "scan.pdf.txt").mkdir()

    _process(input_pdf, temp_dirs)

    assert (temp_dirs["failed"] / "scan.pdf").exists()
    assert list(temp_dirs["ingest"].glob("scan.pdf*")) == []
    assert "Failed to write scan.pdf.txt" in caplog.text


def test_process_pdf_file_rejects_a_scan_that_changes_meanwhile(temp_dirs, monkeypatch, caplog):
    """The pages are read one by one, so the output could mix the pages of two scans."""
    input_pdf = temp_dirs["ingest"] / "scan.pdf"
    create_test_pdf(input_pdf, ["F1", "F2", "B2", "B1"])
    create_test_pdf(temp_dirs["ingest"] / "later.pdf", ["G1", "G2", "C2", "C1"])
    later = (temp_dirs["ingest"] / "later.pdf").read_bytes()
    mtime = input_pdf.stat().st_mtime + 1

    def read_then_overwrite(source):
        reader = PdfReader(source)
        input_pdf.write_bytes(later)
        os.utime(input_pdf, (mtime, mtime))
        return reader

    monkeypatch.setattr(duplexer.interleave, "PdfReader", read_then_overwrite)
    _process(input_pdf, temp_dirs)

    assert list(temp_dirs["completed"].iterdir()) == []
    assert _pdfs(temp_dirs["archive"]) == []
    # The later scan is kept, whether it failed along with this one or waits for a run of its own.
    [kept] = temp_dirs["ingest"].rglob("scan.pdf")
    assert kept.read_bytes() == later
    assert "changed while it was being processed" in caplog.text


def test_process_pdf_file_odd_pages_no_blank(temp_dirs):
    """Test odd page count without blank insertion."""
    # Create odd-page PDF
    input_pdf = temp_dirs["ingest"] / "odd.pdf"
    create_test_pdf(input_pdf, ["F1", "F2", "B2"])

    process_pdf_file(
        file_path=input_pdf,
        output_dir=temp_dirs["completed"],
        archive_dir=temp_dirs["archive"],
        failed_dir=temp_dirs["failed"],
        output_suffix=".duplex",
        reverse_backs=True,
        insert_blank_lastback=False,
    )

    # Should move to failed
    failed_pdf = temp_dirs["failed"] / "odd.pdf"
    assert failed_pdf.exists()
    assert not input_pdf.exists()


def test_process_pdf_file_odd_pages_with_blank(temp_dirs):
    """Test odd page count with blank insertion."""
    # Create odd-page PDF
    input_pdf = temp_dirs["ingest"] / "odd.pdf"
    create_test_pdf(input_pdf, ["F1", "F2", "B2"])

    process_pdf_file(
        file_path=input_pdf,
        output_dir=temp_dirs["completed"],
        archive_dir=temp_dirs["archive"],
        failed_dir=temp_dirs["failed"],
        output_suffix=".duplex",
        reverse_backs=True,
        insert_blank_lastback=True,
    )

    # Should succeed
    output_pdf = temp_dirs["completed"] / "odd.duplex.pdf"
    assert output_pdf.exists()

    archived = temp_dirs["archive"] / "odd.pdf"
    assert archived.exists()


def test_process_pdf_file_keeps_existing_output(temp_dirs):
    """An output the consumer hasn't taken yet is never replaced by a scan with the same name."""
    existing_output = temp_dirs["completed"] / "test.duplex.pdf"
    create_test_pdf(existing_output, ["EARLIER"])
    existing_bytes = existing_output.read_bytes()

    input_pdf = temp_dirs["ingest"] / "test.pdf"
    create_test_pdf(input_pdf, ["F1", "B1"])

    _process(input_pdf, temp_dirs)

    assert existing_output.read_bytes() == existing_bytes
    assert _page_count(temp_dirs["completed"] / "test.duplex_1.pdf") == 2
    assert (temp_dirs["archive"] / "test.pdf").exists()
    assert not input_pdf.exists()


def test_process_pdf_file_temp_output_is_not_a_pdf(temp_dirs, monkeypatch):
    """No .pdf appears in the output dir before the final rename.

    paperless-ngx consumes the output dir, so the temporary file must not end in .pdf.
    """
    from duplexer.interleave import interleave_duplex

    input_pdf = temp_dirs["ingest"] / "test.pdf"
    create_test_pdf(input_pdf, ["F1", "F2", "B2", "B1"])
    seen = {}

    def recording_interleave(input_path, output_path, **kwargs):
        seen["tmp_path"] = output_path
        seen["pdfs_before"] = sorted(temp_dirs["completed"].glob("*.pdf"))
        interleave_duplex(input_path, output_path, **kwargs)
        seen["pdfs_after"] = sorted(temp_dirs["completed"].glob("*.pdf"))

    monkeypatch.setattr("duplexer.cli.interleave_duplex", recording_interleave)

    process_pdf_file(
        file_path=input_pdf,
        output_dir=temp_dirs["completed"],
        archive_dir=temp_dirs["archive"],
        failed_dir=temp_dirs["failed"],
        output_suffix=".duplex",
        reverse_backs=True,
        insert_blank_lastback=False,
    )

    assert seen["tmp_path"].parent == temp_dirs["completed"]
    assert seen["tmp_path"].name.endswith(".pdf.part")
    assert seen["pdfs_before"] == []
    assert seen["pdfs_after"] == []
    assert list(temp_dirs["completed"].iterdir()) == [temp_dirs["completed"] / "test.duplex.pdf"]


@pytest.mark.parametrize("umask", [0o022, 0o002, 0o077])
def test_published_pdf_gets_the_mode_of_a_new_file(temp_dirs, umask):
    """Consumers running as another user, such as paperless-ngx, must be able to read the output."""
    input_pdf = temp_dirs["ingest"] / "test.pdf"
    create_test_pdf(input_pdf, ["F1", "B1"])

    previous = os.umask(umask)
    try:
        _process(input_pdf, temp_dirs)
    finally:
        os.umask(previous)

    output_pdf = temp_dirs["completed"] / "test.duplex.pdf"
    assert stat.S_IMODE(output_pdf.stat().st_mode) == 0o666 & ~umask


def test_process_pdf_file_with_ready_file(temp_dirs):
    """Test cleanup of .ready sidecar file."""
    # Create input PDF and ready file
    input_pdf = temp_dirs["ingest"] / "test.pdf"
    ready_file = temp_dirs["ingest"] / "test.pdf.ready"
    create_test_pdf(input_pdf, ["F1", "B1"])
    ready_file.touch()

    process_pdf_file(
        file_path=input_pdf,
        output_dir=temp_dirs["completed"],
        archive_dir=temp_dirs["archive"],
        failed_dir=temp_dirs["failed"],
        output_suffix=".duplex",
        reverse_backs=True,
        insert_blank_lastback=False,
    )

    # Ready file should be cleaned up
    assert not ready_file.exists()

    # Output should exist
    output_pdf = temp_dirs["completed"] / "test.duplex.pdf"
    assert output_pdf.exists()


def test_process_pdf_file_no_reverse_backs(temp_dirs):
    """Test processing without reversing back pages."""
    # Create input PDF where backs are in forward order
    input_pdf = temp_dirs["ingest"] / "test.pdf"
    create_test_pdf(input_pdf, ["F1", "F2", "B1", "B2"])

    process_pdf_file(
        file_path=input_pdf,
        output_dir=temp_dirs["completed"],
        archive_dir=temp_dirs["archive"],
        failed_dir=temp_dirs["failed"],
        output_suffix=".duplex",
        reverse_backs=False,
        insert_blank_lastback=False,
    )

    # Should succeed
    output_pdf = temp_dirs["completed"] / "test.duplex.pdf"
    assert output_pdf.exists()

    archived = temp_dirs["archive"] / "test.pdf"
    assert archived.exists()


def test_process_pdf_file_failed_name_collision(temp_dirs):
    """Test handling of failed directory name collision."""
    # Create first invalid PDF
    input_pdf1 = temp_dirs["ingest"] / "invalid.pdf"
    input_pdf1.write_text("not a pdf")

    process_pdf_file(
        file_path=input_pdf1,
        output_dir=temp_dirs["completed"],
        archive_dir=temp_dirs["archive"],
        failed_dir=temp_dirs["failed"],
        output_suffix=".duplex",
        reverse_backs=True,
        insert_blank_lastback=False,
    )

    # First invalid file should be in failed
    failed_first = temp_dirs["failed"] / "invalid.pdf"
    assert failed_first.exists()
    assert not input_pdf1.exists()

    # Create second invalid PDF with same name
    input_pdf2 = temp_dirs["ingest"] / "invalid.pdf"
    input_pdf2.write_text("also not a pdf")

    process_pdf_file(
        file_path=input_pdf2,
        output_dir=temp_dirs["completed"],
        archive_dir=temp_dirs["archive"],
        failed_dir=temp_dirs["failed"],
        output_suffix=".duplex",
        reverse_backs=True,
        insert_blank_lastback=False,
    )

    # Second should get incremented name in failed directory
    assert failed_first.exists()
    failed_second = temp_dirs["failed"] / "invalid_1.pdf"
    assert failed_second.exists()
    assert failed_second.read_text() == "also not a pdf"
    assert not input_pdf2.exists()


def test_process_pdf_file_corrupted_pdf(temp_dirs):
    """Test handling of corrupted PDF files."""
    # Create a file that looks like PDF but is corrupted
    input_pdf = temp_dirs["ingest"] / "corrupted.pdf"
    # PDF files start with %PDF- but this has garbage content
    input_pdf.write_bytes(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\ngarbage data not valid pdf")

    process_pdf_file(
        file_path=input_pdf,
        output_dir=temp_dirs["completed"],
        archive_dir=temp_dirs["archive"],
        failed_dir=temp_dirs["failed"],
        output_suffix=".duplex",
        reverse_backs=True,
        insert_blank_lastback=False,
    )

    # Should be moved to failed
    failed_pdf = temp_dirs["failed"] / "corrupted.pdf"
    assert failed_pdf.exists()
    assert not input_pdf.exists()

    # No output created
    output_pdf = temp_dirs["completed"] / "corrupted.duplex.pdf"
    assert not output_pdf.exists()


def test_process_pdf_file_encrypted_pdf(temp_dirs):
    """Test handling of password-protected/encrypted PDFs."""
    from pypdf import PdfWriter

    # Create an encrypted PDF
    input_pdf = temp_dirs["ingest"] / "encrypted.pdf"

    # Create a simple PDF and encrypt it
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)

    # Encrypt with password
    writer.encrypt(user_password="secret", owner_password="owner")

    with open(input_pdf, "wb") as f:
        writer.write(f)

    process_pdf_file(
        file_path=input_pdf,
        output_dir=temp_dirs["completed"],
        archive_dir=temp_dirs["archive"],
        failed_dir=temp_dirs["failed"],
        output_suffix=".duplex",
        reverse_backs=True,
        insert_blank_lastback=False,
    )

    # Should be moved to failed
    failed_pdf = temp_dirs["failed"] / "encrypted.pdf"
    assert failed_pdf.exists()
    assert not input_pdf.exists()

    # No output created
    output_pdf = temp_dirs["completed"] / "encrypted.duplex.pdf"
    assert not output_pdf.exists()


def test_process_pdf_file_empty_pdf(temp_dirs):
    """Test handling of PDF with no pages."""
    from pypdf import PdfWriter

    # Create a PDF with no pages
    input_pdf = temp_dirs["ingest"] / "empty.pdf"

    writer = PdfWriter()
    # Don't add any pages

    with open(input_pdf, "wb") as f:
        writer.write(f)

    process_pdf_file(
        file_path=input_pdf,
        output_dir=temp_dirs["completed"],
        archive_dir=temp_dirs["archive"],
        failed_dir=temp_dirs["failed"],
        output_suffix=".duplex",
        reverse_backs=True,
        insert_blank_lastback=False,
    )

    # Should be moved to failed
    failed_pdf = temp_dirs["failed"] / "empty.pdf"
    assert failed_pdf.exists()
    assert not input_pdf.exists()

    # No output created
    output_pdf = temp_dirs["completed"] / "empty.duplex.pdf"
    assert not output_pdf.exists()


def test_process_pdf_file_quarantines_when_temp_cleanup_fails(temp_dirs, monkeypatch):
    """A temporary output that can't be removed doesn't keep a failed input in ingest."""
    input_pdf = temp_dirs["ingest"] / "empty.pdf"
    ready_file = temp_dirs["ingest"] / "empty.pdf.ready"
    with open(input_pdf, "wb") as f:
        PdfWriter().write(f)
    ready_file.touch()

    real_unlink = Path.unlink

    def failing_unlink(self, missing_ok=False):
        if self.name.endswith(".pdf.part"):
            raise PermissionError("Permission denied")
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", failing_unlink)

    _process(input_pdf, temp_dirs)

    assert _pdfs(temp_dirs["failed"]) == ["empty.pdf"]
    assert not input_pdf.exists()
    assert not ready_file.exists()


def test_process_pdf_file_completely_invalid_file(temp_dirs):
    """Test handling of file that is not a PDF at all."""
    # Create a file with no PDF structure
    input_pdf = temp_dirs["ingest"] / "notpdf.pdf"
    input_pdf.write_text("This is just plain text, not a PDF")

    process_pdf_file(
        file_path=input_pdf,
        output_dir=temp_dirs["completed"],
        archive_dir=temp_dirs["archive"],
        failed_dir=temp_dirs["failed"],
        output_suffix=".duplex",
        reverse_backs=True,
        insert_blank_lastback=False,
    )

    # Should be moved to failed
    failed_pdf = temp_dirs["failed"] / "notpdf.pdf"
    assert failed_pdf.exists()
    assert not input_pdf.exists()

    # No output created
    output_pdf = temp_dirs["completed"] / "notpdf.duplex.pdf"
    assert not output_pdf.exists()


def test_process_pdf_file_output_permission_error(temp_dirs, monkeypatch):
    """Test handling of permission error during atomic rename."""
    # Create valid input PDF
    input_pdf = temp_dirs["ingest"] / "test.pdf"
    create_test_pdf(input_pdf, ["F1", "B1"])

    # Mock Path.replace to raise PermissionError when moving the output into place
    real_replace = Path.replace

    def mock_replace(self, target):
        if Path(target).parent == temp_dirs["completed"]:
            raise PermissionError("Permission denied")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", mock_replace)

    process_pdf_file(
        file_path=input_pdf,
        output_dir=temp_dirs["completed"],
        archive_dir=temp_dirs["archive"],
        failed_dir=temp_dirs["failed"],
        output_suffix=".duplex",
        reverse_backs=True,
        insert_blank_lastback=False,
    )

    # Should be moved to failed due to DuplexError from replace failure
    failed_pdf = temp_dirs["failed"] / "test.pdf"
    assert failed_pdf.exists()
    assert not input_pdf.exists()

    # No output created (temp file should be cleaned up)
    output_pdf = temp_dirs["completed"] / "test.duplex.pdf"
    assert not output_pdf.exists()

    # Nothing was published, so the input isn't recorded as published: moved back from failed, it
    # is processed again.
    monkeypatch.undo()
    failed_pdf.rename(input_pdf)
    _process(input_pdf, temp_dirs)
    assert output_pdf.exists()


def test_process_pdf_file_archive_failure_scenario(temp_dirs, monkeypatch):
    """Test complete failure path: interleave succeeds but archiving fails.

    Scenario: PDF is valid and interleaves successfully, but archiving the
    original fails (e.g., due to filesystem issues or permission loss).
    Expected: Output is created, but input stays in ingest (not moved to
    archive or failed), and warning is logged about archive failure.
    """
    # Create valid input PDF
    input_pdf = temp_dirs["ingest"] / "test.pdf"
    create_test_pdf(input_pdf, ["F1", "B1"])

    # Mock safe_move to fail on archiving attempt
    call_count = [0]

    def mock_safe_move(src, dst):
        call_count[0] += 1
        # First call (success path would be to archive)
        # Return False to simulate archive failure
        return False

    monkeypatch.setattr("duplexer.cli.safe_move", mock_safe_move)

    # Capture logs to verify warning
    with _capture_logs() as logs:
        process_pdf_file(
            file_path=input_pdf,
            output_dir=temp_dirs["completed"],
            archive_dir=temp_dirs["archive"],
            failed_dir=temp_dirs["failed"],
            output_suffix=".duplex",
            reverse_backs=True,
            insert_blank_lastback=False,
        )

    # Output should exist (interleave succeeded)
    output_pdf = temp_dirs["completed"] / "test.duplex.pdf"
    assert output_pdf.exists()

    # Input should still exist in ingest (archive failed, not moved)
    assert input_pdf.exists()

    # Archive should be empty
    assert not list(temp_dirs["archive"].glob("*.pdf"))

    # Failed should be empty (archive failure doesn't move to failed)
    assert not list(temp_dirs["failed"].glob("*.pdf"))

    # Verify warning was logged
    assert any("Failed to archive" in log for log in logs)


def test_process_pdf_file_complete_failure_all_steps(temp_dirs, monkeypatch):
    """Test complete error recovery chain: temp file cleanup on all failures.

    This test verifies that when processing fails at any point, all cleanup
    steps are executed:
    1. Temp file is cleaned up
    2. Original is moved to failed directory
    3. Ready file (if present) is cleaned up
    """
    # Create input PDF with ready file
    input_pdf = temp_dirs["ingest"] / "test.pdf"
    ready_file = temp_dirs["ingest"] / "test.pdf.ready"
    create_test_pdf(input_pdf, ["F1", "B1"])
    ready_file.touch()

    # Mock interleave_duplex to raise DuplexError
    def mock_interleave(*args, **kwargs):
        from duplexer.cli import DuplexError

        raise DuplexError("Simulated interleave failure")

    monkeypatch.setattr("duplexer.cli.interleave_duplex", mock_interleave)

    # Process should handle error gracefully
    process_pdf_file(
        file_path=input_pdf,
        output_dir=temp_dirs["completed"],
        archive_dir=temp_dirs["archive"],
        failed_dir=temp_dirs["failed"],
        output_suffix=".duplex",
        reverse_backs=True,
        insert_blank_lastback=False,
    )

    # Verify error recovery chain
    # 1. Input moved to failed
    failed_pdf = temp_dirs["failed"] / "test.pdf"
    assert failed_pdf.exists()
    assert not input_pdf.exists()

    # 2. Ready file cleaned up
    assert not ready_file.exists()

    # 3. No temp files left behind
    temp_files = list(temp_dirs["completed"].glob("*.pdf*"))
    assert len(temp_files) == 0

    # 4. No partial output created
    output_pdf = temp_dirs["completed"] / "test.duplex.pdf"
    assert not output_pdf.exists()


def test_process_pdf_file_output_dir_missing(temp_dirs):
    """Test handling of missing output directory.

    Scenario: Output directory is deleted after temp file creation but
    before atomic rename. This tests robustness of error handling.
    """
    # Create valid input PDF
    input_pdf = temp_dirs["ingest"] / "test.pdf"
    create_test_pdf(input_pdf, ["F1", "B1"])

    # Create a minimal output dir for temp file creation
    output_dir = temp_dirs["completed"]

    # Mock get_output_path to return a path in a non-existent directory
    def mock_get_output_path(file_path, out_dir, suffix):
        nonexistent_dir = temp_dirs["root"] / "nonexistent"
        return nonexistent_dir / f"{file_path.stem}{suffix}.pdf"

    import duplexer.cli

    original_get_output_path = duplexer.cli.get_output_path
    duplexer.cli.get_output_path = mock_get_output_path

    try:
        process_pdf_file(
            file_path=input_pdf,
            output_dir=output_dir,
            archive_dir=temp_dirs["archive"],
            failed_dir=temp_dirs["failed"],
            output_suffix=".duplex",
            reverse_backs=True,
            insert_blank_lastback=False,
        )

        # Input should be moved to failed on error
        failed_pdf = temp_dirs["failed"] / "test.pdf"
        assert failed_pdf.exists()
        assert not input_pdf.exists()

        # No output created
        assert not list(temp_dirs["root"].glob("**/test.duplex.pdf"))

    finally:
        # Restore original function
        duplexer.cli.get_output_path = original_get_output_path


def _capture_logs():
    """Context manager to capture log messages."""
    import logging
    from contextlib import contextmanager

    @contextmanager
    def capture():
        logs = []
        handler = logging.Handler()
        handler.emit = lambda record: logs.append(record.getMessage())
        logger = logging.getLogger("duplexer.cli")
        logger.addHandler(handler)
        try:
            yield logs
        finally:
            logger.removeHandler(handler)

    return capture()


def test_same_filename_dropped_twice_is_processed_twice(temp_dirs):
    """A scanner that reuses a filename gets every scan published and archived."""
    input_pdf = temp_dirs["ingest"] / "scan.pdf"
    create_test_pdf(input_pdf, ["F1", "B1"])
    _process(input_pdf, temp_dirs)

    create_test_pdf(input_pdf, ["F1", "F2", "B2", "B1"])
    _process(input_pdf, temp_dirs)

    assert not input_pdf.exists()
    assert _pdfs(temp_dirs["completed"]) == ["scan.duplex.pdf", "scan.duplex_1.pdf"]
    assert _page_count(temp_dirs["completed"] / "scan.duplex.pdf") == 2
    assert _page_count(temp_dirs["completed"] / "scan.duplex_1.pdf") == 4
    assert _pdfs(temp_dirs["archive"]) == ["scan.pdf", "scan_1.pdf"]


def _process_with_failing_archive(input_pdf: Path, temp_dirs, monkeypatch) -> None:
    """Process a file while archiving fails, then stop failing as a restart would."""
    real_safe_move = duplexer.cli.safe_move

    def safe_move(source, dest_dir):
        return None if dest_dir == temp_dirs["archive"] else real_safe_move(source, dest_dir)

    with monkeypatch.context() as patch:
        patch.setattr(duplexer.cli, "safe_move", safe_move)
        _process(input_pdf, temp_dirs)

    assert input_pdf.exists()
    assert _pdfs(temp_dirs["completed"]) == ["test.duplex.pdf"]


def test_restart_after_archive_failure_archives_without_new_output(temp_dirs, monkeypatch):
    """The output was published but the original wasn't archived: the restart only archives."""
    input_pdf = temp_dirs["ingest"] / "test.pdf"
    create_test_pdf(input_pdf, ["F1", "B1"])
    _process_with_failing_archive(input_pdf, temp_dirs, monkeypatch)

    _process(input_pdf, temp_dirs)

    assert not input_pdf.exists()
    assert _pdfs(temp_dirs["archive"]) == ["test.pdf"]
    assert _pdfs(temp_dirs["completed"]) == ["test.duplex.pdf"]


def test_restart_after_output_was_consumed_does_not_publish_again(temp_dirs, monkeypatch):
    """The consumer took the output before the restart: the scan must not reach it twice."""
    input_pdf = temp_dirs["ingest"] / "test.pdf"
    create_test_pdf(input_pdf, ["F1", "B1"])
    _process_with_failing_archive(input_pdf, temp_dirs, monkeypatch)
    (temp_dirs["completed"] / "test.duplex.pdf").unlink()  # paperless consumed it

    _process(input_pdf, temp_dirs)

    assert not input_pdf.exists()
    assert _pdfs(temp_dirs["archive"]) == ["test.pdf"]
    assert list(temp_dirs["completed"].iterdir()) == []


def test_restart_before_publish_publishes_the_finished_output(temp_dirs, monkeypatch):
    """Killed between finishing the output and moving it into place: the restart publishes it."""
    input_pdf = temp_dirs["ingest"] / "test.pdf"
    create_test_pdf(input_pdf, ["F1", "F2", "B2", "B1"])

    real_replace = Path.replace

    def killed_before_publishing(self, target):
        if Path(target).parent == temp_dirs["completed"]:
            raise _Killed
        return real_replace(self, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", killed_before_publishing)
        with pytest.raises(_Killed):
            _process(input_pdf, temp_dirs)
    [finished_output] = temp_dirs["completed"].iterdir()
    finished_inode = finished_output.stat().st_ino

    _process(input_pdf, temp_dirs)

    assert not input_pdf.exists()
    assert _pdfs(temp_dirs["archive"]) == ["test.pdf"]
    assert _pdfs(temp_dirs["completed"]) == ["test.duplex.pdf"]
    # The finished output was moved into place, not made again.
    assert (temp_dirs["completed"] / "test.duplex.pdf").stat().st_ino == finished_inode


def test_record_left_by_an_earlier_scan_does_not_skip_a_new_one(temp_dirs, monkeypatch):
    """Killed after archiving but before the record was removed: a rescan is still published."""
    input_pdf = temp_dirs["ingest"] / "scan.pdf"
    create_test_pdf(input_pdf, ["F1", "B1"])

    def killed_after_archiving(file_path):
        raise _Killed

    with monkeypatch.context() as patch:
        patch.setattr(duplexer.cli, "cleanup_ready_file", killed_after_archiving)
        with pytest.raises(_Killed):
            _process(input_pdf, temp_dirs)
    assert _pdfs(temp_dirs["archive"]) == ["scan.pdf"]
    (temp_dirs["completed"] / "scan.duplex.pdf").unlink()  # paperless consumed it

    create_test_pdf(input_pdf, ["F1", "F2", "B2", "B1"])
    _process(input_pdf, temp_dirs)

    assert not input_pdf.exists()
    assert _pdfs(temp_dirs["completed"]) == ["scan.duplex.pdf"]
    assert _page_count(temp_dirs["completed"] / "scan.duplex.pdf") == 4


def _while_interleaving(monkeypatch, action) -> None:
    """Run `action` once, right after the pages of the first scan have been interleaved."""
    real_interleave = duplexer.cli.interleave_duplex
    actions = [action]

    def interleave(*args, **kwargs):
        try:
            real_interleave(*args, **kwargs)
        finally:
            if actions:
                actions.pop()()

    monkeypatch.setattr(duplexer.cli, "interleave_duplex", interleave)


def _replace_scan(input_pdf: Path, pages: list[str]) -> None:
    """Rename a new scan over `input_pdf`, as an upload client does."""
    upload = input_pdf.with_name("upload.part")
    create_test_pdf(upload, pages)
    upload.replace(input_pdf)


def _overwrite_scan(input_pdf: Path, pages: list[str]) -> None:
    """Write a new scan into the same file."""
    source = input_pdf.with_name("upload.part")
    create_test_pdf(source, pages)
    input_pdf.write_bytes(source.read_bytes())
    source.unlink()


@pytest.mark.parametrize("arrive", [_replace_scan, _overwrite_scan])
def test_scan_that_takes_the_name_meanwhile_is_not_archived_unprocessed(
    temp_dirs, monkeypatch, caplog, arrive
):
    """Both scans are published, and only the one still there to archive is archived."""
    input_pdf = temp_dirs["ingest"] / "scan.pdf"
    create_test_pdf(input_pdf, ["F1", "B1"])
    _while_interleaving(monkeypatch, lambda: arrive(input_pdf, ["F1", "F2", "B2", "B1"]))

    _process(input_pdf, temp_dirs)

    assert _page_count(input_pdf) == 4
    assert _pdfs(temp_dirs["archive"]) == []
    assert "scan.pdf was replaced" in caplog.text

    _process(input_pdf, temp_dirs)

    assert not input_pdf.exists()
    assert _page_count(temp_dirs["completed"] / "scan.duplex.pdf") == 2
    assert _page_count(temp_dirs["completed"] / "scan.duplex_1.pdf") == 4
    assert _pdfs(temp_dirs["archive"]) == ["scan.pdf"]


def test_same_scan_sent_again_meanwhile_is_published_once(temp_dirs, monkeypatch):
    """A repeated upload that keeps the modification time brings a new inode, not a new scan."""
    input_pdf = temp_dirs["ingest"] / "scan.pdf"
    create_test_pdf(input_pdf, ["F1", "B1"])

    def send_again():
        upload = input_pdf.with_name("upload.part")
        shutil.copy2(input_pdf, upload)
        upload.replace(input_pdf)

    _while_interleaving(monkeypatch, send_again)

    _process(input_pdf, temp_dirs)

    assert not input_pdf.exists()
    assert _pdfs(temp_dirs["archive"]) == ["scan.pdf"]


@pytest.mark.parametrize("arrive", [_replace_scan, _overwrite_scan])
def test_scan_that_replaces_a_failing_one_is_not_quarantined(temp_dirs, monkeypatch, arrive):
    """The rescan of a scan with a missing page doesn't fail along with it."""
    input_pdf = temp_dirs["ingest"] / "scan.pdf"
    create_test_pdf(input_pdf, ["F1", "F2", "B2"])
    _while_interleaving(monkeypatch, lambda: arrive(input_pdf, ["F1", "F2", "B2", "B1"]))

    _process(input_pdf, temp_dirs)

    assert _page_count(input_pdf) == 4
    assert _pdfs(temp_dirs["failed"]) == []
    assert list(temp_dirs["completed"].iterdir()) == []


def test_scan_that_arrives_before_a_kill_is_processed_after_the_restart(temp_dirs, monkeypatch):
    """The publish record is about the scan that was processed, not the one that took its name."""
    input_pdf = temp_dirs["ingest"] / "scan.pdf"
    create_test_pdf(input_pdf, ["F1", "B1"])
    _while_interleaving(monkeypatch, lambda: _replace_scan(input_pdf, ["F1", "F2", "B2", "B1"]))

    def killed_before_archiving(*args):
        raise _Killed

    with monkeypatch.context() as patch:
        patch.setattr(duplexer.cli, "_archive_original", killed_before_archiving)
        with pytest.raises(_Killed):
            _process(input_pdf, temp_dirs)

    _process(input_pdf, temp_dirs)

    assert _page_count(temp_dirs["completed"] / "scan.duplex_1.pdf") == 4


@pytest.mark.parametrize("signalled", [True, False])
def test_ready_file_is_kept_only_if_it_is_about_the_new_scan(temp_dirs, monkeypatch, signalled):
    """The first scan's ready file would release a new scan that is still being uploaded."""
    input_pdf = temp_dirs["ingest"] / "scan.pdf"
    ready_file = temp_dirs["ingest"] / "scan.pdf.ready"
    create_test_pdf(input_pdf, ["F1", "B1"])
    ready_file.touch()
    os.utime(ready_file, (1, 1))

    def upload():
        _replace_scan(input_pdf, ["F1", "F2", "B2", "B1"])
        if signalled:
            ready_file.touch()

    _while_interleaving(monkeypatch, upload)

    _process(input_pdf, temp_dirs)

    assert input_pdf.exists()
    assert ready_file.exists() == signalled


@pytest.mark.parametrize("pages", [["F1", "B1"], ["F1"]], ids=["published", "failed"])
def test_ready_file_of_a_scan_deleted_meanwhile_does_not_wait_for_the_next(
    temp_dirs, monkeypatch, pages
):
    """It would release the next scan with that name while that one is still being uploaded."""
    input_pdf = temp_dirs["ingest"] / "scan.pdf"
    ready_file = temp_dirs["ingest"] / "scan.pdf.ready"
    create_test_pdf(input_pdf, pages)
    ready_file.touch()
    _while_interleaving(monkeypatch, input_pdf.unlink)

    _process(input_pdf, temp_dirs)

    assert not ready_file.exists()
