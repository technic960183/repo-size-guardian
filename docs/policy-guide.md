# Policy guide

A policy file describes what your repository allows: an ordered list of
`rules` in `.github/repo-size-guardian.yml`. This guide builds one step by
step, a few rules at a time.

## 1. Move from the inputs

Create `.github/repo-size-guardian.yml`:

```yaml
rules:
  - id: max_text_size_kb
    match: { binary: false, size: ">1000KB" }
  - id: max_binary_size_kb
    match: { binary: true, size: ">200KB" }
```

These are the limits the `max_text_size_kb: 1000` and
`max_binary_size_kb: 200` inputs set, written out as rules. Remove the
inputs from the workflow: a policy file and the inputs can't be used
together.

You can try a policy in a pull request before you merge it: the check uses
that pull request's version.

A `size` condition is one quoted string: an operator (`>`, `>=`, `<`,
`<=`), a number, and a unit (`B`, `KB`, `MB`, `GB`).

## 2. Ban file types

Add to the end of the list:

```yaml
  - id: no-executables
    match: { extensions: [exe, dll, zip] }
```

A rule without a `size` condition matches at any size. Its `action`
defaults to `error`.

## 3. Make an exception

Add to the top of the list:

```yaml
  - id: allow-baseline
    match: { globs: ["data/reference/baseline.zip"] }
    action: stop
```

Rules run top to bottom, and `stop` ends checking for a matching file. This
one `.zip` never reaches `no-executables`. A `stop` rule below
`no-executables` would be too late: the file would already have failed.

## 4. Skip folders

Add below `allow-baseline`:

```yaml
  - id: skip-vendor
    match: { globs: ["vendor/**", "*.min.js"] }
    action: stop
```

Nothing under `vendor/`, and no file ending in `.min.js`, reaches the rules
below. See [Globs](reference/policy.md#globs) for the full pattern syntax.

## 5. Warn instead of blocking

Add below `skip-vendor`:

```yaml
  - id: large-csv
    description: CSV files belong in the data bucket
    match: { globs: ["data/**/*.csv"], size: ">2MB" }
    action: warn
  - id: csv-handled
    match: { globs: ["data/**/*.csv"] }
    action: stop
```

`action: warn` reports a file without failing the check, unless the
workflow sets `fail_on: any`. A `warn` or `error` rule doesn't end checking,
so a big CSV would also fail `max_text_size_kb`. `csv-handled` ends checking
for every CSV under `data/`, so those files only ever get a warning.

`description` replaces the default reason, `Matches the rule 'large-csv'`,
in every report. Use it to tell the author where such a file belongs in your
repository.

## 6. Be stricter with files that are gone by the end

Add to the end of the list:

```yaml
  - id: left-in-history
    match: { transient_version: true, size: ">200KB" }
    action: warn
```

The rules above already check every commit, so a file over their limits fails
even if a later commit deletes it. This rule adds a lower limit for versions
of a file that only the history keeps. A 300 KB log is under the 1000 KB text
limit, so on its own it passes. If a later commit deletes it or shrinks it to
1 KB, nobody needs the 300 KB version anymore, and the rule warns about it.

`transient_version` matches a version of a file that is neither in the commit
the pull request branched from nor in its last commit. `transient` is
narrower: it matches only files that the pull request itself adds and then
deletes. Always pair `transient_version` with a `size` condition: on its own
it matches every intermediate edit.

Both need `scan_mode: history`, the default. In `diff` mode only the final
result is scanned, so there is nothing for them to match.

## 7. The whole policy

```yaml
rules:
  - id: allow-baseline
    match: { globs: ["data/reference/baseline.zip"] }
    action: stop

  - id: skip-vendor
    match: { globs: ["vendor/**", "*.min.js"] }
    action: stop

  - id: large-csv
    description: CSV files belong in the data bucket
    match: { globs: ["data/**/*.csv"], size: ">2MB" }
    action: warn

  - id: csv-handled
    match: { globs: ["data/**/*.csv"] }
    action: stop

  - id: max_text_size_kb
    match: { binary: false, size: ">1000KB" }

  - id: max_binary_size_kb
    match: { binary: true, size: ">200KB" }

  - id: no-executables
    match: { extensions: [exe, dll, zip] }

  - id: left-in-history
    match: { transient_version: true, size: ">200KB" }
    action: warn
```

A file can match several rules before a `stop`. The report lists every
rule it matched, at the highest severity among them. See
[How rules are applied](reference/policy.md#how-rules-are-applied).

## Next

- [Policy reference](reference/policy.md): every key, and exactly how files
  are matched.
- [Workflow reference](reference/workflow.md): every input, including
  `fail_on`.
