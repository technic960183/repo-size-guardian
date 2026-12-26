"""
Main entry point for repo-size-guardian.

Wires the pipeline: validate the inputs and load/validate the policy (or
build the quick-start rules) before touching git at all; resolve the PR's
base/head refs, compute the merge-base, enumerate the blobs the PR introduces
(either by walking every commit, or as a single net diff),
augment them with size and type metadata, evaluate them against the rules,
and report the results (console log, GitHub annotations, job summary, step
outputs).
"""

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import traceback
from typing import Any, Callable, Dict, List, Optional, Tuple

import yaml

from . import __version__
from .evaluator import EvaluationConfig, evaluate_blobs, has_failing_violations
from .formatting import format_number
from .git_utils import get_diff_files_between, get_merge_base, git_cat_file_exists, list_commits
from .load_branch import enumerate_changed_blobs
from .models import Blob
from .report_file import build_report, write_report
from .reporting import (
    ReportConfig,
    ScanStats,
    append_to_file,
    emit_error_annotation,
    emit_warning,
    report,
)
from .rule_engine import Policy, PolicyError, Rule, load_policy
from .size_resolver import augment_blob_objects_with_sizes
from .transience import augment_blob_objects_with_transience
from .type_detector import augment_blob_objects_with_types

#: Accepted spellings for CLI/action boolean inputs, which arrive as strings
#: from the composite action (e.g. "true"/"false"), not real booleans.
_TRUE_STRINGS = frozenset({'true', '1', 'yes'})
_FALSE_STRINGS = frozenset({'false', '0', 'no'})

#: Exit code for a clean run (no failing violations).
EXIT_OK = 0
#: Exit code for a run with violations that fail the job under fail_on.
EXIT_VIOLATIONS = 1
#: Exit code for a configuration/usage error (bad policy, shallow clone,
#: unresolvable ref, invalid input, a policy file combined with quick-start
#: inputs). This is the repository's own setup to fix, not this tool's.
EXIT_CONFIG_ERROR = 2
#: Exit code for an unexpected crash: a bug in repo-size-guardian itself,
#: never a verdict on the pull request.
EXIT_INTERNAL_ERROR = 3

#: The quick-start inputs, in the order they act as rules (see
#: `_quick_start_rule_dict`) and the order their names are listed in the
#: policy/inputs conflict message.
_QUICK_START_INPUT_NAMES = ('disallow_extensions', 'max_text_size_kb', 'max_binary_size_kb')

_EXTENSION_LIST_SPLIT_RE = re.compile(r'[\s,]+')


class ConfigError(Exception):
    """
    Raised for a usage/configuration problem that should exit with code 2.

    Attributes:
        blame_setup: Whether to add that a maintainer has to fix the setup.
            False when the message already tells the pull request's author
            what to do.
    """

    def __init__(self, message: str, blame_setup: bool = True):
        super().__init__(message)
        self.blame_setup = blame_setup


# ---------------------------------------------------------------------------
# Input values. These are argparse `type` functions that raise ConfigError
# instead of ValueError, so that a bad value gets the same annotation and job
# summary as any other configuration error rather than a `usage:` block that
# is only in the log. Messages name the action input, not the CLI option.
# ---------------------------------------------------------------------------

def _choice(name: str, *choices: str) -> Callable[[str], str]:
    """Build the parser for an input that accepts one of `choices`."""
    def parse(value: str) -> str:
        if value not in choices:
            accepted = ' or '.join(f'`{choice}`' for choice in choices)
            raise ConfigError(f"`{name}` must be {accepted}, got {value!r}")
        return value
    return parse


def _boolean(name: str) -> Callable[[str], bool]:
    """
    Build the parser for a boolean input.

    Action inputs arrive as the literal strings "true"/"false" (composite
    actions have no real boolean type), so relying on Python truthiness of a
    non-empty string would make "false" mean True. This accepts
    true/false/1/0/yes/no, case-insensitively.
    """
    def parse(value: str) -> bool:
        normalized = value.strip().lower()
        if normalized in _TRUE_STRINGS:
            return True
        if normalized in _FALSE_STRINGS:
            return False
        raise ConfigError(f"`{name}` must be `true` or `false`, got {value!r}")
    return parse


def _size_limit(name: str) -> Callable[[str], float]:
    """
    Build the parser for a size limit in KB.

    A negative limit would make every single file a violation, so it is
    rejected along with anything that isn't a finite number.
    """
    def parse(value: str) -> float:
        try:
            number = float(value)
        except ValueError:
            number = math.nan
        if not math.isfinite(number):
            raise ConfigError(f"`{name}` must be a number, got {value!r}")
        if number < 0:
            raise ConfigError(f"`{name}` must be 0 or more, got {value.strip()}")
        return number
    return parse


