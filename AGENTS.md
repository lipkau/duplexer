# Duplexer

Interleaves manually duplex-scanned PDFs. It runs as a container, watches `/ingest`, and writes the merged PDF to
`/completed`; paperless-ngx is the main consumer. `README.md` covers configuration and deployment.

A scan holds all fronts, then all backs in reverse: `F1 … Fn, Bn … B1`. The output is `F1, B1, F2, B2, … Fn, Bn`.

## Validate

Run `make fmt-check && make lint && make lint-md && make test-ci` before committing; CI runs the same targets.
`make test-ci` skips the slow performance tests (`@pytest.mark.slow`); `make test-performance` runs only those, and
`make test` runs everything. `make help` lists the other targets.

## Processing rules

These protect users' scans, so keep them when changing `interleave.py`, `io_utils.py`, `watcher.py` or `cli.py`:

- Write output to a temporary file and rename it into place. Never leave a partial PDF in `/completed`.
- Archive the original only after the output exists. A file that fails goes to `/ingest/failed` with a note
  beside it (`<name>.txt`) that gives the reason, and a log line naming the file and the reason.
- Process a file only once it is stable (the same file, with size and modification time unchanged while Duplexer
  watched it for `FILE_STABILITY_SECONDS`, or its `.ready` file exists in ready-file mode). A modification time in the past doesn't
  make a file stable: a copy can set it before the content is written. Never process a `.ready` file as a PDF.
- Never reprocess a completed file: a restart in the middle of a run must not create duplicates. The publish record in
  `/ingest/archive/.publishing` lets the next attempt finish an interrupted run instead.
- A reused filename is a new scan. Never skip it, and never overwrite an output still in `/completed`.
  It can also arrive while the earlier scan is processed: before you move an input, check that its size and modification time are unchanged.
- Keep page sizes, rotations and metadata (title, author, creator).
- Hold a scan's data in memory only once: open the input and pass pypdf the file, not its path.
- Watching is event-driven (watchdog plus timers).
- Raise `DuplexError` or a subclass such as `InvalidPageCountError` for bad input.

## Code layout

- `interleave.py`: PDF logic only, no file handling beyond reading and writing.
- `io_utils.py`: stability checks, atomic writes, path helpers.
- `watcher.py`: directory watching.
- `cli.py`: the Click CLI and environment variables.

The paths `/ingest` and `/completed` are fixed. Everything else is an environment variable with a default.
A new option needs all of: the `ENV` default in the `Dockerfile`, loading in `cli.py`, and a row in the README's
configuration table.

## Tests

Generate test PDFs with reportlab in fixtures (`tests/conftest.py`); don't commit binary PDFs.
Cover odd page counts, empty and corrupt files, and files that are still being written.

## Commits

Conventional Commits, such as `fix(watcher): wait for the ready file before reading`.

## Images

CI publishes `ghcr.io/lipkau/duplexer`; the workflows in `.github/workflows/` define the tags.
For PRs that affect the shipped image, explain the compatibility impact and apply exactly one of
`release:patch`, `release:minor`, or `release:major` when opening or updating the PR. If the level is
unclear, ask and leave the PR unlabeled. See [Contributing](CONTRIBUTING.md) for examples.
The deployment lives in `lipkau/docker.config`.
