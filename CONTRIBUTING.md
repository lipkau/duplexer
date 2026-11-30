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
change a Renovate PR yourself, apply the label after reviewing the updated diff.

The release check runs before lint, tests and image builds. A bot comment links to the reason
when the check rejects a PR. Correct the label and rerun the failed jobs. The bot removes its
comment after the check passes. If the PR already merged, rerun the newest blocked `main` run.