def _annotation_limit(value: str) -> int:
    """
    Parse `max_annotations`.

    A negative number would be read as "unlimited" (the check is
    `limit > 0`), so it is rejected.
    """
    try:
        number = int(value)
    except ValueError as exc:
        raise ConfigError(f"`max_annotations` must be a whole number, got {value!r}") from exc
    if number < 0:
        raise ConfigError(f"`max_annotations` must be 0 or more, got {number}")
    return number


def _extension_list(value: str) -> List[str]:
    """
    Split a `disallow_extensions` value into individual extensions.

    A value with no extension in it would build a rule with an empty
    `match.extensions` list, which imposes NO condition (see
    `rule_engine.Rule`) and so would disallow every single file instead of
    none. An empty string means the input is not set.

    Args:
        value: Extensions separated by commas and/or whitespace, e.g.
            `"exe, dll, zip"`. Leading dots are optional and matching is
            case-insensitive (see `rule_engine.matches_extension`).

    Returns:
        The individual extension strings, in the order given, with empty
        entries (from leading/trailing/doubled separators) dropped.

    Raises:
        ConfigError: If a non-empty value contains no extension.
    """
    extensions = [part for part in _EXTENSION_LIST_SPLIT_RE.split(value) if part]
    if value and not extensions:
        raise ConfigError(f"`disallow_extensions` must list at least one extension, got {value!r}")
    return extensions


def _build_arg_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="repo-size-guardian: GitHub Action for PR History File & Size Policy"
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"repo-size-guardian {__version__}"
    )
    parser.add_argument(
        "--max-text-size-kb",
        type=_size_limit('max_text_size_kb'),
        default=None,
        help="Maximum size for text files in KB (unlimited if not specified)"
    )
    parser.add_argument(
        "--max-binary-size-kb",
        type=_size_limit('max_binary_size_kb'),
        default=None,
        help="Maximum size for binary files in KB (unlimited if not specified)"
    )
    parser.add_argument(
        "--disallow-extensions",
        type=_extension_list,
        default=None,
        help="Extensions to disallow, separated by commas and/or whitespace, "
             "e.g. \"exe, dll, zip\" (leading dots optional)"
    )
    parser.add_argument(
        "--policy-path",
        default=".github/repo-size-guardian.yml",
        help="Path to policy configuration file"
    )
    parser.add_argument(
        "--fail-on",
        type=_choice('fail_on', 'error', 'any'),
        metavar="{error,any}",
        default="error",
        help="Which violations fail the job: error (errors only) or any (any violation)"
    )
    parser.add_argument(
        "--scan-mode",
        type=_choice('scan_mode', 'history', 'diff'),
        metavar="{history,diff}",
        default="history",
        help="Scan mode"
    )
    parser.add_argument(
        "--dedupe-blobs",
        type=_boolean('dedupe_blobs'),
        default="true",
        help="Deduplicate blob evaluation (true/false)"
    )
    parser.add_argument(
        "--annotate-pr",
        type=_boolean('annotate_pr'),
        default="true",
        help="Add PR annotations for violations (true/false)"
    )
    parser.add_argument(
        "--upload-report",
        type=_boolean('upload_report'),
        default="true",
        help="Write the report that the comment action reads (true/false); "
             "the action uploads it as an artifact"
    )
    parser.add_argument(
        "--base-ref",
        default=None,
        help="Explicit base ref/SHA to diff from (overrides auto-detection)"
    )
    parser.add_argument(
        "--head-ref",
        default=None,
        help="Explicit head ref/SHA to diff to (overrides auto-detection)"
    )
    parser.add_argument(
        "--max-annotations",
        type=_annotation_limit,
        default=10,
        help="Maximum number of GitHub annotations to emit (0 = unlimited). "
             "GitHub itself caps annotations to 10 warnings + 10 errors + "
             "10 notices per step regardless of this setting; the job log "
             "always lists every violation."
    )
    return parser


# ---------------------------------------------------------------------------
# Ref resolution
# ---------------------------------------------------------------------------

