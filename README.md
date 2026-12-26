# repo-size-guardian

[![CI](https://github.com/technic960183/repo-size-guardian/actions/workflows/ci.yml/badge.svg)](https://github.com/technic960183/repo-size-guardian/actions/workflows/ci.yml)
[![codecov](https://codecov.io/gh/technic960183/repo-size-guardian/graph/badge.svg)](https://codecov.io/gh/technic960183/repo-size-guardian)

Keep large files out of your Git history, including the ones a pull request
adds in one commit and deletes in a later one.

Merged along with its commits, such a file stays in your history, and in
every clone, for good. Most size checks only look at the final diff;
repo-size-guardian checks every commit a pull request brings in, and blocks
the files you don't want before they enter your repository.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/technic960183/repo-size-guardian/resource/images/comment-dark.png">
  <img alt="Example comment: Repo Size Guardian lists three files, including a deleted video that an earlier commit still contains" src="https://raw.githubusercontent.com/technic960183/repo-size-guardian/resource/images/comment-light.png">
</picture>

`demo.mp4` was deleted in the very next commit. "Files changed" no longer
shows it, but every clone would still download it.

## Usage

```yaml
# .github/workflows/repo-size-guardian.yml
name: Repo Size Guardian
on: pull_request

jobs:
  repo-size-guardian:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0    # full history, so every commit can be scanned
      - uses: technic960183/repo-size-guardian@v1
        with:
          max_text_size_kb: 1000
          max_binary_size_kb: 200
          disallow_extensions: "exe, dll, zip"
```

This blocks a commit that adds a text file over 1000 KB, a binary file over
200 KB, or a file with a banned extension, at any size. If you squash-merge
your pull requests, add `scan_mode: diff`: only the final result reaches your
branch, so only that needs checking.

A second workflow lists those files in a comment on the pull request:

```yaml
# .github/workflows/repo-size-guardian-comment.yml
name: Repo Size Guardian comment
on:
  workflow_run:
    workflows: [Repo Size Guardian]
    types: [completed]

permissions:
  actions: read
  contents: read
  pull-requests: write

jobs:
  comment:
    runs-on: ubuntu-latest
    steps:
      - uses: technic960183/repo-size-guardian/comment@v1
```

That's the whole setup.

For more control, use a policy file instead of those inputs:

```yaml
# .github/repo-size-guardian.yml
rules:
  - id: skip-vendor
    match: { globs: ["vendor/**"] }
    action: stop
  - id: no-executables
    match: { extensions: [exe, dll, zip] }
  - id: large-binaries
    match: { binary: true, size: ">200KB" }
  - id: large-csv
    description: CSV files belong in the data bucket
    match: { globs: ["**/*.csv"], size: ">2MB" }
    action: warn
```

Rules run top to bottom. `stop` skips every later rule for a matching file,
so nothing under `vendor/` is checked. `warn` reports a file without failing
the job, and `description` tells the author what to do about it. The
[policy guide](https://github.com/technic960183/repo-size-guardian/blob/main/docs/policy-guide.md)
builds a complete policy step by step.

- Rules by path, extension, type or size, each set to warn, block, or stop
  checking further rules
- Results in a comment on the pull request, in the job summary and as
  annotations
- Works on pull requests from forks, without any secrets

**[Quick start →](https://github.com/technic960183/repo-size-guardian/blob/main/docs/quick-start.md)**
· [Policy guide](https://github.com/technic960183/repo-size-guardian/blob/main/docs/policy-guide.md)
· Reference:
[Workflow](https://github.com/technic960183/repo-size-guardian/blob/main/docs/reference/workflow.md),
[Policy](https://github.com/technic960183/repo-size-guardian/blob/main/docs/reference/policy.md),
[Output](https://github.com/technic960183/repo-size-guardian/blob/main/docs/reference/output.md),
[Versioning](https://github.com/technic960183/repo-size-guardian/blob/main/docs/reference/versioning.md)

## License

[MIT](https://github.com/technic960183/repo-size-guardian/blob/main/LICENSE)
