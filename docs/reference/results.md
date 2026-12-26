# Results reference

Where a run's results appear, how to read them, and what its errors mean.

## Where results appear

| Place | Contains | Limit |
|---|---|---|
| [Job log](#job-log) | Every violating file, plus the scan counts. | None |
| [Job summary](#job-summary) | A table of violating files, and what it takes to pass. | First 100 rows |
| [Annotations](#annotations) | One per violating file, attached to it. | `max_annotations`, and GitHub's own cap |
| [Pull request comment](#pull-request-comment) | A table of violating files. Comes from a [second workflow](workflow.md#pull-request-comment). | First 20 files |
| [Step outputs](workflow.md#outputs) | `violating_file_count`, `violation_count` and `summary`. | None |

A file can hit more than one rule; it still appears once, at its highest
severity, listing every rule it hit. The same path can appear twice if a
pull request replaces one violating version of a file with another.

## Scan counts

The job log starts with the scan counts:

```
Commits scanned: 3  |  File changes: 3
```

| Count | Meaning |
|---|---|
| Commits scanned | Commits in the head that are not in the base, including commits that change no files. |
| File changes | Files added, changed or deleted in those commits, counted once per commit. |

`Commits scanned` should match the number of commits in the pull request.
A much smaller number means the wrong range was scanned: check
`fetch-depth: 0` and the [trigger](workflow.md#triggers).

In `diff` mode the line reads `Commits: 3  |  File changes in the final diff: 2`,
since the commits aren't scanned one by one.

The job summary gives the same numbers in a sentence.

## Job log

One line per violating file (see [above](#where-results-appear) for when a
path can appear twice):

```
  WARN   7dfd83b  big.log  (58.6 KB)  Logs belong in the artifact store (over 50 KB)  [rule: big-log]
  ERROR  7dfd83b  notebook.ipynb  (3 B)  Matches the rule 'no-notebooks'  [rule: no-notebooks]
```

The fields are severity, the commit that introduced this version of the
file, path, [size](policy.md#sizes), the violation message(s) (joined by
`; ` when a file hit more than one rule), and the rule(s) that matched —
`[rule: name]`, or `[rules: name, name]` for several. See
[How rules are applied](policy.md#how-rules-are-applied) for why a file can
hit more than one rule. In `diff` mode, the commit is the head commit.

If a later commit deletes or changes this version of the file, the message
says so:

| Note | Meaning |
|---|---|
| `Deleted later, but an earlier commit still contains it.` | The file isn't in the pull request's last commit. |
| `Changed later, but an earlier commit still contains this version.` | The file is still there, with other content. |

## Job summary

The summary shows the status, a table of violating files (severity, file,
size, commit, reason, rules) and, if the check fails, what it takes to pass.
The table stops at 100 rows; the job log lists everything. In `diff` mode
there is no commit column.

## Annotations

Each violating file becomes an `error` or `warning` annotation, listing
every rule it hit and the file's size, with no line number.

- The action adds up to `max_annotations` (default 10) annotations, then one
  notice saying how many more results there are. The job log lists them all.
- GitHub shows at most 10 error, 10 warning and 10 notice annotations per
  step, whatever `max_annotations` says.
- An annotation appears on the "Files changed" tab only if the file is in
  the pull request's final diff. A file added and deleted within the pull
  request has its annotation on the Checks tab.

## Pull request comment

Each pull request gets at most one comment, updated after every run. A pull
request without violations gets none, unless an earlier run left one or the
pull request changes the policy or the workflow.

| Title | Meaning |
|---|---|
| ❌ … files not allowed | The violations fail the job. With `fail_on: any`, files with only warnings fail it too. |
| ⚠️ … files with warnings | There are violations, but they don't fail the job. |
| ✅ … no problems found | The latest run found no violations. |
| ⚠️ … nothing was checked | There are no rules: the policy file is empty or missing, and no limits are set in the workflow. |
| ⚠️ … results not verified | No violations were reported, but the pull request changes the workflow that runs the check. |
| ⚠️ … no results | The scan stopped before finishing, e.g. on a configuration error, or its report wasn't uploaded or couldn't be read. |

The table lists each path once, errors first, then largest first. The size
is that of the path's largest violating version. If the check fails, the
comment also says what it takes to pass.

Two notes can appear above the table:

- **This pull request changes the policy.** The results follow the pull
  request's version, so you can try out a policy before merging it.
- **This pull request changes the workflow that runs this check.** The
  results can't be verified, because the changed workflow could report
  anything.

The comment isn't updated while the pull request conflicts with its base
branch, since GitHub doesn't run the check then. It names the commit it was
made from.

## Exit codes

| Code | Meaning | Whose to fix |
|---|---|---|
| `0` | Scan completed; nothing fails the job. | — |
| `1` | Scan completed; a violation fails the job under `fail_on`. | The pull request's author |
| `2` | Configuration error: the policy file, the inputs, a policy file combined with quick-start inputs, or the workflow/checkout. No violations are reported. | Usually the repository's maintainers; see [Error messages](#error-messages) |
| `3` | Internal error: a bug in the action. | The action's maintainers |

A run that exits with 2 or 3 reports no violations. The policy file and the
inputs are checked before anything is scanned, so a broken setup fails right
away.

## Error messages

A configuration error prints `repo-size-guardian: error:` followed by one of
these messages, and adds it as an error annotation and a job summary. Unless
the pull request's author has to act, it also says to ask a maintainer.

| Message | Cause | Fix |
|---|---|---|
| `The checkout doesn't have the full history.` | `actions/checkout` fetched only the latest commits. | Set `fetch-depth: 0`. |
| `Git can't read a repository here.` | There is no checkout, or Git refuses to read it. | Add an `actions/checkout` step before this action, or read the Git error that follows. |
| `This workflow ran on the … event, which has no pull request.` | The workflow ran on another event. | Use `on: pull_request`, or set `base_ref` and `head_ref`. |
| `This workflow ran on the pull_request_target event, …` | That event checks out the base branch, so the pull request's commits are missing. | Use `on: pull_request`. |
| `No pull request to scan.` | The command ran outside GitHub Actions. | Set `--base-ref`. |
| `The commit to scan, …, isn't in this checkout.` | GitHub's merge ref for the pull request is out of date, often after a push that conflicts with the base branch. | The author resolves any conflicts and pushes again. |
| `The base commit, …, isn't in this checkout.` | The checkout has neither the base branch nor the commit it was at. | Fetch the base branch before this action. |
| `` `base_ref` is set to …, which isn't in this checkout. `` | `base_ref` (or `head_ref`) is wrong, or wasn't fetched. | Check the value. |
| `… and … have no commit in common.` | The history of the base branch was rewritten. | The author rebases the pull request onto it. |
| `Policy file … contains invalid YAML` | The policy file isn't valid YAML. An unquoted `size` value or glob gets an added hint to quote it. | Fix the syntax. |
| `Policy file … is invalid` | The policy breaks a [validation](policy.md#validation) rule. | Fix the key the message names. |
| `Policy file … isn't valid UTF-8` | The policy file is saved in another encoding. | Save it as UTF-8. |
| `Could not read policy file` | The file at `policy_path` can't be read. | Check its permissions. |
| `The policy file … can't be used together with these inputs` | A policy file exists and `disallow_extensions`, `max_text_size_kb` or `max_binary_size_kb` is also set. | Remove one or the other. |
| `` `fail_on` must be … ``, and the same for other inputs | The input has a value it doesn't accept. | See [Inputs](workflow.md#inputs). |
| `git command failed` | Git itself failed. | Read the Git error that follows. |

The comment action has its own messages, shown on its own workflow run:

| Message | Fix |
|---|---|
| `` The comment action only supports the `workflow_run` event. `` | Use `on: workflow_run`. |
| `GitHub answered 403 …`, `GitHub answered 404 …` | Give the workflow the permissions the message lists. |

## Internal errors

A crash inside the action prints a Python traceback, a line starting with
`repo-size-guardian v<version>: internal error`, and exits 3. This is a bug
in repo-size-guardian, not a problem with the pull request or with the
repository's setup; an annotation and a job summary say so too. Please
[open an issue](https://github.com/technic960183/repo-size-guardian/issues)
with the traceback and the version.

## Warnings

These print a warning annotation and don't change the exit code.

| Warning | Cause |
|---|---|
| `Nothing was checked` | There is no policy file, or it has no rules, and none of `disallow_extensions`, `max_text_size_kb` and `max_binary_size_kb` is set. |
| `` `mime_types` conditions match nothing `` | See [MIME types](policy.md#mime-types). |
| `Couldn't read the size of …` | A rule has a `size` condition and this file version's size couldn't be read from the checkout. See [Sizes](policy.md#sizes). |
| `` Rules with `transient: true` or `transient_version: true` match nothing `` | See [Transient files](policy.md#transient-files). |
