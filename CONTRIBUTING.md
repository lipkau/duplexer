# Contributing to Duplexer

## Choose a release label

When a PR changes the shipped image, explain the compatibility impact in the PR and apply one
label in GitHub's **Labels** sidebar:

- `release:patch` for compatible fixes or maintenance, such as a base image security fix.
- `release:minor` for a new feature that works with existing deployments.
- `release:major` for a change that requires users to update their config, mounts, clients, or data.

Review the impact against an existing installation. If you're unsure, leave the label unset and
ask in the PR. CI checks the classification, and an unclassified change on `main` blocks image
publication. A Conventional Commit title with `!:` requires `release:major`. Docs-only and
test-only changes need no release label. Updates limited to the Python `dev` extra also need no
label and do not cut a release.

Renovate labels routine dependency updates. For a shipped change marked `release:review`,
replace the release labels with the one that matches the actual compatibility impact. If you
change a Renovate PR yourself, review the final diff. Have a maintainer remove and reapply
the label, even if the level stays the same.

The release check runs before lint, tests and image builds. A bot comment links to the reason
when the check rejects a PR. Correct the label and rerun the failed jobs. The bot removes its
comment after the check passes. If the PR already merged, rerun the newest blocked `main` run.

A direct push or merge without a matching PR blocks publication. The exception is Renovate's
branch automerge: a verified `renovate[bot]` commit is classified by its `Release:` trailer.
Otherwise, review the unpublished changes and get approval for an explicit `vX.Y.Z` tag on the
current `main` commit. A tag push starts no image build. Run CI on `main` to publish the reviewed
baseline.

## Runtime dependencies

The image installs the runtime dependencies only from `requirements.lock`, which pins each one
with its hashes. After you change `dependencies` in `pyproject.toml`, regenerate the lock with
[uv](https://docs.astral.sh/uv/) and commit both files:

```bash
uv pip compile --universal --generate-hashes --python-version=3.15 --output-file=requirements.lock pyproject.toml
```

Keep the command as written: Renovate reruns it from the lock file's header to update the lock,
and accepts only some options, each with `=` before its value. Change `--python-version` when the
base image moves to another Python release. Like Renovate, take only releases at least three days
old: set `UV_EXCLUDE_NEWER` to a time three days ago. An environment variable stays out of the
header.

## Version

The repository holds no version number. A checkout reports a development version from Git, such
as `1.0.7.dev2+g1234567`. On `main`, the release check plans the next version from the release
labels, and CI builds it into the image before the release tags that image. Runs on `main` wait
for each other so each plan sees the previous release. Rerun only the newest `main` run: a rerun
of an older one replaces a newer pending run. If a release refuses an image built for another
version and its run is still the newest, rerun all its jobs; otherwise the newer run releases
those changes.
