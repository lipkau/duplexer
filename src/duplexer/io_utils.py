"""I/O utilities for atomic writes and file stability checks."""

import json
import logging
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)


def ensure_dir(path: Path) -> None:
    """Create the directory and its parents if they don't exist."""
    if not path.exists():
        path.mkdir(parents=True, exist_ok=True)
        logger.debug(f"Created directory: {path}")


@dataclass(frozen=True)
class FileState:
    """
    A file's inode, size and modification time, and when they were read (`time.monotonic()`).

    Two states are equal if they show the same unchanged file, whenever they were read.
    """

    inode: int
    size: int
    mtime_ns: int
    read_at: float = field(compare=False)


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
    if current != earlier:
        logger.debug(f"{file_path.name} is not stable yet (changed in the last {waited:.1f}s)")
        return False

    logger.debug(f"{file_path.name} is stable (unchanged for {waited:.1f}s)")
    return True


def ready_path(file_path: Path) -> Path:
    """Return the path of the sidecar `<file_path>.ready`."""
    return Path(str(file_path) + ".ready")


def has_ready_file(file_path: Path) -> bool:
    """Return True if the sidecar `<file_path>.ready` exists."""
    ready_file = ready_path(file_path)
    exists = ready_file.exists()
    if exists:
        logger.debug(f"Found ready file: {ready_file.name}")
    return exists


def is_file_ready(
    file_path: Path,
    require_ready_file: bool,
    stability_seconds: float,
    earlier: FileState | None,
) -> bool:
    """
    Return True if the file can be processed.

    With `require_ready_file`, that is when its `.ready` file exists; otherwise, when it is stable
    (see `is_file_stable`).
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


def create_temp_file(directory: Path, suffix: str) -> Path:
    """Create an empty file with a unique name in `directory` and return its path.

    The file gets the mode any new file gets, 0666 minus the umask. The `tempfile` module always
    uses 0600, and the rename keeps that mode, so consumers running as another user couldn't read
    the output.
    """
    while True:
        path = directory / f"tmp{secrets.token_hex(8)}{suffix}"
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        except FileExistsError:
            continue
        try:
            os.close(fd)
        except OSError:
            # The caller never learns the path, so it couldn't remove the file.
            path.unlink(missing_ok=True)
            raise
        return path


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


def _fingerprint(state: FileState) -> dict[str, int]:
    # Size and modification time tell a scan apart from a later one that reuses its name. The inode
    # doesn't: a new file can get the inode of a deleted one, sending the same scan again changes
    # it, and some network filesystems change it on their own.
    return {"size": state.size, "mtime_ns": state.mtime_ns}


def is_same_scan(state: FileState, earlier: FileState) -> bool:
    """Return True if both states show the same scan, even if it was sent again meanwhile."""
    return _fingerprint(state) == _fingerprint(earlier)


def write_publish_record(
    input_path: Path, state: FileState, archive_dir: Path, tmp_output: Path
) -> None:
    """
    Record that `tmp_output`, the finished output of `input_path`, is being published.

    `state` is the input's from before it was read, since another scan may have its name by now.
    """
    record_path = _publish_record_path(input_path, archive_dir)
    ensure_dir(record_path.parent)
    record = {**_fingerprint(state), "tmp_output": tmp_output.name}
    partial = record_path.with_name(record_path.name + ".tmp")
    partial.write_text(json.dumps(record))
    partial.replace(record_path)


def read_publish_record(input_path: Path, state: FileState, archive_dir: Path) -> str | None:
    """
    Return the temporary output name recorded for `input_path` in this `state`, or None.

    A record left by an earlier scan with the same name doesn't match and is ignored.
    """
    record_path = _publish_record_path(input_path, archive_dir)
    try:
        record = json.loads(record_path.read_text())
        if {k: record[k] for k in ("size", "mtime_ns")} != _fingerprint(state):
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
    Move `source` into `dest_dir`, numbering the name if it is taken.

    Return where it landed, or None, with the error logged, if the move fails.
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
    Return the output path for `input_path`, with `output_suffix` before the extension.

    Example:
        >>> get_output_path(Path("scan.pdf"), Path("/out"), ".duplex")
        PosixPath('/out/scan.duplex.pdf')
    """
    stem = input_path.stem
    ext = input_path.suffix
    output_name = f"{stem}{output_suffix}{ext}"
    return output_dir / output_name


def cleanup_ready_file(file_path: Path) -> None:
    """Remove the `.ready` sidecar of `file_path`, if any. A failure to remove it is logged."""
    ready_file = ready_path(file_path)
    if ready_file.exists():
        try:
            ready_file.unlink()
            logger.debug(f"Removed ready file: {ready_file.name}")
        except Exception as e:
            logger.warning(f"Failed to remove ready file {ready_file}: {e}")
