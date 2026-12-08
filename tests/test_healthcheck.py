"""Tests for the container's health check."""

import os
import time

from duplexer.healthcheck import heartbeat_is_fresh


def test_a_recent_heartbeat_is_healthy(tmp_path):
    heartbeat = tmp_path / "duplexer.alive"
    heartbeat.touch()

    assert heartbeat_is_fresh(heartbeat, max_age=30)


def test_an_old_heartbeat_is_unhealthy(tmp_path):
    heartbeat = tmp_path / "duplexer.alive"
    heartbeat.touch()
    a_minute_ago = time.time() - 60
    os.utime(heartbeat, (a_minute_ago, a_minute_ago))

    assert not heartbeat_is_fresh(heartbeat, max_age=30)


def test_a_missing_heartbeat_is_unhealthy(tmp_path):
    assert not heartbeat_is_fresh(tmp_path / "duplexer.alive", max_age=30)
