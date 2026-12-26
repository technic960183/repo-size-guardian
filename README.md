# repo-size-guardian

[![CI](https://github.com/technic960183/repo-size-guardian/actions/workflows/ci.yml/badge.svg)](https://github.com/technic960183/repo-size-guardian/actions/workflows/ci.yml)
[![codecov](https://codecov.io/gh/technic960183/repo-size-guardian/graph/badge.svg)](https://codecov.io/gh/technic960183/repo-size-guardian)

Keep large files out of your Git history, including the ones a pull request
adds in one commit and deletes in a later one.

Such a file is easy to miss in review: "Files changed" doesn't show it, yet
once the pull request's commits are merged, it stays in your history forever.

repo-size-guardian is a GitHub Action that checks every commit in a pull
request against your size and file type rules, and comments on the pull
request with what it finds:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/technic960183/repo-size-guardian/resource/images/comment-dark.png">
  <img alt="A pull request comment titled “Repo Size Guardian: 2 files not allowed, 1 file with warnings”. A table gives each file's size and the reason, and a note below says what it takes to pass. The first file, docs/demo.mp4, is marked “Deleted later, but an earlier commit still contains it.”" src="https://raw.githubusercontent.com/technic960183/repo-size-guardian/resource/images/comment-light.png">
</picture>

You can start using it even if your repository already has large files: it
checks only what a pull request adds or changes.

## Set it up

Add this file to your repository, with the limits you want:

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
          fetch-depth: 0    # full history, so every commit can be checked
      - uses: technic960183/repo-size-guardian@v1
        with:
          max_text_size_kb: 1000
          max_binary_size_kb: 200
          disallow_extensions: "exe, dll, zip"
```

From then on, every new or updated pull request is checked, and the results
appear in the job summary and in annotations.

If you always squash-merge, add `scan_mode: diff` next to the limits, so that
only the final result is checked.

**[Finish the setup](https://github.com/technic960183/repo-size-guardian/blob/main/docs/setup.md)**
to:

- Add the pull request comment shown above.
- See it catch a large file that a later commit deletes.
- Make the check required, so that a failure blocks merging.

Everything works on pull requests from forks, too.

## Write your own rules

Describe what your repository allows, as precisely as you need: different
limits for different paths and file types, exceptions, warnings, and your own
advice to authors. The rules go in `.github/repo-size-guardian.yml`, in place
of the limits above. These produced the comment at the top of this page:

```yaml
# .github/repo-size-guardian.yml
rules:
  - id: allowed
    match: { globs: ["vendor/**", "docs/intro.mp4"] }
    action: stop    # skip the rules below for these files
  - id: videos
    description: Videos belong on the project website
    match: { extensions: [mp4, mov], size: ">1MB" }
  - id: executables
    description: Download tools in CI instead of committing them
    match: { extensions: [exe, dll] }
  - id: notebook-output
    description: Clear the notebook's output before committing
    match: { extensions: [ipynb], size: ">500KB" }
    action: warn    # report the file, but don't fail the check
```

Rules run top to bottom, and a match without an `action` fails the check. The
[policy guide](https://github.com/technic960183/repo-size-guardian/blob/main/docs/policy-guide.md)
builds a complete policy step by step.

## Reference

- [Workflow](https://github.com/technic960183/repo-size-guardian/blob/main/docs/reference/workflow.md):
  every setting in the workflow file.
- [Policy](https://github.com/technic960183/repo-size-guardian/blob/main/docs/reference/policy.md):
  every rule key, and how files are matched.
- [Results](https://github.com/technic960183/repo-size-guardian/blob/main/docs/reference/results.md):
  where results appear, and what each error means.

## License

[MIT](https://github.com/technic960183/repo-size-guardian/blob/main/LICENSE)
