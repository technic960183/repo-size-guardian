# Policy guide

A policy file, `.github/repo-size-guardian.yml`, describes what your
repository allows, as a list of `rules`. Each new version of a file in a pull
request is checked against the list from top to bottom. If it matches a rule,
the check fails, unless that rule says otherwise.

This guide starts with limits, then adds exceptions above them. Each step
leaves you with a working policy, so you can stop at any of them. To see where
it ends up, look at [the whole policy](#the-whole-policy).

## 1. Move from the inputs

Create `.github/repo-size-guardian.yml`:

```yaml
rules:
  # Limits
  - id: disallow_extensions
    match: { extensions: [exe, dll, zip] }
  - id: max_text_size_kb
    match: { binary: false, size: ">1000KB" }
  - id: max_binary_size_kb
    match: { binary: true, size: ">200KB" }
```

These are the limits that the three inputs in the README's workflow set,
written as rules. Change them to your own, then remove the inputs from the
workflow: a policy file and the inputs can't be used together.

`match` says which files a rule is about. The first rule matches files with
any of the three extensions, whatever their size. The other two each have two
conditions, and a file must meet both: the second rule matches files that are
text (`binary: false`) and over 1000 KB.

A `size` condition is one quoted string: an operator (`>`, `>=`, `<`, `<=`),
a number, and a unit (`B`, `KB`, `MB`, `GB`).

The `id` is a name you choose. Reports use it to say why a file is listed:
`Matches the rule 'max_text_size_kb' (over 1000 KB)`.

You can try a policy in a pull request before you merge it: the check uses
that pull request's version.

## 2. Make an exception

To allow one particular `.zip`, add an `# Exceptions` section above the
limits. The whole file is now:

```yaml
rules:
  # Exceptions
  - id: allow-baseline
    match: { globs: ["data/reference/baseline.zip"] }
    action: stop

  # Limits
  - id: disallow_extensions
    match: { extensions: [exe, dll, zip] }
  - id: max_text_size_kb
    match: { binary: false, size: ">1000KB" }
  - id: max_binary_size_kb
    match: { binary: true, size: ">200KB" }
```

`action` says what happens to a file that matches. The limits don't set it, so
they use the default, `error`, which fails the check. With `stop`, the file
skips every rule below, so `baseline.zip` never reaches the limits.

That's why exceptions go first. Below the limits, `stop` would be too late: the
file would already have failed.

## 3. Skip folders

Add to the end of `# Exceptions`, after `allow-baseline`:

```yaml
  - id: skip-vendor
    match: { globs: ["vendor/**", "*.min.js"] }
    action: stop
```

`globs` are path patterns, read like the ones in a `.gitignore` file. These
two skip everything in the top-level `vendor/` folder, and every file ending
in `.min.js` in any folder. See [Globs](reference/policy.md#globs) for the
full syntax.

## 4. Warn instead of blocking

Suppose that CSV files under `data/` may be any size, but you want a warning
about large ones. Add to the end of `# Exceptions`, after `skip-vendor`:

```yaml
  - id: large-csv
    description: CSV files belong in the data bucket
    match: { globs: ["data/**/*.csv"], size: ">2MB" }
    action: warn
  - id: csv-handled
    match: { globs: ["data/**/*.csv"] }
    action: stop
```

`action: warn` reports the file without failing the check, unless the workflow
sets [`fail_on: any`](reference/workflow.md#inputs). Unlike `stop`, it lets
the file continue down the list, where a large CSV would still fail
`max_text_size_kb`. `csv-handled` prevents that: every CSV under `data/` stops
there, with or without a warning.

`description` replaces `Matches the rule 'large-csv'` in reports. Use it to
tell the author what to do instead.

## 5. Be stricter with files that are gone by the end

This step is for `scan_mode: history`, the default. With `scan_mode: diff`,
only the final result is checked, so skip it.

Add to the end of `# Limits`, after `max_binary_size_kb`:

```yaml
  - id: left-in-history
    match: { transient_version: true, size: ">200KB" }
    action: warn
```

The limits already apply to every commit, so a file over them fails even if a
later commit deletes it. This rule warns about smaller files too, when only
the history keeps them. A 300 KB log is under the 1000 KB text limit, so on
its own it passes. If a later commit in the pull request deletes it or shrinks
it to 1 KB, merging would keep a 300 KB version that nobody needs, and the
rule warns about it.

`transient_version: true` matches those versions: the ones that are neither in
the commit the pull request branched from nor in its last commit. Always pair
it with a `size` condition, because on its own it matches every intermediate
edit.

## The whole policy

```yaml
rules:
  # Exceptions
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

  # Limits
  - id: disallow_extensions
    match: { extensions: [exe, dll, zip] }
  - id: max_text_size_kb
    match: { binary: false, size: ">1000KB" }
  - id: max_binary_size_kb
    match: { binary: true, size: ">200KB" }
  - id: left-in-history
    match: { transient_version: true, size: ">200KB" }
    action: warn
```

When you add a rule of your own, put it under `# Limits` if it restricts
files, and under `# Exceptions` if it treats some files differently from the
limits.

## Next

- [Policy reference](reference/policy.md): every key, and exactly how files
  are matched.
- [Workflow reference](reference/workflow.md): every input, including
  `fail_on`.
