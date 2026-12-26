# Workflow reference

Everything that goes in the workflow file.

## Inputs

All inputs are optional. An input set to an empty string uses its default.

| Input | Default | Description |
|---|---|---|
| `max_text_size_kb` | no limit | Size limit for text files, in KB. Acts as one `error` rule. See [Policy file or inputs](#policy-file-or-inputs). |
| `max_binary_size_kb` | no limit | Size limit for binary files, in KB. Acts as one `error` rule. |
| `disallow_extensions` | none | Extensions to disallow, separated by commas and/or whitespace, e.g. `"exe, dll, zip"` (leading dots optional). Acts as one `error` rule. |
| `policy_path` | `.github/repo-size-guardian.yml` | Path to the [policy file](policy.md). If no file exists there, the three inputs above apply instead. |
| `fail_on` | `error` | Which violations fail the job. `error`: only errors fail it. `any`: any violation fails it. |
| `scan_mode` | `history` | `history` or `diff`. See [Scan modes](#scan-modes). |
| `dedupe_blobs` | `true` | Report each file content once per path, at the earliest commit that added it. `false` reports every commit that adds it. |
| `annotate_pr` | `true` | Add an [annotation](results.md#annotations) for each violating file. |
| `max_annotations` | `10` | Maximum number of annotations. `0` means no limit. |
| `upload_report` | `true` | Upload the results as an artifact, for the [pull request comment](#pull-request-comment). |
| `base_ref` | from the `pull_request` event | Commit or ref to compare from. See [Choosing the commits](#choosing-the-commits). |
| `head_ref` | from the `pull_request` event | Commit or ref to compare to. |

Sizes are in KB, where 1 KB = 1024 bytes. Numbers must be 0 or greater.
Booleans accept `true`/`false`, `yes`/`no` and `1`/`0`. An invalid value
stops the run with [exit code 2](results.md#exit-codes).

## Policy file or inputs

A [policy file](policy.md) and `disallow_extensions`/`max_text_size_kb`/
`max_binary_size_kb` can't be combined. If a policy file exists at
`policy_path` and any of the three is also set, the run stops with a
configuration error. Remove one or the other. The
[policy guide](../policy-guide.md#1-move-from-the-inputs) shows the inputs
written as rules.

## Outputs

| Output | Description |
|---|---|
| `violating_file_count` | Number of distinct files with at least one violation. |
| `violation_count` | Total number of violations, of any severity. |
| `summary` | One line, e.g. `2 violations in 2 files (1 error, 1 warning)`, `No violations found`, or `Nothing was checked` if there are no rules. |

## Triggers

The action runs on `pull_request` events. On an event without a pull request,
such as `push`, it stops with exit code 2 unless `base_ref` and `head_ref`
are set.

Pull requests from first-time contributors run only after a maintainer
approves the workflow run. This is a GitHub Actions setting that applies to
every action.

## Scan modes

| Mode | What is scanned | Use when pull requests are merged with |
|---|---|---|
| `history` | Every commit in the pull request that is not already on the base branch. | A merge commit, or rebase |
| `diff` | The net change from the merge-base to the head, as on the "Files changed" tab. | Squash |

In `history` mode, a file added in one commit and deleted in a later one is
still reported, because both commits reach your history. A squash merge
keeps only the net change, so `diff` mode scans only that.

Merging the base branch into the pull request doesn't add the base branch's
files to the scan. A merge commit counts only for the files it changes itself,
such as a resolved conflict.

## Choosing the commits

The action compares a base and a head commit, then scans what the head adds
to the base.

| Commit | Taken from, in order |
|---|---|
| Base | `base_ref` → `origin/$GITHUB_BASE_REF`, if the checkout has it → the event's `pull_request.base.sha` |
| Head | `head_ref` → the event's `pull_request.head.sha` → `HEAD` |

## Pull request comment

A pull request from a fork runs with a read-only token, so the action can't
comment on it directly. The comment comes from a second workflow, which runs
after the first one finishes. [Finish the setup](../setup.md#1-add-the-pull-request-comment)
has its file. Without it, everything but the comment still works.

| Part | Needs |
|---|---|
| The workflow that scans | A `name`. |
| The workflow that comments | `on: workflow_run` with that name, the permissions `actions: read`, `contents: read` and `pull-requests: write`, and `technic960183/repo-size-guardian/comment` as a step. |

- Use the same version of both actions. Otherwise the comment may say
  `no results`, because the comment action can't read a report in a format
  it doesn't know.
- The second workflow runs only once it's on the default branch, and always
  in the default branch's version.
- It isn't listed among the pull request's checks. The first workflow alone
  decides whether the check passes.
- Don't build or test the pull request's code in the job that scans. Code
  from the pull request could replace the report.
- If your repository or organization allows only selected actions, add both
  `technic960183/repo-size-guardian@*` and
  `technic960183/repo-size-guardian/comment@*` under Settings → Actions →
  General. Without the second one, the comment workflow fails to start.
- If one workflow run uses the action more than once, the comment shows the
  report uploaded last. Set `upload_report: false` on the others.

The comment action has one input, `github_token`, which defaults to the
workflow's own token.

[Results](results.md#pull-request-comment) describes what the comment says.

## Requirements

- **Full history.** Check out with `fetch-depth: 0`. A shallow clone stops
  the run with exit code 2.
- **The `file` command**, for `mime_types` matching only. See
  [MIME types](policy.md#mime-types).
- **Python.** The action sets up Python 3 with `actions/setup-python`, which
  stays on the `PATH` for later steps in the same job.
