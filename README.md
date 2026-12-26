# Duplexer

[![CI](https://github.com/lipkau/duplexer/actions/workflows/ci.yml/badge.svg)][ci]
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)][license]
[![GitHub Release](https://img.shields.io/github/v/release/lipkau/duplexer)][release]
[![Container Image](https://img.shields.io/badge/container-ghcr.io-blue)][container]
[![Works with paperless-ngx](https://img.shields.io/badge/works%20with-paperless--ngx-blue)][paperless]

[ci]: https://github.com/lipkau/duplexer/actions/workflows/ci.yml
[license]: https://opensource.org/licenses/MIT
[release]: https://github.com/lipkau/duplexer/releases
[container]: https://github.com/lipkau/duplexer/pkgs/container/duplexer
[paperless]: https://github.com/paperless-ngx/paperless-ngx

A Docker service that automatically interleaves manually duplex-scanned PDFs.

## Why?

When scanning documents on a scanner without auto-duplex, you scan all front pages
first, then flip the stack and scan all back pages. The back pages come out in
reverse order. Duplexer automatically interleaves these pages into the correct order.

**Input:** F1, F2, F3, ..., Fn, Bn, B(n-1), ..., B1
**Output:** F1, B1, F2, B2, F3, B3, ..., Fn, Bn

## Features

- Automatic interleaving of front and back pages
- Continuous directory watching with file stability checks
- Atomic writes - no partial files
- Idempotent - won't reprocess already-completed files
- Handles odd page counts (insert blank page or move to failed)
- Moves damaged scans to failed instead of publishing them with missing pages or images
- Flexible file detection (stability-based or .ready sidecar files)
- Docker-ready with health checks

## Workflow

1. Drop your scanned PDFs in `/ingest`
2. Duplexer detects new files and waits until their size and modification time stop changing (default 5 seconds)
3. Pages are interleaved and written to `/completed`
4. Original is archived to `/ingest/archive`

A scan whose name is already taken gets a number: `scan.duplex_1.pdf` in `/completed`, `scan_1.pdf` in the archive.
If a new scan replaces a file that is still being processed, it stays in `/ingest` and is processed next.
The replaced original no longer exists, so only the new one reaches the archive.

A PDF that can't be processed moves to `/ingest/failed`, and the log gives the reason.
That includes a damaged scan in which a page or something drawn on it is missing.
Scan or copy it again.
Other damage, such as inside an image's data, isn't detected.

On `docker stop`, Duplexer finishes the scans it is processing, then exits. Docker kills the container after 10
seconds by default; if a large scan takes longer, raise the limit with `docker stop --timeout` or Compose's
`stop_grace_period`. A scan cut short is processed again, or its run finished, on the next start.

While it processes a scan, Duplexer needs about the size of the PDF in memory, on top of the 30 MB it uses when idle.
Two scans that arrive together are processed at the same time.
A scan that changes while it is processed is not published, since its pages could be a mix of two scans.

## Quick Start with Docker

Pull and run:

```bash
docker run -d \
  -v /path/to/scans:/ingest \
  -v /path/to/output:/completed \
  -e LOG_LEVEL=INFO \
  --name duplexer \
  ghcr.io/lipkau/duplexer:latest
```

**Available tags:**

- `latest`, `main` — the newest successful build of `main`
- `v1.2.3` — an immutable release. The matching numeric tag `1.2.3` points to the same image
- `1.2`, `1` — moving release aliases
- `sha-<commit>` — a build by commit
- `pr-<number>` — a pull request build, eligible for cleanup seven days after publication

The legacy `v1` and `dev` tags are frozen.

`docker run --rm ghcr.io/lipkau/duplexer:<tag> --version` prints the release an image belongs to.
Pull request builds print `0.0.0+unknown`, and images released before this feature print `0.1.0`.

For Docker Compose examples (including paperless-ngx integration), see [`docker-compose.examples.md`](docker-compose.examples.md).

## Configuration

### Directory Paths

Duplexer uses hardcoded paths inside the container. Mount your directories via Docker:

| Path              | Purpose                          | Mount                           |
| ----------------- | -------------------------------- | ------------------------------- |
| `/ingest`         | Input directory for new PDFs     | `-v /path/to/scans:/ingest`     |
| `/completed`      | Output directory for processed   | `-v /path/to/output:/completed` |
| `/ingest/archive` | Successfully processed originals | (auto-created)                  |
| `/ingest/failed`  | Invalid, damaged or failed PDFs  | (auto-created)                  |

### Environment Variables

| Variable                 | Default   | Description                                                        |
| ------------------------ | --------- | ------------------------------------------------------------------ |
| `LOG_LEVEL`              | `INFO`    | Logging: `DEBUG`, `INFO`, `WARNING`, `ERROR`                       |
| `SCAN_GLOB`              | `*.pdf`   | File pattern to watch, in any case (e.g., `scan_*.pdf`)            |
| `FILE_STABILITY_SECONDS` | `5.0`     | Seconds a file's size and modification time must stay unchanged    |
| `REQUIRE_READY_FILE`     | `false`   | If `true`, only process PDFs with matching `.ready` sidecar file   |
| `REVERSE_BACKS`          | `true`    | Back pages are in reverse order (normal for manual duplex)         |
| `INSERT_BLANK_LASTBACK`  | `false`   | Insert blank page for odd counts; `false` moves to failed          |
| `OUTPUT_SUFFIX`          | `.duplex` | Suffix for output filenames (e.g., `scan.pdf` → `scan.duplex.pdf`) |

An empty value means the default, except for `OUTPUT_SUFFIX`, where it means no suffix.
Duplexer stops with an error at startup if a value isn't valid, so check the log if the container keeps restarting.
In a Compose list, write `- REVERSE_BACKS=true`: in `- REVERSE_BACKS="true"` the quotes are part of the value.
`SCAN_GLOB` matches the names of files directly in `/ingest`, so it can't contain a folder.

### Example with Custom Settings

```bash
docker run -d \
  -v /scans:/ingest \
  -v /output:/completed \
  -e LOG_LEVEL=DEBUG \
  -e FILE_STABILITY_SECONDS=10.0 \
  -e INSERT_BLANK_LASTBACK=true \
  -e OUTPUT_SUFFIX=.interleaved \
  --name duplexer \
  ghcr.io/lipkau/duplexer:latest
```

### Health Check

The image's health check reports the container healthy while `/ingest` and `/completed` are
directories and `/tmp/duplexer.alive` was touched in the last 30 seconds. The watcher touches that
file about once a second while watchdog's observer thread and its emitter threads are alive and the
lock that its file checks share comes free within a second, and removes it when it stops. So the
container turns unhealthy, after the check's retries, when the watcher has stopped, its loop hangs,
the observer or an emitter thread has ended, or a file check hangs while holding that lock, such as
on a hung filesystem. Not detected: a stall elsewhere, such as in a file check outside that lock,
and the end of the inotify reader thread that watchdog runs inside an emitter on Linux, since
checking it would rely on watchdog's internals. Files found at startup are processed on the
watcher's loop, so one that takes more than about two minutes shows the container as unhealthy until
it is done. `/tmp` must be writable; with `read_only: true`, mount a `tmpfs` there.

## Integration with paperless-ngx

See [`docker-compose.examples.md`](docker-compose.examples.md) for adding Duplexer to a paperless-ngx Compose project.
