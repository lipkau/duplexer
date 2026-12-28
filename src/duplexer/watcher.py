"""Directory watcher for continuous PDF processing."""

from __future__ import annotations

import logging
import signal
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from duplexer.io_utils import FileState, read_file_state

if TYPE_CHECKING:
    from watchdog.observers.api import BaseObserver

logger = logging.getLogger(__name__)


def _file_identity(file_path: Path) -> tuple[int, int, int] | None:
    """Return what tells this file apart from a later one with the same name, or None if gone."""
    try:
        stat = file_path.stat()
    except OSError:
        return None
    return (stat.st_ino, stat.st_size, stat.st_mtime_ns)


def _forget_if_left(
    file_path: Path, identity_before: tuple[int, int, int] | None, processed_files: set[Path]
) -> bool:
    """
    Drop a processed path from `processed_files` once its file has left the input directory.

    The path stays only while the same file is still in place, which happens when it could be
    neither archived nor moved to failed. Otherwise the name is free for a later scan.

    Returns:
        True if a different file now has this name, so it needs a check of its own.
    """
    identity_after = _file_identity(file_path)
    if identity_after is not None and identity_after == identity_before:
        return False
    processed_files.discard(file_path)
    return identity_after is not None


def _is_watching(observer: BaseObserver) -> bool:
    """Return True while the observer still delivers events.

    Its emitter threads read the filesystem and its own thread dispatches what they read; an
    emitter ends on its own, for example when the watched directory is removed.
    """
    # One copy, taken in a single C call: the observer's stop() clears the live set, and another
    # thread can call it between two steps of a Python loop over it.
    emitters = tuple(observer.emitters)
    return observer.is_alive() and bool(emitters) and all(e.is_alive() for e in emitters)


