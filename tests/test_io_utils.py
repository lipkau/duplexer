"""Tests for I/O utilities."""

import os
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from duplexer.cli import _publish
from duplexer.io_utils import (
    cleanup_ready_file,
    ensure_dir,
    get_output_path,
    has_ready_file,
    is_file_ready,
    is_file_stable,
    read_file_state,
    safe_move,
)


def test_ensure_dir(tmp_path):
    """Test that ensure_dir creates a directory if it doesn't exist."""
    new_dir = tmp_path / "new_dir"
    assert not new_dir.exists()
    ensure_dir(new_dir)
    assert new_dir.exists()
    # Test that it doesn't fail if directory already exists
    ensure_dir(new_dir)
    assert new_dir.exists()


def test_is_file_stable(tmp_path):
    """Test that a file is stable once its size and modification time held for the interval."""
    test_file = tmp_path / "test.txt"
    test_file.write_text("initial content")
    an_hour_ago = time.time() - 3600
    os.utime(test_file, (an_hour_ago, an_hour_ago))

    state = read_file_state(test_file)
    assert state is not None
    a_second_ago = replace(state, read_at=state.read_at - 1.0)

    # An old modification time alone doesn't make a file stable
    assert not is_file_stable(test_file, 1.0, None)
    assert not is_file_stable(test_file, 1.0, state)
    assert is_file_stable(test_file, 1.0, a_second_ago)

    # A write that keeps the modification time still counts as a change
    with test_file.open("a") as f:
        f.write(" and more")
    os.utime(test_file, (an_hour_ago, an_hour_ago))
    assert not is_file_stable(test_file, 1.0, a_second_ago)

    # A different file that took the name with the same size and modification time is a change
    state = read_file_state(test_file)
    assert state is not None
    a_second_ago = replace(state, read_at=state.read_at - 1.0)
    replacement = tmp_path / "replacement.txt"
    replacement.write_bytes(test_file.read_bytes())
    os.utime(replacement, ns=(state.mtime_ns, state.mtime_ns))
    replacement.replace(test_file)
    assert not is_file_stable(test_file, 1.0, a_second_ago)

    # Test non-existent file
    assert read_file_state(tmp_path / "nonexistent.txt") is None
    assert not is_file_stable(tmp_path / "nonexistent.txt", 1.0, a_second_ago)


def test_has_ready_file(tmp_path):
    """Test .ready file detection."""
    test_file = tmp_path / "test.txt"
    test_file.touch()

    assert not has_ready_file(test_file)

    ready_file = tmp_path / "test.txt.ready"
    ready_file.touch()

    assert has_ready_file(test_file)


def test_is_file_ready(tmp_path):
    """Test logic for determining if a file is ready for processing."""
    test_file = tmp_path / "test.txt"
    test_file.write_text("content")

    # Mode: require_ready_file = True
    assert not is_file_ready(test_file, True, 1.0, None)
    (test_file.parent / f"{test_file.name}.ready").touch()
    assert is_file_ready(test_file, True, 1.0, None)

    # Mode: stability-based
    state = read_file_state(test_file)
    assert state is not None
    assert not is_file_ready(test_file, False, 1.0, state)
    assert is_file_ready(test_file, False, 1.0, replace(state, read_at=state.read_at - 1.0))


def test_safe_move(tmp_path):
    """Test safe_move functionality."""
    source_dir = tmp_path / "source"
    dest_dir = tmp_path / "dest"
    source_dir.mkdir()
    dest_dir.mkdir()

    source_file = source_dir / "move_me.txt"
    source_file.write_text("content")

    # Basic move
    moved_path = safe_move(source_file, dest_dir)
    assert moved_path is not None
    assert moved_path == dest_dir / "move_me.txt"
    assert not source_file.exists()
    assert moved_path.exists()

    # Move with name conflict
    source_file.write_text("content 2")
    conflict_file = dest_dir / "move_me.txt"
    assert conflict_file.exists()

    moved_path_conflict = safe_move(source_file, dest_dir)
    assert moved_path_conflict is not None
    assert moved_path_conflict == dest_dir / "move_me_1.txt"
    assert not source_file.exists()
    assert moved_path_conflict.exists()


@pytest.mark.parametrize(
    "move",
    [
        pytest.param(
            lambda source, dest_dir: _publish(source, dest_dir / "scan.pdf"), id="publish"
        ),
        pytest.param(safe_move, id="archive"),
    ],
)
def test_two_moves_to_the_same_name_at_the_same_time_keep_both_files(tmp_path, monkeypatch, move):
    """Two scans moved to `scan.pdf` together, with `scan.pdf` already taken, must not both pick `scan_1.pdf`."""
    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()
    (dest_dir / "scan.pdf").write_text("earlier")
    first, second = tmp_path / "first" / "scan.pdf", tmp_path / "second" / "scan.pdf"
    for source in (first, second):
        source.parent.mkdir()
        source.write_text(source.parent.name)

    # Hold the first move after it has chosen its name, until the second has had its chance.
    first_is_moving, release_first = threading.Event(), threading.Event()

    def held_if_first(real_move):
        def move_file(self, target):
            if self == first:
                first_is_moving.set()
                release_first.wait(5)
            return real_move(self, target)

        return move_file

    monkeypatch.setattr(Path, "rename", held_if_first(Path.rename))
    monkeypatch.setattr(Path, "replace", held_if_first(Path.replace))

    first_move = threading.Thread(target=move, args=(first, dest_dir))
    first_move.start()
    assert first_is_moving.wait(5)
    second_move = threading.Thread(target=move, args=(second, dest_dir))
    second_move.start()
    second_move.join(0.5)  # Without the lock, the second move picks the same name and lands first.
    release_first.set()
    first_move.join(5)
    second_move.join(5)

    assert sorted(f.read_text() for f in dest_dir.iterdir()) == ["earlier", "first", "second"]


def test_get_output_path():
    """Test output path generation."""
    input_path = Path("/scans/document.pdf")
    output_dir = Path("/processed")
    suffix = ".done"
    expected = Path("/processed/document.done.pdf")
    assert get_output_path(input_path, output_dir, suffix) == expected


def test_cleanup_ready_file(tmp_path):
    """Test removal of .ready sidecar file."""
    test_file = tmp_path / "test.txt"
    ready_file = tmp_path / "test.txt.ready"

    test_file.touch()
    ready_file.touch()

    assert ready_file.exists()
    cleanup_ready_file(test_file)
    assert not ready_file.exists()

    # Test that it doesn't fail if ready file doesn't exist
    cleanup_ready_file(test_file)
    assert not ready_file.exists()
