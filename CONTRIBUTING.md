# Contributing to repo-size-guardian

Thanks for considering a contribution. See
[docs/development.md](docs/development.md) to set up, run the tests, and run
a scan on your own machine.

## Reporting a bug

[Open an issue](https://github.com/technic960183/repo-size-guardian/issues)
with:

- The version: the `@<ref>` in your workflow, or the output of
  `python -m repo_size_guardian --version`.
- Your policy file, if you use one, and the action's inputs.
- What you expected, and what happened.

If the action stopped with an error, the
[exit code](docs/reference/results.md#exit-codes) in the log tells you why.
Code 2 is a configuration problem, and the message says what to fix. Code 3
is always a bug: please include the full traceback.

## Making a change

- Python 3.8 is the minimum supported version. Don't use newer syntax, and
  don't change `python_requires`.
- Add tests for new behavior.
- Don't weaken or delete a test to make a change pass. If its expectation
  really has to change, explain why in the pull request.
- Keep a pull request to one change.
- Before you edit the docs, read [docs/WRITING.md](docs/WRITING.md).

## Formatting

CI fails on any formatting difference. Run the formatters before you commit,
in the same versions as CI, since other versions can format differently:

```bash
pip install autopep8==2.3.2 pycodestyle==2.14.0 isort==5.13.2

python -m isort repo_size_guardian tests tools setup.py
python -m autopep8 --in-place --recursive repo_size_guardian tests tools setup.py
```
