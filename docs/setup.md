# Finish the setup

Once you've added [the workflow from the README](../README.md#set-it-up), add
the pull request comment, test the setup on a large file, and make the check
required.

## 1. Add the pull request comment

Add a second workflow, `.github/workflows/repo-size-guardian-comment.yml`:

```yaml
name: Repo Size Guardian comment
on:
  workflow_run:
    workflows: [Repo Size Guardian]    # the first workflow's name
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

It takes effect once it's on your default branch.

## 2. Test it on a large file

Open a pull request that adds a file over your limits in one commit and
deletes it in the next. "Files changed" is empty, but the check fails, and
shortly afterwards a pull request comment lists the file:

> Binary file over the 200 KB limit. Deleted later, but an earlier commit
> still contains it.

With `scan_mode: diff`, don't delete the file, because only the final result
is checked.

If the check fails but no comment appears, see what the
[comment workflow needs](reference/workflow.md#pull-request-comment).

## 3. Make the check required

Until the check is required, a pull request that fails it can still be
merged. Use that time to see how your limits work on a few real pull requests.
Then require `repo-size-guardian` in a
[branch protection rule](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/managing-a-branch-protection-rule#creating-a-branch-protection-rule)
or a [ruleset](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets#require-status-checks-to-pass-before-merging).

From then on, a pull request can't be merged until the check has run on it. If
one was last updated before you added the workflow, push to it, or close and
reopen it, to run the check.

## Next

- [Policy guide](policy-guide.md): make exceptions, warn instead of failing,
  and tell authors what to do instead.
- [Results reference](reference/results.md): what each result and error means.
