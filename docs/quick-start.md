# Quick start

Set up repo-size-guardian and read your first report.

## 1. Add the workflows

Create `.github/workflows/repo-size-guardian.yml`, which checks each pull
request:

```yaml
name: Repo Size Guardian
on: pull_request

jobs:
  repo-size-guardian:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0
      - uses: technic960183/repo-size-guardian@v1
```

`fetch-depth: 0` checks out the full history, which the action needs to scan
every commit in a pull request.

Then create `.github/workflows/repo-size-guardian-comment.yml`, which lists
the files it finds in a comment on the pull request:

```yaml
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

Comments start once this second file is on your default branch. Until then,
read the results in the job summary.

## 2. Set your limits

Add inputs to the action step in the first file:

```yaml
      - uses: technic960183/repo-size-guardian@v1
        with:
          max_text_size_kb: 1000
          max_binary_size_kb: 200
```

The check now fails when any commit in a pull request adds a text file over
1000 KB or a binary file over 200 KB. A third input,
`disallow_extensions: "exe, zip"`, bans file types at any size. For anything
more, the [policy guide](policy-guide.md) covers moving to a policy file.

If you squash-merge your pull requests, also add `scan_mode: diff`. Only the
final result reaches your branch, so a file that a pull request adds and
deletes again does no harm.

## 3. Try it without blocking (optional)

Let the check report without failing while you tune your limits:

```yaml
      - uses: technic960183/repo-size-guardian@v1
        continue-on-error: true
        with:
          max_text_size_kb: 1000
          max_binary_size_kb: 200
```

The comment still marks violations with ❌, but the check passes. Remove
`continue-on-error` when you're ready to enforce your limits.

## 4. Open a pull request

The comment, the job summary and the job log show what was found. The log
looks like this:

```
Repo Size Guardian scan report
================================
Commits scanned: 3  |  File changes: 3

  ERROR  b1c5b3a  assets/demo.mp4  (1.4 MB)  Binary file over the 200 KB limit. Deleted later, but an earlier commit still contains it.  [rule: max_binary_size_kb]

1 violation in 1 file (1 error)
```

Here, the pull request added `assets/demo.mp4` and deleted it again in the
next commit. The video is still reported, because the action checks every
commit, not only the final result.

On your first run, check that `Commits scanned` matches the number of commits
in the pull request.

## 5. Block merging (optional)

A failing check doesn't stop a merge on its own. To block pull requests that
fail it, make `repo-size-guardian` a required status check in a
[branch protection rule](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/managing-a-branch-protection-rule#creating-a-branch-protection-rule).

## Next

- [Policy guide](policy-guide.md): write a policy that fits your repository.
- [Output reference](reference/output.md): every part of the report, and
  what each error means.
