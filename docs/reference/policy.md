# Policy reference

Everything that goes in the policy file, and how files are matched against it.

The policy file is YAML, read from the `policy_path` input
(default `.github/repo-size-guardian.yml`). It's optional: without it, the
`disallow_extensions`, `max_text_size_kb` and `max_binary_size_kb` inputs
apply instead, each acting as one rule (see the
[workflow reference](workflow.md#inputs)). A policy file and those inputs
can't be combined.

The top level is a mapping with one key, `rules`: an ordered list of rules.
An empty file, or a `rules` key with nothing in it, is valid and means no
rules.

## Rule keys

| Key | Type | Default | Description |
|---|---|---|---|
| `id` | string | none | Name shown in reports. Must be unique. Without an `id`, the rule is named `rules[N]` (0-based). |
| `description` | string | none | Shown in the report in place of `Matches the rule '<name>'`. If the rule has a `size` condition, the limit is added, e.g. `(over 2 MB)`. |
| `match` | mapping | required | At least one condition from [Match conditions](#match-conditions). |
| `action` | `warn`, `error` or `stop` | `error` | What a match does. See [How rules are applied](#how-rules-are-applied). |

## Match conditions

| Key | Type | Holds when |
|---|---|---|
| `globs` | list of globs | the path matches any glob, unless a later `!` glob excludes it. See [Globs](#globs). |
| `extensions` | list of strings | the extension matches any entry. See [Extensions](#extensions). |
| `mime_types` | list of strings | the MIME type matches any entry. See [MIME types](#mime-types). |
| `binary` | boolean | `true`: the file is binary. `false`: the file is text, or its type couldn't be determined. |
| `size` | string | the size satisfies the condition. See [Sizes](#sizes). |
| `transient` | boolean | see [Transient files](#transient-files). |
| `transient_version` | boolean | see [Transient files](#transient-files). |

A rule matches a file when every condition set in its `match` holds. Within
a list, one matching entry is enough. `match` must set at least one
condition, and a list can't be empty.

## How rules are applied

Rules run top to bottom against every file version a pull request
introduces.

| A matching rule with action | Does |
|---|---|
| `warn` or `error` | Records a violation at that severity; checking continues to the next rule. |
| `stop` | Ends checking for this file version. Violations already recorded stay. |

A file version with at least one violation becomes one row in the report,
listing every rule it matched, at the highest severity among them (`error`
above `warn`). See the [results reference](results.md) for the report format.

## Sizes

- A `size` condition is one quoted string: an operator (`>`, `>=`, `<`,
  `<=`), a number, and a unit (`B`, `KB`, `MB`, `GB`), e.g. `">500KB"` or
  `"<=6 mb"`.
- 1 KB = 1024 B, 1 MB = 1024 KB, 1 GB = 1024 MB, here and in the reports.
- Units are case-insensitive, and spaces and decimals are allowed, e.g.
  `">1.5 MB"`.
- Quote the value. An unquoted `>500KB` is invalid YAML.
- A file version whose size can't be read, e.g. because the checkout is
  incomplete, never matches a `size` condition. The run prints a warning
  naming the file.
- A file tracked by Git LFS is checked at the size of its pointer file.

## Text or binary

A file's kind comes from its content, not its name.

- With the `file` command: MIME types `text/*`, `application/json`,
  `application/xml`, `application/javascript` and empty files are text.
  Everything else is binary, including SVG (`image/svg+xml`). Run
  `file --mime <path>` to see a file's MIME type.
- Without it: a file containing a null byte, or mostly characters other
  than printable ASCII, is binary.
- A file whose kind can't be determined counts as text.

## Globs

Each list of globs is read like a `.gitignore` file. Matching is
case-sensitive.

- A pattern with a `/` at the start or in the middle matches from the
  repository root. Any other pattern matches at any depth.
- A pattern that matches a folder also matches everything in it.
- In YAML, put a pattern that starts with `*`, `!` or `#` in quotes. Use
  single quotes if it contains a backslash.

| Syntax | Matches |
|---|---|
| `*` | Any characters within one path segment (never `/`). |
| `**` | As a whole segment: zero or more segments. |
| `?` | One character, never `/`. |
| `[abc]`, `[0-9]` | One character from the set or range. |
| `[!abc]` | One character not in the set. |
| `dir/` | Everything in the folder `dir`, but not a file named `dir`. |
| `/pattern` | `pattern`, from the repository root only. |
| `!pattern` | Nothing. Excludes paths that an earlier pattern in the same list matched. For a folder, use `!dir/**`. |
| `#comment` | Nothing. The pattern is a comment. |
| `\#`, `\!`, `\*` | The character itself. |

| Pattern | Path | Match |
|---|---|:---:|
| `*.md` | `README.md`, `docs/a.md` | Yes |
| `README.md` | `docs/README.md` | Yes |
| `/*.md` | `a.md` | Yes |
| `/*.md` | `docs/a.md` | No |
| `node_modules` | `node_modules/x.js`, `a/node_modules/x.js` | Yes |
| `build/` | `build/x`, `a/build/x` | Yes |
| `docs/**` | `docs/a.txt`, `docs/x/y/a.txt` | Yes |
| `docs/**` | `x/docs/a.txt` | No |
| `foo/*.txt` | `foo/bar.txt` | Yes |
| `foo/*.txt` | `foo/baz/bar.txt` | No |
| `a/**/b` | `a/b`, `a/x/b`, `a/x/y/b` | Yes |
| `a/**/b` | `x/a/b` | No |
| `"*.log"`, `"!keep.log"` | `a.log` | Yes |
| `"*.log"`, `"!keep.log"` | `keep.log`, `x/keep.log` | No |

## Extensions

- The extension is the text after the last `.` in the file name:
  `archive.tar.gz` has the extension `gz`.
- Matching is case-insensitive, and a leading `.` is optional: `ipynb`,
  `.ipynb` and `IPYNB` are the same.
- Files with no `.` in the name, or only one at the start, such as
  `.gitignore`, have no extension.
- To match a multi-part extension, use a glob such as `*.tar.gz`.

## MIME types

- MIME types come from the `file --mime` command. GitHub-hosted runners have
  it installed.
- Matching is case-insensitive. `application/*` matches every `application`
  subtype. Anything else is an exact match.
- Without the `file` command, no file has a MIME type, so `mime_types`
  entries match nothing. The run prints a warning when the policy uses them.

## Transient files

`transient` and `transient_version` find files, or versions of a file, that
exist only in the middle of a pull request.

- `transient`: `true` when the file's path exists at neither the commit the
  pull request branched from, nor its head. A file added in one commit and
  deleted in a later one is transient.
- `transient_version`: `true` when this exact version — this path with this
  content — exists at neither end. If a pull request changes a file several
  times, every version except the last is a transient version. `transient`
  implies `transient_version`.
- Pair `transient_version` with a `size` condition. On its own it matches
  every intermediate edit to a file.

Both need `scan_mode: history`; see [Scan modes](workflow.md#scan-modes). In
`diff` mode they're always `false`: a rule that requires `true` matches
nothing, and the run prints a warning.

You don't need these keys to catch a file that a later commit deletes or
changes. In `history` mode, rules apply to every version, and the report
[says so](results.md#job-log) if a version was deleted or changed later.

## Validation

The whole file is checked before scanning. Any of these stops the run with
[exit code 2](results.md#exit-codes) and a message naming the problem:

- Invalid YAML, e.g. because a `size` value, or a glob starting with `*` or
  `!`, isn't in quotes.
- A top level that isn't a mapping.
- An unknown key, at any level.
- A value of the wrong type, e.g. a string where a list is expected.
- A rule's `match` missing, or with no condition set.
- An empty list in `match`, such as `globs: []`.
- A `size` value that isn't one operator, number and unit in a quoted
  string, e.g. `` `rules[2].match.size` must be one condition such as
  ">500KB" or "<=6MB", got '500' ``.
- Two rules with the same `id`.
- An `action` other than `warn`, `error` or `stop`.

A key with no value counts as left out, except `action`, where it's an error.
