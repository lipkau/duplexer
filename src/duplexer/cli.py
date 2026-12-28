"""Command-line interface for duplexer."""

from __future__ import annotations

import logging
import math
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePath

import click

from duplexer.healthcheck import HEARTBEAT_FILE
from duplexer.interleave import DuplexError, InvalidPageCountError, interleave_duplex
from duplexer.io_utils import (
    FileState,
    cleanup_ready_file,
    create_temp_file,
    ensure_dir,
    get_output_path,
    is_same_scan,
    move_to_free_path,
    read_file_state,
    read_publish_record,
    ready_path,
    remove_publish_record,
    safe_move,
    write_publish_record,
)
from duplexer.watcher import FileWatcher

logger = logging.getLogger(__name__)


def read_setting[T](name: str, default: T, param_type: click.ParamType[T]) -> T:
    """
    Return the environment variable `name`, or `default` if it is unset or empty.

    Raises:
        click.BadParameter: If the value isn't valid. Guessing what it means could put the pages
            of every scan in the wrong order.
    """
    value = os.getenv(name, "").strip()
    if not value:
        return default
    try:
        return param_type.convert(value, None, None)
    except click.BadParameter as e:
        e.param_hint = name
        raise


def setup_logging(verbose: bool = False) -> None:
    """Configure logging at the `LOG_LEVEL` level, or at DEBUG if `verbose`."""
    if verbose:
        log_level = "DEBUG"
    else:
        levels = click.Choice(list(logging.getLevelNamesMapping()), case_sensitive=False)
        log_level = read_setting("LOG_LEVEL", "INFO", levels)

    logging.basicConfig(
        level=getattr(logging, log_level),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


@dataclass(frozen=True)
class _Scan:
    """An input, with its state and that of its ready file from before it was read.

    Another scan can take the name while this one is processed. It needs a run of its own, so it
    must not be moved away in place of this one.
    """

    path: Path
    state: FileState
    ready_state: FileState | None


def _publish(tmp_path: Path, output_path: Path) -> Path:
    """Move a finished output into place and return where it landed."""
    # A rescan that reuses a filename must not replace an earlier output the consumer hasn't
    # taken yet.
    return move_to_free_path(tmp_path, output_path)


def _has_left(scan: _Scan) -> bool:
    """
    Return True if the file of `scan` was deleted, replaced or changed while it was processed.

    What has the name now, if anything, is left in place for the watcher to process.
    """
    current = read_file_state(scan.path)
    if current is None:
        logger.warning(f"{scan.path.name} was removed while it was being processed")
    elif is_same_scan(current, scan.state):
        return False
    else:
        logger.warning(
            f"{scan.path.name} was replaced or changed while it was being processed; "
            "the new file stays in place and is processed on its own"
        )
    # A ready file from before says nothing about a new scan, which may still be incomplete. That
    # scan can also arrive later, so the ready file goes even if nothing has the name yet.
    if read_file_state(ready_path(scan.path)) == scan.ready_state:
        cleanup_ready_file(scan.path)
    return True


def _archive_original(scan: _Scan, archive_dir: Path) -> None:
    file_path = scan.path
    if _has_left(scan):
        remove_publish_record(file_path, archive_dir)
    elif safe_move(file_path, archive_dir):
        cleanup_ready_file(file_path)
        remove_publish_record(file_path, archive_dir)
    else:
        logger.warning(
            f"Failed to archive {file_path.name}; the next attempt archives it "
            "without publishing it again"
        )


def _finish_interrupted_run(
    scan: _Scan, tmp_output: Path, output_path: Path, archive_dir: Path
) -> None:
    """Complete a run that stopped after its publish record was written."""
    file_path = scan.path
    if tmp_output.exists():
        try:
            published = _publish(tmp_output, output_path)
        except Exception as e:
            logger.error(f"Failed to publish {tmp_output.name} for {file_path.name}: {e}")
            return
        logger.info(f"Finished interrupted run of {file_path.name}: created {published.name}")
    else:
        # Treated as published rather than made again: either it is in /completed or the consumer
        # took it, and the temporary output is gone either way. Logged loudly in case it wasn't.
        logger.warning(
            f"{file_path.name} was published before an interruption; archiving it without a "
            f"new output (its temporary output {tmp_output.name} is gone)"
        )
    _archive_original(scan, archive_dir)


def _explain_failure(failed_path: Path, reason: str) -> None:
    """Write `reason` to a text file next to a failed input, for people who don't read the log."""
    note = failed_path.with_name(f"{failed_path.name}.txt")
    try:
        # An older note with this name is about a PDF that has since been taken away.
        note.write_text(
            "Duplexer could not process this PDF.\n"
            f"Reason: {reason}\n"
            "\n"
            "The PDF is unchanged. To try again, move it back to the ingest folder.\n",
            encoding="utf-8",
        )
    except (OSError, UnicodeError) as e:
        logger.warning(f"Failed to write {note.name}: {e}")


def _quarantine(scan: _Scan, failed_dir: Path, tmp_path: Path | None, reason: str) -> None:
    """Move a failed input to `failed_dir` with a note that gives the reason.

    No temporary output or ready file is left behind.
    """
    if tmp_path is not None:
        # Best effort: an input left in /ingest would be retried, and fail, on every scan.
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError as e:
            logger.warning(f"Failed to remove temporary output {tmp_path.name}: {e}")
    if _has_left(scan):
        return
    failed_path = safe_move(scan.path, failed_dir)
    if failed_path is not None:
        _explain_failure(failed_path, reason)
    cleanup_ready_file(scan.path)


def process_pdf_file(
    file_path: Path,
    output_dir: Path,
    archive_dir: Path,
    failed_dir: Path,
    output_suffix: str,
    reverse_backs: bool,
    insert_blank_lastback: bool,
) -> None:
    """
    Errors are logged. A new run that fails moves the input to `failed_dir`. A run whose output was
    already recorded stays in place if it can't be finished, and is retried without being
    published twice. A scan that takes the input's name meanwhile is left in place.
    """
    logger.info(f"Processing: {file_path.name}")

    state = read_file_state(file_path)
    if state is None:
        logger.error(f"Failed to process {file_path.name}: it is gone or can't be read")
        return
    scan = _Scan(file_path, state, read_file_state(ready_path(file_path)))

    recorded_tmp = read_publish_record(file_path, state, archive_dir)
    if recorded_tmp is not None:
        _finish_interrupted_run(
            scan,
            output_dir / recorded_tmp,
            get_output_path(file_path, output_dir, output_suffix),
            archive_dir,
        )
        return

    output_path = get_output_path(file_path, output_dir, output_suffix)

    # Process in temp file then move atomically. The temp file sits in output_dir so the
    # rename stays on one filesystem, and ends in ".part" because paperless-ngx consumes
    # output_dir and would pick up an empty or half-written ".pdf".
    tmp_path = None
    try:
        tmp_path = create_temp_file(output_dir, ".pdf.part")

        interleave_duplex(
            file_path,
            tmp_path,
            reverse_backs=reverse_backs,
            insert_blank_lastback=insert_blank_lastback,
        )

        write_publish_record(file_path, state, archive_dir, tmp_path)
        try:
            published = _publish(tmp_path, output_path)
            logger.info(f"Successfully created: {published.name}")
        except Exception as e:
            # Nothing was published, so the record must not mark the input as done.
            remove_publish_record(file_path, archive_dir)
            raise DuplexError(f"Failed to write output file: {e}") from e

        _archive_original(scan, archive_dir)

    except DuplexError as e:
        logger.error(f"Failed to process {file_path.name}: {e}")
        _quarantine(scan, failed_dir, tmp_path, str(e))
    except Exception as e:
        logger.exception(f"Unexpected error processing {file_path.name}: {e}")
        _quarantine(scan, failed_dir, tmp_path, f"Unexpected error: {e}")


@click.group()
@click.version_option(package_name="duplexer")
def cli():
    """Duplexer - Interleave manually duplex-scanned PDFs."""
    pass


@cli.command()
@click.argument("input_pdf", type=click.Path(exists=True, path_type=Path))
@click.argument("output_pdf", type=click.Path(path_type=Path))
@click.option(
    "--reverse-backs/--no-reverse-backs",
    default=True,
    help="Reverse back pages (default: True)",
)
@click.option(
    "--insert-blank-lastback/--no-insert-blank-lastback",
    default=False,
    help="Insert blank last back page if odd count (default: False)",
)
@click.option("--verbose", "-v", is_flag=True, help="Enable verbose logging")
def interleave(
    input_pdf: Path,
    output_pdf: Path,
    reverse_backs: bool,
    insert_blank_lastback: bool,
    verbose: bool,
):
    """
    Interleave a single PDF file.

    INPUT_PDF: Source PDF with fronts then backs
    OUTPUT_PDF: Destination for interleaved PDF
    """
    setup_logging(verbose)

    try:
        interleave_duplex(
            input_pdf,
            output_pdf,
            reverse_backs=reverse_backs,
            insert_blank_lastback=insert_blank_lastback,
        )
        click.echo(f"Successfully wrote {output_pdf}")
        sys.exit(0)
    except InvalidPageCountError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(2)
    except DuplexError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    except Exception as e:
        click.echo(f"Unexpected error: {e}", err=True)
        logger.exception("Unexpected error during interleave")
        sys.exit(1)


@dataclass(frozen=True)
class WatchConfig:
    """Settings of the `watch` command, from the environment and CLI overrides."""

    scan_pattern: str
    stability_seconds: float
    require_ready_file: bool
    reverse_backs: bool
    insert_blank_lastback: bool
    output_suffix: str


def load_watch_config(
    pattern: str | None,
    stability_seconds: float | None,
    require_ready_file: bool | None,
) -> WatchConfig:
    """Load the watch configuration from the environment; a CLI value that isn't None wins."""
    if pattern is None:
        pattern = read_setting("SCAN_GLOB", "*.pdf", click.STRING)
    # Only /ingest itself is watched, and a pattern that reaches its subfolders would process the
    # archived scans again on every start. A quoted pattern matches nothing.
    parts = PurePath(pattern).parts
    if len(parts) != 1 or parts[0] == "**" or pattern.strip("'\"") != pattern:
        raise click.BadParameter(
            f"must match file names, without a folder or quotes around it, not {pattern!r}",
            param_hint="SCAN_GLOB or --pattern",
        )
    if stability_seconds is None:
        stability_seconds = read_setting("FILE_STABILITY_SECONDS", 5.0, click.FLOAT)
    if not math.isfinite(stability_seconds):
        # The watcher waits this long and compares against it: NaN would skip the wait and
        # infinity would never end it.
        raise click.BadParameter(
            f"must be a finite number of seconds, not {stability_seconds}",
            param_hint="FILE_STABILITY_SECONDS or --stability-seconds",
        )
    if require_ready_file is None:
        require_ready_file = read_setting("REQUIRE_READY_FILE", False, click.BOOL)

    return WatchConfig(
        scan_pattern=pattern,
        stability_seconds=stability_seconds,
        require_ready_file=require_ready_file,
        reverse_backs=read_setting("REVERSE_BACKS", True, click.BOOL),
        insert_blank_lastback=read_setting("INSERT_BLANK_LASTBACK", False, click.BOOL),
        output_suffix=os.getenv("OUTPUT_SUFFIX", ".duplex"),
    )


def log_watch_config(
    input_dir: Path,
    output_dir: Path,
    archive_dir: Path,
    failed_dir: Path,
    config: WatchConfig,
) -> None:
    logger.info("=== Duplexer Configuration ===")
    logger.info(f"Input directory: {input_dir}")
    logger.info(f"Output directory: {output_dir}")
    logger.info(f"Archive directory: {archive_dir}")
    logger.info(f"Failed directory: {failed_dir}")
    logger.info(f"Scan pattern: {config.scan_pattern}")
    logger.info(f"Stability seconds: {config.stability_seconds}s")
    logger.info(f"Require ready file: {config.require_ready_file}")
    logger.info(f"Reverse backs: {config.reverse_backs}")
    logger.info(f"Insert blank last back: {config.insert_blank_lastback}")
    logger.info(f"Output suffix: {config.output_suffix}")
    logger.info("=" * 30)


def setup_watch_directories(
    input_dir: Path,
    output_dir: Path,
    archive_dir: Path,
    failed_dir: Path,
) -> None:
    """Create the output, archive and failed directories. Exit if `input_dir` doesn't exist."""
    if not input_dir.exists():
        logger.error(f"Input directory does not exist: {input_dir}")
        sys.exit(1)

    ensure_dir(output_dir)
    ensure_dir(archive_dir)
    ensure_dir(failed_dir)


def create_process_callback(
    output_dir: Path,
    archive_dir: Path,
    failed_dir: Path,
    output_suffix: str,
    reverse_backs: bool,
    insert_blank_lastback: bool,
) -> Callable[[Path], None]:
    """Return a callback that runs `process_pdf_file` on a path with this configuration."""

    def process_file(file_path: Path) -> None:
        process_pdf_file(
            file_path=file_path,
            output_dir=output_dir,
            archive_dir=archive_dir,
            failed_dir=failed_dir,
            output_suffix=output_suffix,
            reverse_backs=reverse_backs,
            insert_blank_lastback=insert_blank_lastback,
        )

    return process_file


@cli.command()
@click.option(
    "--once",
    is_flag=True,
    help=(
        "Process the files that are ready and exit; files not ready yet wait for the next run. "
        "Unless ready files are required, new files are first watched for the stability interval"
    ),
)
@click.option("--stability-seconds", type=float, help="File stability wait time")
@click.option("--pattern", type=str, help="File pattern to watch (e.g., '*.pdf')")
@click.option("--require-ready-file", type=bool, help="Require .ready sidecar file")
@click.option("--verbose", "-v", is_flag=True, help="Enable verbose logging")
def watch(
    once: bool,
    stability_seconds: float | None,
    pattern: str | None,
    require_ready_file: bool | None,
    verbose: bool,
):
    """
    Watch directory for new PDFs and process them.

    Configuration is read from environment variables with CLI overrides.
    """
    setup_logging(verbose)

    # Hardcoded paths
    input_dir = Path("/ingest")
    output_dir = Path("/completed")
    archive_dir = Path("/ingest/archive")
    failed_dir = Path("/ingest/failed")

    # Load configuration
    config = load_watch_config(pattern, stability_seconds, require_ready_file)

    # Log configuration
    log_watch_config(input_dir, output_dir, archive_dir, failed_dir, config)

    # Setup directories
    setup_watch_directories(input_dir, output_dir, archive_dir, failed_dir)

    # Create process callback
    process_file = create_process_callback(
        output_dir=output_dir,
        archive_dir=archive_dir,
        failed_dir=failed_dir,
        output_suffix=config.output_suffix,
        reverse_backs=config.reverse_backs,
        insert_blank_lastback=config.insert_blank_lastback,
    )

    # Create watcher
    watcher = FileWatcher(
        input_dir=input_dir,
        process_callback=process_file,
        pattern=config.scan_pattern,
        stability_seconds=config.stability_seconds,
        require_ready_file=config.require_ready_file,
        heartbeat_file=HEARTBEAT_FILE,
    )

    if once:
        count = watcher.scan_once()
        logger.info(f"Processed {count} file(s)")
        sys.exit(0)
    else:
        logger.info("Starting continuous watch mode (Ctrl+C to stop)")
        watcher.watch()


if __name__ == "__main__":
    cli()