def _read_event_pull_request(event_path: Optional[str]) -> Optional[Dict[str, Any]]:
    """
    Read the `pull_request` object from the `$GITHUB_EVENT_PATH` JSON file.

    A `pull_request` event's payload carries `pull_request.base.sha` and
    `pull_request.head.sha`, which are what `actions/checkout` actually put
    in the working tree for that event (it checks out the *merge* commit as
    `HEAD`, so `HEAD` itself is not a usable head ref for a pull_request
    event). A missing env var, missing/unreadable file, malformed JSON, or a
    payload without a `pull_request` object are all treated the same way:
    there is nothing usable here, so the caller falls through to its next
    resolution option instead of failing.

    Args:
        event_path: Value of `$GITHUB_EVENT_PATH`, or None/empty.

    Returns:
        The `pull_request` mapping, or None if unavailable/malformed.
    """
    if not event_path:
        return None
    try:
        with open(event_path, 'r', encoding='utf-8') as event_file:
            data = json.load(event_file)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    pull_request = data.get('pull_request')
    if not isinstance(pull_request, dict):
        return None
    return pull_request


def _event_sha(pull_request: Optional[Dict[str, Any]], side: str) -> Optional[str]:
    """Extract `pull_request.<side>.sha`, tolerating a malformed shape."""
    if pull_request is None:
        return None
    side_obj = pull_request.get(side)
    if not isinstance(side_obj, dict):
        return None
    sha = side_obj.get('sha')
    return sha if isinstance(sha, str) and sha else None


def resolve_refs(args: argparse.Namespace) -> Tuple[str, str]:
    """
    Resolve the base and head refs to diff, independently, in priority order.

    For each of base/head, the resolution order is:
      1. The explicit `--base-ref`/`--head-ref` CLI argument.
      2. For base only, `origin/$GITHUB_BASE_REF`, if this checkout has it.
      3. `$GITHUB_EVENT_PATH`'s `pull_request.base.sha` / `pull_request.head.sha`.
      4. A fixed fallback: `origin/$GITHUB_BASE_REF` for base, `HEAD` for head.

    `pull_request.base.sha` is a snapshot that can lag behind the base
    branch. If the PR has merged a newer base branch, scanning from the
    snapshot would count the commits in between as the PR's own, so the
    branch itself is preferred.

    On a `pull_request` event, `actions/checkout` checks out the *merge*
    commit as `HEAD`, not the PR's head commit -- using the event payload
    SHAs (rather than `HEAD`) is what makes the base/head resolution correct
    for that event. A missing or malformed event file simply falls through
    to the next option rather than raising.

    Args:
        args: Parsed CLI arguments (uses `base_ref`, `head_ref`).

    Returns:
        A `(base_ref, head_ref)` tuple, each a ref name or a SHA.

    Raises:
        ConfigError: If no base ref can be resolved from any source.
    """
    pull_request = _read_event_pull_request(os.environ.get('GITHUB_EVENT_PATH'))

    base_ref = args.base_ref
    if not base_ref:
        github_base_ref = os.environ.get('GITHUB_BASE_REF')
        base_branch = f'origin/{github_base_ref}' if github_base_ref else None
        if base_branch and git_cat_file_exists(base_branch):
            base_ref = base_branch
        else:
            base_ref = _event_sha(pull_request, 'base') or base_branch
    if not base_ref:
        raise ConfigError(_no_base_ref_message())

    head_ref = args.head_ref or _event_sha(pull_request, 'head') or 'HEAD'

    return base_ref, head_ref


def _no_base_ref_message() -> str:
    """
    Build the error for when no base ref could be resolved from any source.

    The most common way to hit this is wiring the workflow to `on: push`
    instead of `on: pull_request`, so the message names the event. Without
    one, this isn't a GitHub Actions run: every event with a pull request
    has a payload to resolve the refs from.

    Returns:
        The `ConfigError` message.
    """
    event_name = os.environ.get('GITHUB_EVENT_NAME')
    if event_name and event_name != 'pull_request':
        return (
            f"This workflow ran on the {event_name} event, which has no pull "
            "request. Use `on: pull_request`, or set the `base_ref` and "
            "`head_ref` inputs."
        )
    return (
        "No pull request to scan. When running outside GitHub Actions, set "
        "`--base-ref`."
    )