class ProcessingHandler(FileSystemEventHandler):
    """Watchdog event handler for processing files."""

    def __init__(
        self,
        pattern: str,
        process_callback: Callable[[Path], None],
        require_ready_file: bool,
        stability_seconds: float,
    ):
        super().__init__()
        self.pattern = pattern
        self.process_callback = process_callback
        self.require_ready_file = require_ready_file
        self.stability_seconds = stability_seconds
        self.processed_files: set[Path] = set()

        # Pending files: {path: timer}
        self.pending_files: dict[Path, threading.Timer] = {}
        self.pending_lock = threading.Lock()
        # The files being processed, so shutdown can wait for them. Guarded by pending_lock.
        self._processing: set[Path] = set()
        self._idle = threading.Condition(self.pending_lock)
        self._stopping = False

    def on_created(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            return

        file_path = Path(str(event.src_path))  # Ensure string conversion from bytes
        logger.debug(f"File created event: {file_path}")
        self._mark_pending(file_path)

    def on_modified(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            return

        file_path = Path(str(event.src_path))  # Ensure string conversion from bytes
        logger.debug(f"File modified event: {file_path}")
        self._mark_pending(file_path)

    def on_attrib(self, event: FileSystemEvent) -> None:
        """Handle metadata changes, such as a new modification time.

        watchdog 7 reports these separately from content changes; watchdog 6 reported them as
        modifications.
        """
        if event.is_directory:
            return

        file_path = Path(str(event.src_path))  # Ensure string conversion from bytes
        logger.debug(f"File attribute event: {file_path}")
        self._mark_pending(file_path)

    def on_moved(self, event: FileSystemEvent) -> None:
        """Handle a rename inside the watched folder, such as `scan.pdf.part` to `scan.pdf`.

        A file moved in from outside the folder arrives as a creation on Linux, so only renames
        within the folder are queued here. The source name is free again, as after a deletion.
        """
        if event.is_directory:
            return

        source = Path(str(event.src_path))  # Ensure string conversion from bytes
        file_path = Path(str(event.dest_path))
        logger.debug(f"File moved event: {source} -> {file_path}")
        self._forget(source)
        if file_path.parent != source.parent:
            # macOS FSEvents also reports a move into a subfolder, such as the archive of a
            # processed scan. Queuing it would process the scan a second time.
            return
        self._mark_pending(file_path)

    def on_deleted(self, event: FileSystemEvent) -> None:
        """Forget a deleted file, so a later file with its name is processed.

        A file stays marked as processed while it can be neither archived nor moved to failed.
        """
        if event.is_directory:
            return

        file_path = Path(str(event.src_path))  # Ensure string conversion from bytes
        logger.debug(f"File deleted event: {file_path}")
        self._forget(file_path)

    def _forget(self, file_path: Path) -> None:
        """Free the name of a file that has left, unless it is still being processed.

        A new scan with that name would then be processed alongside the earlier one, and again once
        that one is done. The end of the run frees the name and checks for a new scan instead.
        """
        with self.pending_lock:
            if file_path not in self._processing:
                self.processed_files.discard(file_path)

    def _mark_pending(self, file_path: Path) -> None:
        """Schedule a readiness check of the file, replacing one already scheduled.

        An event for `<name>.ready` counts as one for `<name>`.
        """
        if file_path.name.endswith(".ready"):
            # A sidecar file signals that its PDF is complete: check the PDF.
            file_path = file_path.with_name(file_path.name.removesuffix(".ready"))
        if not file_path.match(self.pattern, case_sensitive=False):
            return

        with self.pending_lock:
            if self._stopping:
                return
            # Under the lock, so that a file arriving while a run ends is seen here or by that run.
            if file_path in self.processed_files:
                return
            if file_path in self.pending_files:
                # File already pending, cancel old timer and reschedule
                old_timer = self.pending_files[file_path]
                old_timer.cancel()

            # Schedule stability check, against the file as it is now
            timer = threading.Timer(
                self.stability_seconds,
                self._check_file_ready,
                args=(file_path, read_file_state(file_path)),
            )
            timer.daemon = True
            self.pending_files[file_path] = timer
            timer.start()
            logger.debug(
                f"Marked {file_path.name} as pending, will check in {self.stability_seconds}s"
            )

    def _check_file_ready(self, file_path: Path, earlier: FileState | None = None) -> None:
        """Check if a file is ready and process it.

        `earlier` is the file's state read at least one stability interval ago. Without it, a file
        that needs to be stable is checked again after another interval; in ready-file mode only
        the `.ready` file counts.
        """
        from duplexer.io_utils import is_file_ready

        with self.pending_lock:
            # Remove from pending. A timer still waiting means this check was called directly, so
            # the timer's check would only repeat it.
            timer = self.pending_files.pop(file_path, None)
            if timer is not None:
                timer.cancel()

            # Skip if already processed
            if file_path in self.processed_files:
                return

            # The path was a regular file when it was queued, but may have been replaced since.
            if not file_path.is_file():
                logger.debug(f"{file_path.name} is gone or not a regular file, skipping")
                return

            ready = is_file_ready(
                file_path, self.require_ready_file, self.stability_seconds, earlier
            )
            # Checked last: the stop signal can arrive during the checks above, in the startup check
            # on the main thread, or after this timer fired.
            if self._stopping:
                return
            if ready:
                self.processed_files.add(file_path)
                self._processing.add(file_path)

        if not ready:
            # In ready-file mode, the .ready file's own event triggers the next check. Otherwise
            # the file changed, or there was no earlier state to compare: check again after
            # another interval.
            if not self.require_ready_file and file_path.exists():
                logger.debug(f"{file_path.name} not stable yet, checking again later")
                self._mark_pending(file_path)
            else:
                logger.debug(f"{file_path.name} not ready yet, skipping")
            return

        # Process outside the lock
        identity_before = _file_identity(file_path)
        try:
            self.process_callback(file_path)
        except Exception as e:
            logger.error(f"Failed to process {file_path.name}: {e}")
        finally:
            with self.pending_lock:
                replaced = _forget_if_left(file_path, identity_before, self.processed_files)
                self._processing.remove(file_path)
                self._idle.notify_all()
        if replaced:
            # Events for this path were ignored during processing, so check the new file now.
            self._mark_pending(file_path)

    def is_responsive(self) -> bool:
        """Return True unless event handling has held the lock for a second or longer.

        Events are handled under the lock, which is only ever held briefly. Held longer, handling
        is stuck, for example in a stat call on a hung filesystem.
        """
        if not self.pending_lock.acquire(timeout=1):
            return False
        self.pending_lock.release()
        return True

    def stop_new_checks(self) -> None:
        """Start no further checks. Safe in a signal handler: it neither waits nor takes the lock."""
        self._stopping = True

    def shutdown(self) -> None:
        """Cancel checks that haven't started, and wait for files being processed to finish.

        Timers are daemon threads, so without this wait the process would exit in the middle of a
        run. The wait has no limit of its own: the container's stop timeout bounds it.
        """
        self.stop_new_checks()
        with self._idle:
            for timer in self.pending_files.values():
                timer.cancel()
            self.pending_files.clear()
            if self._processing:
                logger.info(f"Waiting for {len(self._processing)} file(s) being processed")
            self._idle.wait_for(lambda: not self._processing)


class FileWatcher:
    """Watch directory for new PDF files and process them."""

    def __init__(
        self,
        input_dir: Path,
        process_callback: Callable[[Path], None],
        pattern: str = "*.pdf",
        stability_seconds: float = 5.0,
        require_ready_file: bool = False,
        heartbeat_file: Path | None = None,
    ):
        """`heartbeat_file`, if given, is touched while `watch()` is alive, for the health check."""
        self.input_dir = input_dir
        self.process_callback = process_callback
        self.pattern = pattern
        self.stability_seconds = stability_seconds
        self.require_ready_file = require_ready_file
        self.heartbeat_file = heartbeat_file
        self._heartbeat_failed = False
        self.running = False
        # Set by stop(). Unlike `running`, it is also seen by `scan_once()` on its own (`--once`).
        self._stop_requested = False
        self.observer: BaseObserver | None = None
        self.handler: ProcessingHandler | None = None
        self.processed_files: set[Path] = set()

        # Setup signal handlers for graceful shutdown
        signal.signal(signal.SIGTERM, self._signal_handler)
        signal.signal(signal.SIGINT, self._signal_handler)

        logger.info(f"FileWatcher initialized: {input_dir} (pattern={pattern})")

    def _signal_handler(self, signum: int, frame) -> None:
        logger.info(f"Received signal {signum}, shutting down...")
        self.stop()

    def _matching_files(self) -> list[Path]:
        """Return the regular files in the input directory that match the pattern, by name.

        Case is ignored: many scanners name their files `.PDF`.
        """
        files = [
            file_path
            for file_path in sorted(self.input_dir.glob(self.pattern, case_sensitive=False))
            if file_path.is_file() and not file_path.name.endswith(".ready")
        ]
        logger.debug(f"Scanning {self.input_dir}, found {len(files)} matching files")
        return files

    def _watch_for_an_interval(self, files: list[Path]) -> dict[Path, FileState | None]:
        """Read the state of `files`, then wait one stability interval so they can be checked.

        One look can't tell whether a file is still growing. In ready-file mode there is nothing to
        wait for. A stop ends the wait early; the files then count as not stable yet.
        """
        earlier = {file_path: read_file_state(file_path) for file_path in files}
        if files and not self.require_ready_file:
            # Short sleeps, so a stop isn't held up for the whole interval. A negative interval,
            # which the configuration accepts, waits not at all.
            deadline = time.monotonic() + self.stability_seconds
            while not self._stop_requested and (remaining := deadline - time.monotonic()) > 0:
                self._beat()
                time.sleep(min(remaining, 0.1))
        return earlier

    def _beat(self) -> None:
        """Touch the heartbeat file while `watch()` runs and handles events, for the health check.

        A watcher whose observer delivers no events, or whose handling is stuck, sees no new
        files, so it isn't alive.
        """
        if self.heartbeat_file is None or not self.running:
            return
        if self.observer is None or not _is_watching(self.observer):
            return
        if self.handler is None or not self.handler.is_responsive():
            return
        try:
            self.heartbeat_file.touch()
        except OSError as e:
            # Warn once: the loop beats every second.
            if not self._heartbeat_failed:
                logger.warning(f"Can't touch heartbeat file {self.heartbeat_file}: {e}")
            self._heartbeat_failed = True
        else:
            self._heartbeat_failed = False

    def _stop_beating(self) -> None:
        """Remove the heartbeat file, so the health check fails at once instead of when it ages."""
        if self.heartbeat_file is None:
            return
        try:
            self.heartbeat_file.unlink(missing_ok=True)
        except OSError as e:
            logger.warning(f"Can't remove heartbeat file {self.heartbeat_file}: {e}")

    def scan_once(self) -> int:
        """
        Scan directory once, process all ready files, and return how many were processed.

        Without ready files, the scan watches the new files for `stability_seconds` first, since one
        look can't tell whether a file is still growing. A file that isn't ready yet is skipped; the
        next scan checks it again. A stop lets the file being processed finish and starts no other.
        """
        from duplexer.io_utils import is_file_ready

        processed_count = 0

        candidates = [path for path in self._matching_files() if path not in self.processed_files]
        earlier = self._watch_for_an_interval(candidates)

        for file_path in candidates:
            if self._stop_requested:
                break
            if is_file_ready(
                file_path, self.require_ready_file, self.stability_seconds, earlier[file_path]
            ):
                self.processed_files.add(file_path)
                identity_before = _file_identity(file_path)
                try:
                    self.process_callback(file_path)
                    processed_count += 1
                except Exception as e:
                    logger.error(f"Failed to process {file_path.name}: {e}")
                # A new file with this name is picked up by the next scan.
                _forget_if_left(file_path, identity_before, self.processed_files)

        return processed_count

    def watch(self) -> None:
        """Watch the directory until stopped. Files already in it are processed once ready."""
        logger.info(f"Watching {self.input_dir} with watchdog")
        self.running = True

        handler = self.handler = ProcessingHandler(
            pattern=self.pattern,
            process_callback=self.process_callback,
            require_ready_file=self.require_ready_file,
            stability_seconds=self.stability_seconds,
        )

        # inotify events work on /ingest, a local bind mount. A filesystem without events, such as
        # a network share, would need watchdog's PollingObserver here instead.
        self.observer = Observer()
        self.observer.schedule(handler, str(self.input_dir), recursive=False)
        self.observer.start()
        self._beat()

        try:
            # Files that were waiting before the observer started send no event. Check them only
            # now, so one that settles after this check is still caught: either its next event
            # arrives, or the handler schedules the next check itself. They are checked here, one
            # after another, rather than each on a timer of its own.
            existing = self._matching_files()
            if existing:
                logger.info(f"Checking {len(existing)} existing file(s)")
            earlier = self._watch_for_an_interval(existing)
            for file_path in existing:
                if not self.running:
                    break
                handler._check_file_ready(file_path, earlier[file_path])
                self._beat()

            while self.running:
                self._beat()
                time.sleep(1)
        except KeyboardInterrupt:
            logger.info("Interrupted by user")
        finally:
            self._stop_beating()
            handler.shutdown()
            if self.observer:
                self.observer.stop()
                self.observer.join()
            self.running = False
            logger.info("Watchdog observer stopped")

    def stop(self) -> None:
        """Stop watching. `watch()` returns once the files being processed are done.

        This runs in the signal handler, possibly while the main thread holds the handler's lock
        in the startup check, so it only sets flags. `watch()` stops the observer itself: a second
        signal could arrive while `Observer.stop()` holds locks that aren't reentrant, and calling
        it again from that signal's handler, on the same thread, could deadlock.
        """
        self.running = False
        self._stop_requested = True
        if self.handler:
            self.handler.stop_new_checks()
