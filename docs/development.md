# Development

How to set up, test, run and release repo-size-guardian. You need Git and
Python 3.8 or higher.

## Set up

```bash
git clone https://github.com/technic960183/repo-size-guardian.git
cd repo-size-guardian
pip install -e .
```

## Run the tests

```bash
python -m unittest discover tests
```

The tests use the standard library's `unittest`. Those that touch Git run
against real temporary repositories; see `tests/test_base.py`.

## Run a scan locally

On GitHub, the commits to compare come from the `pull_request` event, and the
runner provides the files for the job summary and the step outputs. Locally,
pass `--base-ref`, and set the two file variables if you want to see those
outputs.

This creates a throwaway repository with a pull request that adds an
oversized file, then scans it:

```bash
mkdir -p /tmp/rsg-demo && cd /tmp/rsg-demo
git init -q -b main
git config user.email "dev@example.com"
git config user.name "Dev"
echo "# demo" > README.md
git add README.md && git commit -q -m "Initial commit"

git checkout -q -b pr
python -c "print('x' * 2000)" > big_notes.txt
git add big_notes.txt && git commit -q -m "Add oversized notes file"

export GITHUB_STEP_SUMMARY=$(mktemp)
export GITHUB_OUTPUT=$(mktemp)

python -m repo_size_guardian --base-ref main --head-ref pr --max-text-size-kb 1
```

It prints the report and an annotation, and exits with code 1 (see
[Exit codes](reference/results.md#exit-codes)):

```
Repo Size Guardian scan report
================================
Commits scanned: 1  |  File changes: 1

  ERROR  d2ae97a  big_notes.txt  (2.0 KB)  Text file over the 1 KB limit  [rule: max_text_size_kb]

1 violation in 1 file (1 error)
::error file=big_notes.txt::Text file over the 1 KB limit. File size: 2.0 KB.
```

The job summary and the step outputs are in the two temporary files:

```bash
cat "$GITHUB_STEP_SUMMARY" "$GITHUB_OUTPUT"
```

Clean up:

```bash
unset GITHUB_STEP_SUMMARY GITHUB_OUTPUT
rm -rf /tmp/rsg-demo
```

## Release a version

1. In a pull request, set the new version in `setup.py` and
   `repo_size_guardian/__init__.py`. A change that would break an existing
   workflow or policy needs a new major version.
2. Once it's merged, create a GitHub release from `main`, with a new tag such
   as `v1.2.3`.
3. Move the major version's tag to it, so that workflows using `@v1` get the
   release:

   ```bash
   git fetch origin tag v1.2.3
   git tag -f v1 v1.2.3
   git push -f origin v1
   ```

## Project structure

| Path | Contains |
|---|---|
| `action.yml` | The action that scans |
| `comment/action.yml` | The action that comments on a pull request |
| `repo_size_guardian/` | The Python package behind both |
| `tests/` | The tests, mostly one file per module |
| `tools/readme_image.py` | Draws the README's image |
| `docs/` | Documentation; read `docs/WRITING.md` before editing |
| `.github/workflows/ci.yml` | Tests, formatting, and a self-test that runs the action |
