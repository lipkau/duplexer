"""I/O utilities for atomic writes and file stability checks."""

import json
import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


def ensure_dir(path: Path) -> None:
    """
    Ensure directory exists, creating it if necessary.

    Args:
        path: Directory path to create
    """
    if not path.exists():
        path.mkdir(parents=True, exist_ok=True)
        logger.debug(f"Created directory: {path}")


@dataclass(frozen=True)
class FileState:
    """A file's inode, size and modification time, and when they were read (`time.monotonic()`)."""

    inode: int
    size: int
    mtime_ns: int
    read_at: float


def read_file_state(file_path: Path) -> FileState | None:
    """Return the current state of `file_path`, or None if it can't be read."""
    try:
        stat = file_path.stat()
    except OSError:
        return None
    return FileState(stat.st_ino, stat.st_size, stat.st_mtime_ns, time.monotonic())


def is_file_stable(file_path: Path, stability_seconds: float, earlier: FileState | None) -> bool:
    """
    Check that the file's size and modification time haven't changed for `stability_seconds`.

    The modification time alone can't tell: a copy may set it to the source's time before it has
    written the content. So `earlier` must have been read at least `stability_seconds` ago; without
    it, the file counts as not stable yet. A different file that took the name meanwhile counts as
    a change, even with the same size and modification time.
    """
    if earlier is None:
        logger.debug(f"{file_path.name} has no earlier state to compare, not stable yet")
        return False

    current = read_file_state(file_path)
    if current is None:
        return False

    waited = current.read_at - earlier.read_at
    if waited < stability_seconds:
        logger.debug(
            f"{file_path.name} is not stable yet (watched {waited:.1f}s < {stability_seconds}s)"
        )
        return False
    if (current.inode, current.size, current.mtime_ns) != (
        earlier.inode,
        earlier.size,
        earlier.mtime_ns,
    ):
        logger.debug(f"{file_path.name} is not stable yet (changed in the last {waited:.1f}s)")
        return False

    logger.debug(f"{file_path.name} is stable (unchanged for {waited:.1f}s)")
    return True


def has_ready_file(file_path: Path) -> bool:
    """
    Check if a .ready sidecar file exists for the given file.

    Args:
        file_path: Path to check for ready file

    Returns:
        True if .ready file exists
    """
    ready_path = Path(str(file_path) + ".ready")
    exists = ready_path.exists()
    if exists:
        logger.debug(f"Found ready file: {ready_path.name}")
    return exists


def is_file_ready(
    file_path: Path,
    require_ready_file: bool,
    stability_seconds: float,
    earlier: FileState | None,
) -> bool:
    """
    Determine if file is ready for processing.

    Args:
        file_path: Path to file to check
        require_ready_file: If True, require .ready sidecar file
        stability_seconds: Seconds file must be stable if not using ready file
        earlier: The file's state read at least `stability_seconds` ago, if not using ready file

    Returns:
        True if file is ready to process
    """
    if require_ready_file:
        return has_ready_file(file_path)
    else:
        return is_file_stable(file_path, stability_seconds, earlier)


def free_path(path: Path) -> Path:
    """Return `path`, or `<stem>_<n><suffix>` beside it if that name is taken."""
    candidate = path
    counter = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.stem}_{counter}{path.suffix}")
        counter += 1
    return candidate


# Scans are processed in parallel, one watcher thread each. Two moves that choose a free name at the
# same time can choose the same one, and the second then replaces the first, so choosing and moving
# happen under one lock. A lock in this process is enough: nothing else writes to these directories.
_move_lock = threading.Lock()


def move_to_free_path(source: Path, dest: Path) -> Path:
    """Move `source` to `free_path(dest)` and return where it landed."""
    with _move_lock:
        destination = free_path(dest)
        source.replace(destination)
    return destination


# A publish record says that an input's output is about to be published, or was. It is written
# before the output is moved into place and removed once the input is archived, so a run cut short
# between those steps is finished on the next attempt instead of skipped or done again: if the
# consumer has already taken the output from /completed, nothing else would show it was published.
PUBLISH_RECORD_DIR = ".publishing"


def _publish_record_path(input_path: Path, archive_dir: Path) -> Path:
    return archive_dir / PUBLISH_RECORD_DIR / f"{input_path.name}.json"


def _fingerprint(input_path: Path) -> dict[str, int]:
    # Size and modification time tell a scan apart from a later one that reuses its name.
    stat = input_path.stat()
    return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def write_publish_record(input_path: Path, archive_dir: Path, tmp_output: Path) -> None:
    """Record that `tmp_output`, the finished output of `input_path`, is being published."""
    record_path = _publish_record_path(input_path, archive_dir)
    ensure_dir(record_path.parent)
    record = {**_fingerprint(input_path), "tmp_output": tmp_output.name}
    partial = record_path.with_name(record_path.name + ".tmp")
    partial.write_text(json.dumps(record))
    partial.replace(record_path)


def read_publish_record(input_path: Path, archive_dir: Path) -> str | None:
    """
    Return the temporary output name recorded for this exact input, or None.

    A record left by an earlier scan with the same name doesn't match and is ignored.
    """
    record_path = _publish_record_path(input_path, archive_dir)
    try:
        record = json.loads(record_path.read_text())
        if {k: record[k] for k in ("size", "mtime_ns")} != _fingerprint(input_path):
            return None
        tmp_name = str(record["tmp_output"])
        # The record sits on a share; never let it point outside the output directory.
        if not tmp_name or Path(tmp_name).name != tmp_name:
            raise ValueError(f"not a file name: {tmp_name!r}")
        return tmp_name
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as e:
        logger.warning(f"Ignoring unreadable publish record {record_path}: {e}")
        return None


def remove_publish_record(input_path: Path, archive_dir: Path) -> None:
    """Remove the publish record of `input_path`, if any."""
    record_path = _publish_record_path(input_path, archive_dir)
    try:
        record_path.unlink(missing_ok=True)
    except OSError as e:
        logger.warning(f"Failed to remove publish record {record_path}: {e}")


def safe_move(source: Path, dest_dir: Path) -> Path | None:
    """
    Safely move a file to destination directory, handling name conflicts.

    Args:
        source: Source file path
        dest_dir: Destination directory

    Returns:
        Final destination path, or None if move failed
    """
    ensure_dir(dest_dir)
    try:
        dest = move_to_free_path(source, dest_dir / source.name)
        logger.info(f"Moved {source.name} -> {dest}")
        return dest
    except Exception as e:
        logger.error(f"Failed to move {source} to {dest_dir}: {e}")
        return None


def get_output_path(input_path: Path, output_dir: Path, output_suffix: str) -> Path:
    """
    Construct output path for a given input file.

    Args:
        input_path: Input file path
        output_dir: Output directory
        output_suffix: Suffix to add before extension

    Returns:
        Output file path

    Example:
        >>> get_output_path(Path("scan.pdf"), Path("/out"), ".duplex")
        PosixPath('/out/scan.duplex.pdf')
    """
    stem = input_path.stem
    ext = input_path.suffix
    output_name = f"{stem}{output_suffix}{ext}"
    return output_dir / output_name


def cleanup_ready_file(file_path: Path) -> None:
    """
    Remove .ready sidecar file if it exists.

    Args:
        file_path: Original file path
    """
    ready_path = Path(str(file_path) + ".ready")
    if ready_path.exists():
        try:
            ready_path.unlink()
            logger.debug(f"Removed ready file: {ready_path.name}")
        except Exception as e:
            logger.warning(f"Failed to remove ready file {ready_path}: {e}")