def _resolve_sha(ref: str) -> str:
    """
    Resolve `ref` (a ref name or SHA) to a full commit SHA.

    Args:
        ref: Any git commit-ish.

    Returns:
        The full 40-character commit SHA.

    Raises:
        ConfigError: If `ref` cannot be resolved.
    """
    try:
        result = subprocess.run(
            ['git', 'rev-parse', '--verify', f'{ref}^{{commit}}'],
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        raise ConfigError(f"Could not resolve ref `{ref}`: {exc.stderr.strip()}") from exc
    return result.stdout.strip()


def _missing_object_error(ref: str, side: str, is_input: bool) -> Optional[ConfigError]:
    """
    Build the error for a ref that names no object in this checkout.

    `git merge-base` fails identically (non-zero exit, often with no stderr
    at all) whether the two commits share no common ancestor, or one side
    isn't in this checkout. The second has its own causes:

    - The ref is an input, and the input is wrong.
    - The head is `pull_request.head.sha`, but `refs/pull/N/merge`, which
      `actions/checkout` fetches, no longer points at it. This typically
      happens after a push that conflicts with the base branch, at which
      point GitHub stops updating that ref. It is up to the pull request's
      author to resolve, not a problem with the setup.
    - The base branch wasn't fetched, and the event's older base commit
      isn't there either.

    Args:
        ref: The base or head ref/SHA that was passed to `git merge-base`.
        side: `'head'` or `'base'`.
        is_input: Whether `ref` comes from the `base_ref`/`head_ref` input.

    Returns:
        The error, or None if `ref` does exist.
    """
    if git_cat_file_exists(ref):
        return None
    if is_input:
        return ConfigError(
            f"`{side}_ref` is set to `{ref}`, which isn't in this checkout. Check the value.")
    if side == 'head' and os.environ.get('GITHUB_EVENT_NAME') == 'pull_request_target':
        return ConfigError(
            "This workflow ran on the pull_request_target event, which checks out "
            "the base branch instead of the pull request. Use `on: pull_request`.")
    if side == 'head':
        return ConfigError(
            f"The commit to scan, `{ref}`, isn't in this checkout. Resolve any "
            "conflicts with the base branch, then push to the pull request again.",
            blame_setup=False)
    return ConfigError(
        f"The base commit, `{ref}`, isn't in this checkout. Fetch the base "
        "branch before this step.")


def _merge_base_or_config_error(base_ref: str, head_ref: str, base_is_input: bool = False,
                                head_is_input: bool = False) -> str:
    """
    Compute the merge-base of two refs, or raise an actionable ConfigError.

    `git merge-base` exits non-zero with *no output at all* when the two
    commits share no common ancestor. Letting that surface as a bare
    `CalledProcessError` would tell the user nothing about what to do.

    Args:
        base_ref: Base ref (older side).
        head_ref: Head ref (newer side).
        base_is_input: Whether `base_ref` comes from the input of that name.
        head_is_input: Whether `head_ref` comes from the input of that name.

    Returns:
        The merge-base commit SHA.

    Raises:
        ConfigError: If the two refs have no merge base, or if either ref
            cannot be resolved.
    """
    try:
        return get_merge_base(base_ref, head_ref)
    except subprocess.CalledProcessError as exc:
        missing = (_missing_object_error(head_ref, 'head', head_is_input)
                   or _missing_object_error(base_ref, 'base', base_is_input))
        if missing:
            raise missing from exc
        detail = (exc.stderr or '').strip()
        if detail:
            raise ConfigError(
                f"Could not compare `{base_ref}` with `{head_ref}`: {detail}") from exc
        raise ConfigError(
            f"`{base_ref}` and `{head_ref}` have no commit in common. If the "
            "history of the base branch was rewritten, rebase the pull request "
            "onto it.",
            blame_setup=False) from exc


# ---------------------------------------------------------------------------
# Rules: the policy file's rules, or the quick-start inputs acting as rules
# ---------------------------------------------------------------------------

def _quick_start_input_is_set(name: str, args: argparse.Namespace) -> bool:
    """Whether the named quick-start input was actually set."""
    if name == 'disallow_extensions':
        return bool(args.disallow_extensions)
    if name == 'max_text_size_kb':
        return args.max_text_size_kb is not None
    return args.max_binary_size_kb is not None


def _set_quick_start_input_names(args: argparse.Namespace) -> List[str]:
    """Names of the quick-start inputs that were set, in the table's order."""
    return [name for name in _QUICK_START_INPUT_NAMES if _quick_start_input_is_set(name, args)]


def _quick_start_rule_dict(name: str, args: argparse.Namespace) -> Dict[str, Any]:
    """
    Build the plain policy-schema dict for one quick-start input's rule.

    Turned into a `Rule` by `Policy.from_dict`, so a quick-start rule is
    validated exactly like a policy one.
    """
    if name == 'disallow_extensions':
        return {
            'id': name,
            'match': {'extensions': args.disallow_extensions},
            'action': 'error',
        }
    if name == 'max_text_size_kb':
        return {
            'id': name,
            'match': {'binary': False, 'size': '> {0} KB'.format(format_number(args.max_text_size_kb))},
            'action': 'error',
        }
    return {
        'id': name,
        'match': {'binary': True, 'size': '> {0} KB'.format(format_number(args.max_binary_size_kb))},
        'action': 'error',
    }


def _quick_start_rules(args: argparse.Namespace, names: List[str]) -> List[Rule]:
    """Build the Rule list acting as the given quick-start inputs, table order."""
    if not names:
        return []
    rule_dicts = [_quick_start_rule_dict(name, args) for name in names]
    policy = Policy.from_dict({'rules': rule_dicts})
    for rule in policy.rules:
        rule.is_input_rule = True
    return policy.rules


def _load_rules(args: argparse.Namespace) -> Tuple[List[Rule], bool]:
    """
    Load the rules to evaluate against: the policy file's, or the
    quick-start inputs', never both.

    Args:
        args: Parsed CLI arguments.

    Returns:
        A `(rules, used_policy_file)` tuple.

    Raises:
        ConfigError: If a policy file exists at `args.policy_path` and any
            quick-start input is also set.
        PolicyError: If the policy file exists but is invalid.
    """
    policy_path = args.policy_path
    file_exists = bool(policy_path) and os.path.isfile(policy_path)
    quick_start_names = _set_quick_start_input_names(args)

    if file_exists and quick_start_names:
        inputs = ', '.join(f'`{name}`' for name in quick_start_names)
        raise ConfigError(
            f"The policy file `{policy_path}` can't be used together with these "
            f"inputs: {inputs}. Remove one or the other.")

    if file_exists:
        policy, _found = load_policy(policy_path)
        return policy.rules, True

    return _quick_start_rules(args, quick_start_names), False


# ---------------------------------------------------------------------------
# Shallow-clone preflight
# ---------------------------------------------------------------------------

def _is_shallow_repository() -> bool:
    """
    Check whether the current repository is a shallow clone.

    Returns:
        True if `git rev-parse --is-shallow-repository` reports `true`.

    Raises:
        ConfigError: If the check itself fails (e.g. not inside a git repo).
    """
    try:
        result = subprocess.run(
            ['git', 'rev-parse', '--is-shallow-repository'],
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        raise ConfigError(
            "Git can't read a repository here. Add an `actions/checkout` step with "
            f"`fetch-depth: 0` before this action. Git said: {exc.stderr.strip()}"
        ) from exc
    return result.stdout.strip() == 'true'


_SHALLOW_CLONE_MESSAGE = """\
The checkout doesn't have the full history. Set `fetch-depth: 0` on \
`actions/checkout`:

    - uses: actions/checkout@v7
      with:
        fetch-depth: 0\
"""


# ---------------------------------------------------------------------------
# Diff-mode blob enumeration (a single merge-base..head diff, rather than a
# per-commit history walk).
# ---------------------------------------------------------------------------

def _enumerate_diff_blobs(merge_base: str, head_ref: str, head_sha: str) -> List[Dict[str, str]]:
    """
    Enumerate the net changed blobs between `merge_base` and `head_ref`.

    Used for `scan_mode='diff'`: a single diff pass over the whole range,
    rather than one diff per commit. Every entry is stamped with `head_sha`
    as its `commit_sha`, since there is no single "introducing" commit
    for a net diff.

    The older side must be the **merge-base**, not the base branch tip: a
    tip-to-head two-tree diff also reports every file the base branch
    changed after the PR branched (they differ between the two trees even
    though the PR never touched them), which would block a PR over
    somebody else's file. This mirrors the three-dot diff GitHub's own
    "Files changed" view uses, and keeps diff mode consistent with history
    mode, which walks only the commits that are not on the base branch.

    Args:
        merge_base: The diff's base (older side); the merge-base commit.
        head_ref: The diff's head (newer side).
        head_sha: Full commit SHA to record as `commit_sha` on every entry.

    Returns:
        List of dicts with keys: path, blob_sha, commit_sha, status.
        `blob_sha` is `""` for deletions.

    Raises:
        subprocess.CalledProcessError: If the underlying git command fails.
        ValueError: If the diff output is not in the expected raw format
            (e.g. a rename/copy record, which is not requested here).
    """
    entries: List[Dict[str, str]] = []
    for change in get_diff_files_between(merge_base, head_ref):
        status = change['status']
        entries.append({
            'path': change['path'],
            'blob_sha': '' if status.startswith('D') else change['blob_sha'],
            'commit_sha': head_sha,
            'status': status,
        })
    return entries


# ---------------------------------------------------------------------------
# Warnings that don't fail the run
# ---------------------------------------------------------------------------

def _warn_if_nothing_enforced(missing_rules: Optional[str], policy_path: str) -> None:
    """
    Emit a warning if there are no rules to evaluate at all. Never fails the
    run.

    Args:
        missing_rules: `'empty_policy'`, `'no_policy'`, or None if there is
            at least one rule.
        policy_path: The configured policy path, for the message.
    """
    if missing_rules is None:
        return
    if missing_rules == 'empty_policy':
        reason = f"the policy file `{policy_path}` has no rules."
    else:
        reason = (f"there is no policy file at `{policy_path}`, and none of "
                  "`disallow_extensions`, `max_text_size_kb` or "
                  "`max_binary_size_kb` is set.")
    # `stream=sys.stdout` is passed explicitly (looked up at call time)
    # rather than relying on emit_warning's own default argument, which is
    # bound once at reporting.py's import time -- see the same note on the
    # `report(...)` call in `run()`.
    emit_warning(f"repo-size-guardian: Nothing was checked: {reason}", stream=sys.stdout)


def _warn_if_mime_matching_unavailable(rules: List[Rule]) -> None:
    """
    Warn if the rules match on MIME type but `file` is not installed.

    MIME types only ever come from `file --mime`; the content-heuristic
    fallback reports `mime_type=None`, and `matches_mime(None, ...)` is
    always False. So on a runner without the `file` command, every
    `match.mime_types` rule silently matches nothing and the scan passes
    clean -- a false negative that looks exactly like a clean PR. Only warn
    when a rule actually relies on MIME matching, to keep the log quiet for
    everyone else.

    Args:
        rules: The rules that will actually be evaluated.
    """
    uses_mime = any(rule.match_mime_types for rule in rules)
    if not uses_mime or shutil.which('file') is not None:
        return

    emit_warning(
        "repo-size-guardian: `mime_types` conditions match nothing, because "
        "this runner doesn't have the `file` command. Install it, e.g. with "
        "`apt-get install -y file`, or use `globs` or `extensions` instead.",
        stream=sys.stdout,
    )


def _warn_if_transient_matching_unavailable(rules: List[Rule], scan_mode: str) -> None:
    """
    Warn if a rule requires `transient: true` or `transient_version: true`
    in `scan_mode: diff`, where neither can hold.

    `scan_mode: 'diff'` only ever sees the net merge-base..head diff, which
    collapses a file added and later removed or replaced back out of
    existence (see `_enumerate_diff_blobs`) -- exactly the file versions
    these conditions exist to catch. A rule requires all of its conditions,
    so such a rule silently matches nothing, which looks exactly like a
    clean scan. The value `false` always holds in this mode, so a rule that
    uses it works as written.

    Args:
        rules: The rules that will actually be evaluated.
        scan_mode: 'history' or 'diff'.
    """
    if scan_mode != 'diff':
        return
    uses_transient = any(
        rule.match_transient or rule.match_transient_version for rule in rules)
    if not uses_transient:
        return

    emit_warning(
        "repo-size-guardian: Rules with `transient: true` or "
        "`transient_version: true` match nothing with `scan_mode: diff`. Use "
        "`scan_mode: history`, or remove these rules.",
        stream=sys.stdout,
    )


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------

def _reverse_commit_order(entries: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """
    Reorder change records oldest-commit-first, keeping each commit's own
    file order intact.

    `enumerate_changed_blobs` emits records grouped by commit, newest
    commit first. A flat `list.reverse()` would put the oldest commit
    first but would also reverse the file order *within* every commit,
    which needlessly scrambles the report. This reverses only the groups.

    Args:
        entries: Change records grouped by commit, newest commit first.

    Returns:
        The same records, oldest commit first, intra-commit order preserved.
    """
    groups: List[List[Dict[str, str]]] = []
    current_sha = None
    for entry in entries:
        if not groups or entry['commit_sha'] != current_sha:
            current_sha = entry['commit_sha']
            groups.append([])
        groups[-1].append(entry)
    groups.reverse()
    return [entry for group in groups for entry in group]


def _collect_blobs(scan_mode: str, base_ref: str, merge_base: str, head_ref: str,
                   head_sha: str) -> Tuple[List[Blob], int]:
    """
    Enumerate and build `Blob` objects for the configured scan mode.

    For `history`, every commit in `base_ref..head_ref` is walked and its
    changed blobs collected, then reordered oldest-commit-first: this
    module's dedupe keeps the *first* occurrence encountered, so blobs must
    be fed in the order they actually entered history for "first occurrence"
    to mean "earliest commit" (`list_commits` -- and therefore
    `enumerate_changed_blobs` -- returns newest-first). The range starts at
    `base_ref` rather than `merge_base` because two branches can have several
    merge bases: excluding only one of them would leave commits that are
    already on the base branch in the range.

    For `diff`, a single net diff `merge_base..head_ref` is taken instead;
    there is only one pass, so no reordering is needed.

    `commits_scanned` is the number of commits in `base_ref..head_ref` in
    both modes. It is counted from `git rev-list` rather than from the
    distinct commit SHAs actually seen in the change records, so that
    commits introducing no blob change (empty commits, submodule-only
    commits, conflict-free merges) still count: this number is the user's
    main sanity check that the action scanned the range they expected, so
    under-reporting it would hide a mis-scoped scan.

    Args:
        scan_mode: 'history' or 'diff'.
        base_ref: Resolved base ref; commits reachable from it are excluded
            from the history range.
        merge_base: Merge-base commit SHA; the older side of the net diff.
        head_ref: Resolved head ref (used for the diff-mode git call and the
            history commit range).
        head_sha: Full head commit SHA (stamped as `commit_sha` in diff mode).

    Returns:
        A `(blobs, commits_scanned)` tuple.
    """
    commit_range = f'{base_ref}..{head_ref}'
    commits_scanned = len(list_commits(commit_range))

    if scan_mode == 'diff':
        raw_entries = _enumerate_diff_blobs(merge_base, head_ref, head_sha)
    else:
        raw_entries = _reverse_commit_order(list(enumerate_changed_blobs(commit_range)))

    blobs = [Blob.from_dict(entry) for entry in raw_entries]
    return blobs, commits_scanned


def run(args: argparse.Namespace) -> int:
    """
    Execute the scan pipeline for already-parsed arguments.

    The rules are loaded (policy file or quick-start inputs) before any git
    command runs at all, so a broken setup fails fast and never produces
    violations.

    Args:
        args: Parsed CLI arguments.

    Returns:
        The process exit code (0 clean, 1 violations, 2 configuration error).
    """
    rules, used_policy_file = _load_rules(args)

    if _is_shallow_repository():
        # Raised (rather than printed here) so this shares the exact same
        # stderr + `::error::` annotation treatment as every other
        # configuration error, from a single place in main().
        raise ConfigError(_SHALLOW_CLONE_MESSAGE)

    base_ref, head_ref = resolve_refs(args)
    merge_base = _merge_base_or_config_error(
        base_ref, head_ref, base_is_input=bool(args.base_ref), head_is_input=bool(args.head_ref))
    head_sha = _resolve_sha(head_ref)

    blobs, commits_scanned = _collect_blobs(
        args.scan_mode, base_ref, merge_base, head_ref, head_sha)

    augment_blob_objects_with_sizes(blobs)
    augment_blob_objects_with_types(blobs)
    augment_blob_objects_with_transience(blobs, args.scan_mode, merge_base, head_sha)

    missing_rules = None
    if not rules:
        missing_rules = 'empty_policy' if used_policy_file else 'no_policy'
    _warn_if_nothing_enforced(missing_rules, args.policy_path)
    _warn_if_mime_matching_unavailable(rules)
    _warn_if_transient_matching_unavailable(rules, args.scan_mode)

    eval_config = EvaluationConfig(dedupe_blobs=args.dedupe_blobs)
    # stream=sys.stdout is passed explicitly for the same reason as the
    # report(...) call below: a default argument bound at evaluator.py's
    # import time would bypass a test's contextlib.redirect_stdout.
    entries = evaluate_blobs(blobs, rules, eval_config, stream=sys.stdout)

    stats = ScanStats(
        commits_scanned=commits_scanned,
        file_changes=len(blobs),
        scan_mode=args.scan_mode,
        missing_rules=missing_rules,
    )
    report_config = ReportConfig(
        annotate_pr=args.annotate_pr,
        max_annotations=args.max_annotations,
        fail_on=args.fail_on,
        policy_path=args.policy_path,
    )
    failed = has_failing_violations(entries, args.fail_on)
    # Pass sys.stdout explicitly rather than relying on `report`'s default
    # argument (bound once, at reporting.py's import time): callers such as
    # tests that swap sys.stdout at runtime (contextlib.redirect_stdout)
    # would otherwise have their capture silently bypassed.
    report(entries, stats, report_config, failed, stream=sys.stdout)

    if args.upload_report:
        pull_request = _read_event_pull_request(os.environ.get('GITHUB_EVENT_PATH')) or {}
        write_report(
            build_report(entries, failed, args.fail_on, stats, args.policy_path,
                         pull_request.get('number')),
            report_config.github_output_path)

    return EXIT_VIOLATIONS if failed else EXIT_OK


_ISSUE_TRACKER_URL = "https://github.com/technic960183/repo-size-guardian/issues"

#: Appended to a configuration error's ::error:: annotation and job summary,
#: so a reader lands on "this repository's setup is broken" rather than
#: mistaking exit code 2 for a bug in the tool or a policy violation.
_CONFIG_ERROR_SENTENCE = (
    "This is a problem with the repo-size-guardian setup, not with your files. "
    "If this pull request doesn't change the setup, ask a maintainer to fix it."
)


def _write_status_summary(status: str, message: str, sentence: Optional[str] = None) -> None:
    """
    Append a `## Repo Size Guardian` job summary for a run that never
    reached `report()` -- a configuration error or an internal crash.

    No-ops if `$GITHUB_STEP_SUMMARY` is not set (e.g. running locally).

    Args:
        status: The `**Status:**` line's value, e.g. "Configuration error".
        message: The error message to show.
        sentence: An optional extra sentence appended after the message.
    """
    step_summary_path = os.environ.get('GITHUB_STEP_SUMMARY')
    if not step_summary_path:
        return
    content = "## Repo Size Guardian\n\n**Status:** {0}  \n{1}\n".format(status, message)
    if sentence:
        content += "\n{0}\n".format(sentence)
    append_to_file(step_summary_path, content)


def _report_config_error(message: str, blame_setup: bool = True) -> None:
    """
    Print a configuration/usage-error message to stderr, mirror it (with an
    added explanation of whose problem this is) as a GitHub ``::error::``
    annotation, and write a matching job summary.

    Covers every exit-2 condition that is the *user's* configuration to
    fix: `ConfigError` (a shallow clone, a bad/unresolvable ref, an
    unrelated-history merge-base, an invalid input, a policy file combined
    with quick-start inputs, ...), `PolicyError`, a failed git command, and
    an invalid value. A misconfiguration is currently just as easy to miss
    inside a (typically collapsed) step's plain log as an internal crash,
    so it gets the same "make it impossible to miss" annotation treatment
    as the internal-error handler in `main()` (see `_internal_error_message`).
    Deliberately does NOT say "bug" or point at the issue tracker, though:
    fixing one of these is on the user, not on us.

    Args:
        message: The fully-formatted ``"repo-size-guardian: error: ..."``
            message.
        blame_setup: See `ConfigError`.
    """
    sentence = _CONFIG_ERROR_SENTENCE if blame_setup else None
    print(message, file=sys.stderr)
    # In its own paragraph, since a message can end in an example to copy.
    emit_error_annotation(f"{message}\n\n{sentence}" if sentence else message,
                          stream=sys.stdout)
    _write_status_summary("Configuration error", message, sentence)


def _internal_error_message(exc: BaseException) -> str:
    """
    Build the user-facing message for an unexpected internal crash.

    Includes the installed package version and a direct link to the issue
    tracker so a bug report arrives actionable, and is deliberately
    explicit that this is a bug in repo-size-guardian itself -- not a
    policy violation in the user's PR -- since a reader must not confuse
    this exit code with either a configuration error or a real violation.

    Args:
        exc: The exception that escaped `run()`.

    Returns:
        A single-paragraph message suitable for both stderr and a GitHub
        ``::error::`` annotation.
    """
    return (
        "repo-size-guardian v{0}: internal error ({1}: {2}). This is a bug in "
        "repo-size-guardian, not a problem with your pull request. Please "
        "report it with the traceback from the job log: {3}".format(
            __version__, type(exc).__name__, exc, _ISSUE_TRACKER_URL)
    )


def main() -> int:
    """Main CLI entry point."""
    try:
        return run(_build_arg_parser().parse_args())
    except ConfigError as exc:
        _report_config_error(f"repo-size-guardian: error: {exc}", exc.blame_setup)
        return EXIT_CONFIG_ERROR
    except PolicyError as exc:
        _report_config_error(f"repo-size-guardian: error: {exc}")
        return EXIT_CONFIG_ERROR
    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr
        if isinstance(stderr, bytes):
            stderr = stderr.decode('utf-8', errors='replace')
        detail = (stderr or str(exc)).strip()
        _report_config_error(f"repo-size-guardian: error: git command failed: {detail}")
        return EXIT_CONFIG_ERROR
    except ValueError as exc:
        _report_config_error(f"repo-size-guardian: error: {exc}")
        return EXIT_CONFIG_ERROR
    except Exception as exc:  # pylint: disable=broad-except
        # An unexpected crash must never be reported as exit code 1 (that
        # is "violations found") or exit code 2 (a configuration error the
        # user caused): print the full traceback -- this is a bug report,
        # not a user error -- and exit with the dedicated internal-error
        # code instead. The message also goes out as a `::error::`
        # annotation (not just a log line) and a job summary, since this is
        # the one failure mode most worth surfacing loudly: an internal
        # crash the user did nothing to cause.
        traceback.print_exc()
        message = _internal_error_message(exc)
        print(message, file=sys.stderr)
        emit_error_annotation(message, stream=sys.stdout)
        _write_status_summary("Internal error", message)
        return EXIT_INTERNAL_ERROR


if __name__ == "__main__":
    sys.exit(main())
