"""PDF interleaving logic for duplex scanning."""

import logging
import os
from pathlib import Path
from typing import BinaryIO

from pypdf import PdfReader, PdfWriter

logger = logging.getLogger(__name__)


class DuplexError(Exception):
    """Base exception for duplex interleaving errors."""

    pass


class InvalidPageCountError(DuplexError):
    """Raised when page count cannot be evenly split."""

    pass


def copy_metadata(reader: PdfReader, writer: PdfWriter) -> None:
    """Copy the title, author, subject and creator from reader to writer."""
    if reader.metadata:
        metadata = {}
        if "/Title" in reader.metadata:
            metadata["/Title"] = reader.metadata["/Title"]
        if "/Author" in reader.metadata:
            metadata["/Author"] = reader.metadata["/Author"]
        if "/Subject" in reader.metadata:
            metadata["/Subject"] = reader.metadata["/Subject"]
        if "/Creator" in reader.metadata:
            metadata["/Creator"] = reader.metadata["/Creator"]

        if metadata:
            writer.add_metadata(metadata)
            logger.debug(f"Copied metadata: {metadata}")


def interleave_duplex(
    input_path: Path,
    output_path: Path,
    reverse_backs: bool = True,
    insert_blank_lastback: bool = False,
) -> None:
    """
    Interleave a manually duplex-scanned PDF.

    Input PDF pages are ordered: F1, F2, ..., Fn, Bn, B(n-1), ..., B1
    Output PDF pages are ordered: F1, B1, F2, B2, ..., Fn, Bn

    Without `reverse_backs`, the input's backs are taken as B1, ..., Bn instead. With an odd page
    count, `insert_blank_lastback` adds a blank last back page the size of the last front.

    Raises:
        DuplexError: If the PDF is unreadable, encrypted or has no pages, or the output can't be
            written
        InvalidPageCountError: If page count is odd and blank insertion is disabled
    """
    logger.info(f"Interleaving {input_path.name} -> {output_path.name}")
    logger.debug(
        f"Options: reverse_backs={reverse_backs}, insert_blank_lastback={insert_blank_lastback}"
    )

    # Given a path, pypdf would read the whole file into memory and then keep the page contents
    # there a second time.
    try:
        source = open(input_path, "rb")  # noqa: SIM115
    except OSError as e:
        raise DuplexError(f"Failed to read PDF: {e}") from e
    with source:
        _interleave(source, output_path, reverse_backs, insert_blank_lastback)


def _interleave(
    source: BinaryIO, output_path: Path, reverse_backs: bool, insert_blank_lastback: bool
) -> None:
    """Do the work of `interleave_duplex` on the opened input, which must stay open meanwhile."""
    before = os.fstat(source.fileno())
    try:
        reader = PdfReader(source)
    except Exception as e:
        raise DuplexError(f"Failed to read PDF: {e}") from e

    if reader.is_encrypted:
        raise DuplexError("PDF is password-protected")

    # pypdf reads the page tree lazily, so a damaged one only fails here.
    try:
        total_pages = len(reader.pages)
    except Exception as e:
        raise DuplexError(f"Failed to read PDF: {e}") from e
    if total_pages == 0:
        raise DuplexError("PDF has no pages")
    logger.debug(f"Total pages: {total_pages}")

    # Handle odd page count
    pages_to_process = total_pages
    appended_blank = False

    if total_pages % 2 != 0:
        if insert_blank_lastback:
            logger.info(f"Odd page count ({total_pages}), will insert blank last back page")
            pages_to_process = total_pages + 1
            appended_blank = True
        else:
            raise InvalidPageCountError(
                f"Page count {total_pages} is odd and INSERT_BLANK_LASTBACK is disabled"
            )

    # Split into fronts and backs
    n = pages_to_process // 2
    front_pages = list(range(n))
    back_pages = list(range(n, total_pages))

    # Reverse backs if needed
    if reverse_backs:
        back_pages.reverse()

    logger.debug(f"Front pages indices: {front_pages[:5]}{'...' if len(front_pages) > 5 else ''}")
    logger.debug(f"Back pages indices: {back_pages[:5]}{'...' if len(back_pages) > 5 else ''}")

    # Create output
    writer = PdfWriter()

    # Interleave pages
    for i in range(n):
        # Add front page
        front_page = reader.pages[front_pages[i]]
        writer.add_page(front_page)

        # Add back page (or blank if we need to append one)
        if appended_blank and i == n - 1:
            # Get dimensions from last front page
            mediabox = front_page.mediabox
            width = float(mediabox.width)
            height = float(mediabox.height)
            logger.debug(f"Adding blank back page: {width}x{height}")
            writer.add_blank_page(width=width, height=height)
        else:
            back_page = reader.pages[back_pages[i]]
            writer.add_page(back_page)

    # Copy metadata
    copy_metadata(reader, writer)

    # pypdf read the pages from the file one by one, so they may stem from two different scans.
    after = os.fstat(source.fileno())
    if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
        raise DuplexError("PDF changed while it was being processed")

    # Write output
    try:
        with open(output_path, "wb") as f:
            writer.write(f)
        logger.info(f"Successfully wrote {len(writer.pages)} pages to {output_path.name}")
    except Exception as e:
        raise DuplexError(f"Failed to write output PDF: {e}") from e
