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
import os
import re
import shutil
import subprocess
import sys
import traceback
from typing import Any, Dict, List, Optional, Tuple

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
    """Raised for a usage/configuration problem that should exit with code 2."""


def _parse_bool(value: str, arg_name: str) -> bool:
    """
    Parse a boolean-ish CLI/action string value.

    Action inputs arrive as the literal strings "true"/"false" (composite
    actions have no real boolean type), so relying on Python truthiness of a
    non-empty string would make "false" mean True. This accepts
    true/false/1/0/yes/no, case-insensitively.

    Args:
        value: The raw string value.
        arg_name: Name of the argument, for the error message.

    Returns:
        The parsed boolean.

    Raises:
        ConfigError: If `value` is not a recognized boolean spelling.
    """
    normalized = value.strip().lower()
    if normalized in _TRUE_STRINGS:
        return True
    if normalized in _FALSE_STRINGS:
        return False
    raise ConfigError(
        f"Invalid boolean value for {arg_name}: {value!r} "
        f"(expected one of: true, false, 1, 0, yes, no)"
    )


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
        type=float,
        default=None,
        help="Maximum size for text files in KB (unlimited if not specified)"
    )
    parser.add_argument(
        "--max-binary-size-kb",
        type=float,
        default=None,
        help="Maximum size for binary files in KB (unlimited if not specified)"
    )
    parser.add_argument(
        "--disallow-extensions",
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
        choices=["error", "any"],
        default="error",
        help="Which violations fail the job: error (errors only) or any (any violation)"
    )
    parser.add_argument(
        "--scan-mode",
        choices=["history", "diff"],
        default="history",
        help="Scan mode"
    )
    parser.add_argument(
        "--dedupe-blobs",
        type=str,
        default="true",
        help="Deduplicate blob evaluation (true/false)"
    )
    parser.add_argument(
        "--annotate-pr",
        type=str,
        default="true",
        help="Add PR annotations for violations (true/false)"
    )
    parser.add_argument(
        "--upload-report",
        type=str,
        default="false",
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
        type=int,
        default=10,
        help="Maximum number of GitHub annotations to emit (0 = unlimited). "
             "GitHub itself caps annotations to 10 warnings + 10 errors + "
             "10 notices per step regardless of this setting; the job "
             "summary is not subject to that cap."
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

    This is deliberately a PR-only tool: it needs `pull_request.base.sha`/
    `pull_request.head.sha` from the event payload (or an explicit
    `base_ref`/`head_ref`) to know what range to scan. The single most
    common way to hit this is wiring the workflow to `on: push` (or leaving
    the default trigger) instead of `on: pull_request` -- in which case
    `$GITHUB_EVENT_NAME` names the actual event, and the message should say
    so explicitly rather than making the user guess from a generic
    "couldn't resolve a ref" failure.

    A local CLI invocation with explicit `--base-ref`/`--head-ref` never
    reaches this function at all (it short-circuits resolution above), so
    this message is only ever seen when auto-detection was expected to work
    and didn't.

    Returns:
        The `ConfigError` message.
    """
    event_name = os.environ.get('GITHUB_EVENT_NAME')
    if event_name and event_name != 'pull_request':
        cause = (
            f"repo-size-guardian only supports the 'pull_request' event, but "
            f"this run was triggered by a {event_name!r} event, which has no "
            "pull request to diff against."
        )
    else:
        cause = (
            "Could not resolve a base ref to compare against: no "
            "'pull_request' event payload was found, and $GITHUB_BASE_REF is "
            "not set."
        )
    return (
        f"{cause} Fix: either set this workflow's trigger to `on: "
        "pull_request`, or supply `base_ref`/`head_ref` explicitly (the "
        "action's `base_ref`/`head_ref` inputs, or `--base-ref`/`--head-ref` "
        "on the CLI)."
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
        raise ConfigError(f"Could not resolve ref {ref!r}: {exc.stderr.strip()}") from exc
    return result.stdout.strip()


def _missing_object_message(ref: str, side: str) -> Optional[str]:
    """
    Build a specific ConfigError message when `ref` names no object at all
    in this checkout, or return None if `ref` does resolve to something.

    `git merge-base` fails identically (non-zero exit, often with no
    stderr at all) whether the two commits genuinely share no common
    ancestor, or one side simply isn't an object this checkout has ever
    seen. The generic message below points at `fetch-depth: 0` and
    force-pushes either way, which is actively misleading for the most
    common real cause of a *missing head*: `pull_request.head.sha` (from
    the event payload) naming a commit that GitHub's `refs/pull/N/merge`
    ref -- what `actions/checkout` actually fetches for a `pull_request`
    event -- no longer points at. This typically happens after a push to
    the PR branch that now conflicts with the base branch, at which point
    GitHub stops updating the merge ref. `fetch-depth: 0` does not fix
    this at all: there is nothing missing from history, the specific
    commit named in the event payload just isn't the one that got
    checked out. Checking with `git cat-file -e` (via `git_cat_file_exists`,
    already used by type_detector.py) is cheap and disambiguates the two
    cases before falling back to the generic message.

    Args:
        ref: The base or head ref/SHA that was passed to `git merge-base`.
        side: 'head' or 'base', to pick the right wording.

    Returns:
        A specific ConfigError message if `ref` is not a resolvable
        object in this checkout, else None.
    """
    if git_cat_file_exists(ref):
        return None
    if side == 'head':
        return (
            f"the PR head commit `{ref}` from the event payload is not "
            "present in this checkout. This usually means GitHub's merge "
            "ref for this PR is stale, which can happen after a push that "
            "conflicts with the base branch. Re-run the workflow, or push "
            "an empty commit to refresh the PR."
        )
    return (
        f"the PR base commit `{ref}` from the event payload is not present "
        "in this checkout. This usually means the base branch was "
        "force-pushed after this checkout's history was fetched. Re-run "
        "the workflow, or pass base_ref/--base-ref explicitly to pin a "
        "specific commit."
    )


def _merge_base_or_config_error(base_ref: str, head_ref: str) -> str:
    """
    Compute the merge-base of two refs, or raise an actionable ConfigError.

    `git merge-base` exits non-zero with *no output at all* when the two
    commits share no common ancestor (unrelated histories, or a base
    branch that was force-pushed so its old tip is no longer reachable).
    Letting that surface as a bare `CalledProcessError` would print
    "git command failed: Command '[...]' returned non-zero exit status 1",
    which tells the user nothing about what to do.

    Before falling back to that generic message, checks whether `head_ref`
    (then `base_ref`) is actually an object in this checkout at all --
    see `_missing_object_message` for why that case needs its own,
    differently-targeted message.

    Args:
        base_ref: Base ref (older side).
        head_ref: Head ref (newer side).

    Returns:
        The merge-base commit SHA.

    Raises:
        ConfigError: If the two refs have no merge base, or if either ref
            cannot be resolved.
    """
    try:
        merge_base = get_merge_base(base_ref, head_ref)
    except subprocess.CalledProcessError as exc:
        missing = (_missing_object_message(head_ref, 'head')
                   or _missing_object_message(base_ref, 'base'))
        if missing:
            raise ConfigError(missing) from exc

        stderr = exc.stderr
        if isinstance(stderr, bytes):  # pragma: no cover - get_merge_base uses text=True
            stderr = stderr.decode('utf-8', errors='replace')
        detail = (stderr or '').strip()
        raise ConfigError(
            f"Could not compute a merge base between base ref {base_ref!r} and "
            f"head ref {head_ref!r}"
            + (f": {detail}" if detail else " (they share no common ancestor)")
            + ". Check that both refs exist in this checkout and that "
            "`actions/checkout` ran with `fetch-depth: 0`; if the base "
            "branch was force-pushed, re-run the workflow or pass "
            "--base-ref/base_ref explicitly."
        ) from exc
    if not merge_base:
        raise ConfigError(
            f"git merge-base returned nothing for base ref {base_ref!r} and "
            f"head ref {head_ref!r}; they appear to share no common ancestor."
        )
    return merge_base


def _validate_args(args: argparse.Namespace) -> None:
    """
    Reject a handful of inputs that would otherwise degrade silently
    instead of erroring.

    A negative `--max-annotations` would be read as "unlimited" (the
    0-means-unlimited check is `limit > 0`), and a negative size threshold
    would make every single file a violation. A `--disallow-extensions`
    value that parses to zero extensions would build a rule with an empty
    `match.extensions` list, which imposes NO condition (see
    `rule_engine.Rule`) and so would match -- and disallow -- every single
    file instead of none. All three are typos, and all three are far
    better reported as a configuration error than acted on.

    Args:
        args: Parsed CLI arguments.

    Raises:
        ConfigError: If any of the above inputs is invalid.
    """
    if args.max_annotations < 0:
        raise ConfigError(
            f"--max-annotations must be >= 0 (0 means unlimited), got "
            f"{args.max_annotations}"
        )
    for name, value in (('--max-text-size-kb', args.max_text_size_kb),
                        ('--max-binary-size-kb', args.max_binary_size_kb)):
        if value is not None and value < 0:
            raise ConfigError(f"{name} must be >= 0, got {format_number(value)}")

    if args.disallow_extensions and not _parse_extension_list(args.disallow_extensions):
        raise ConfigError(
            f"--disallow-extensions {args.disallow_extensions!r} contains no extensions"
        )


# ---------------------------------------------------------------------------
# Rules: the policy file's rules, or the quick-start inputs acting as rules
# ---------------------------------------------------------------------------

def _parse_extension_list(raw: str) -> List[str]:
    """
    Split a `--disallow-extensions` value into individual extensions.

    Args:
        raw: Extensions separated by commas and/or whitespace, e.g.
            `"exe, dll, zip"`. Leading dots are optional and matching is
            case-insensitive (see `rule_engine.matches_extension`).

    Returns:
        The individual extension strings, in the order given, with empty
        entries (from leading/trailing/doubled separators) dropped.
    """
    return [part for part in _EXTENSION_LIST_SPLIT_RE.split(raw.strip()) if part]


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

    Used both to synthesize the real `Rule` objects (via `Policy.from_dict`,
    so a quick-start rule is validated exactly like a policy one) and to
    render the ready-to-paste YAML in the policy/inputs conflict message,
    guaranteeing the two always agree.
    """
    if name == 'disallow_extensions':
        return {
            'id': name,
            'match': {'extensions': _parse_extension_list(args.disallow_extensions)},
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


def _policy_input_conflict_message(policy_path: str, names: List[str],
                                   args: argparse.Namespace) -> str:
    """
    Build the ConfigError message for a policy file combined with one or
    more quick-start inputs (mutually exclusive -- see `_load_rules`).
    """
    rules_yaml = yaml.safe_dump(
        {'rules': [_quick_start_rule_dict(name, args) for name in names]}, sort_keys=False)
    return (
        "Policy file '{0}' can't be combined with the {1} input(s). Remove "
        "the input(s) from the workflow, or add these rules to the policy "
        "file:\n\n{2}"
    ).format(policy_path, ', '.join(names), rules_yaml)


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
        raise ConfigError(_policy_input_conflict_message(policy_path, quick_start_names, args))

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
            f"Could not determine whether this is a shallow clone: {exc.stderr.strip()}"
        ) from exc
    return result.stdout.strip() == 'true'


_SHALLOW_CLONE_MESSAGE = """\
this checkout is a SHALLOW clone, but repo-size-guardian requires full \
commit history to compute the merge-base and walk the commits a PR \
introduces.

Fix: set `fetch-depth: 0` on your `actions/checkout` step, e.g.:

    - uses: actions/checkout@v4
      with:
        fetch-depth: 0

A shallow checkout (the default `fetch-depth: 1`) only has the tip commit, \
so `git merge-base` and history walks cannot see the PR's actual commits -- \
this would make history scanning silently look at little or nothing.\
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

def _warn_if_nothing_enforced(rules: List[Rule], used_policy_file: bool, policy_path: str) -> None:
    """
    Emit a prominent warning if there are no rules to evaluate at all.

    This fires when the rule list is empty: either a policy file was found
    but declares no rules, no policy file was found and none of the three
    quick-start inputs was set, or a policy file was found with no rules
    while no quick-start input was set either. Never fails the run.

    Args:
        rules: The rules that will actually be evaluated.
        used_policy_file: Whether a policy file was found at `policy_path`.
        policy_path: The configured policy path, for the message.
    """
    if rules:
        return

    if used_policy_file:
        reason = f"the policy file at '{policy_path}' has no rules"
    else:
        reason = f"no policy file was found at '{policy_path}'"

    print("=" * 78)
    print("WARNING: repo-size-guardian is not enforcing anything.")
    print(f"({reason}, and none of disallow_extensions / max_text_size_kb / "
          f"max_binary_size_kb was set)")
    print("A passing ('clean') result from this run is meaningless.")
    print("Fix: add rules to your policy file's `rules:` list, or set the")
    print("     disallow_extensions / max_text_size_kb / max_binary_size_kb inputs.")
    print("=" * 78)
    # `stream=sys.stdout` is passed explicitly (looked up at call time)
    # rather than relying on emit_warning's own default argument, which is
    # bound once at reporting.py's import time -- see the same note on the
    # `report(...)` call in `run()`.
    emit_warning(
        "repo-size-guardian: no policy rules and none of disallow_extensions, "
        "max_text_size_kb, max_binary_size_kb are configured, so nothing is "
        "being enforced and a passing result means nothing was checked. Add "
        "rules to your policy file's `rules:` list, or set one of those "
        "inputs.",
        stream=sys.stdout,
    )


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
        "repo-size-guardian: your policy matches on MIME types, but the "
        "`file` command is not available on this runner. MIME detection "
        "falls back to content heuristics, which report no MIME type, so "
        "every mime_types entry in your policy will match nothing. Install "
        "`file` (e.g. `apt-get install -y file`) or match on globs/"
        "extensions instead.",
        stream=sys.stdout,
    )


def _warn_if_transient_matching_unavailable(rules: List[Rule], scan_mode: str) -> None:
    """
    Warn if the rules match on transient/transient_version but scan_mode is
    'diff', where neither condition can ever hold.

    `scan_mode: 'diff'` only ever sees the net merge-base..head diff, which
    collapses a file added and later removed or replaced back out of
    existence (see `_enumerate_diff_blobs`) -- exactly the file versions
    `transient`/`transient_version` exist to catch. Every blob's own
    `is_transient`/`is_transient_version` is unconditionally `False` in this
    mode (see `transience.py`), so a rule matching on either key silently
    matches nothing, which looks exactly like a clean scan. Only warn when a
    rule actually relies on one of these keys, to keep the log quiet for
    everyone else.

    Args:
        rules: The rules that will actually be evaluated.
        scan_mode: 'history' or 'diff'.
    """
    if scan_mode != 'diff':
        return
    uses_transient = any(
        rule.match_transient is not None or rule.match_transient_version is not None
        for rule in rules)
    if not uses_transient:
        return

    emit_warning(
        "repo-size-guardian: your policy matches on transient or "
        "transient_version, but scan_mode is 'diff', which only sees the "
        "final diff, so these conditions never match. Use scan_mode: "
        "history.",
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

    Inputs are validated and the rules loaded (policy file or quick-start
    inputs) before any git command runs at all, so a broken setup fails
    fast and never produces violations.

    Args:
        args: Parsed CLI arguments.

    Returns:
        The process exit code (0 clean, 1 violations, 2 configuration error).
    """
    _validate_args(args)
    dedupe_blobs = _parse_bool(args.dedupe_blobs, '--dedupe-blobs')
    annotate_pr = _parse_bool(args.annotate_pr, '--annotate-pr')
    upload_report = _parse_bool(args.upload_report, '--upload-report')

    rules, used_policy_file = _load_rules(args)

    if _is_shallow_repository():
        # Raised (rather than printed here) so this shares the exact same
        # stderr + `::error::` annotation treatment as every other
        # configuration error, from a single place in main().
        raise ConfigError(_SHALLOW_CLONE_MESSAGE)

    base_ref, head_ref = resolve_refs(args)
    merge_base = _merge_base_or_config_error(base_ref, head_ref)
    head_sha = _resolve_sha(head_ref)

    blobs, commits_scanned = _collect_blobs(
        args.scan_mode, base_ref, merge_base, head_ref, head_sha)

    augment_blob_objects_with_sizes(blobs)
    augment_blob_objects_with_types(blobs)
    augment_blob_objects_with_transience(blobs, args.scan_mode, merge_base, head_sha)

    _warn_if_nothing_enforced(rules, used_policy_file, args.policy_path)
    _warn_if_mime_matching_unavailable(rules)
    _warn_if_transient_matching_unavailable(rules, args.scan_mode)

    eval_config = EvaluationConfig(dedupe_blobs=dedupe_blobs)
    # stream=sys.stdout is passed explicitly for the same reason as the
    # report(...) call below: a default argument bound at evaluator.py's
    # import time would bypass a test's contextlib.redirect_stdout.
    entries = evaluate_blobs(blobs, rules, eval_config, stream=sys.stdout)

    unique_blobs = len({blob.blob_sha for blob in blobs if blob.blob_sha})
    stats = ScanStats(
        commits_scanned=commits_scanned,
        blobs_scanned=len(blobs),
        unique_blobs=unique_blobs,
    )
    report_config = ReportConfig(annotate_pr=annotate_pr, max_annotations=args.max_annotations)
    # Pass sys.stdout explicitly rather than relying on `report`'s default
    # argument (bound once, at reporting.py's import time): callers such as
    # tests that swap sys.stdout at runtime (contextlib.redirect_stdout)
    # would otherwise have their capture silently bypassed.
    report(entries, stats, report_config, stream=sys.stdout)

    failed = has_failing_violations(entries, args.fail_on)
    if upload_report:
        pull_request = _read_event_pull_request(os.environ.get('GITHUB_EVENT_PATH')) or {}
        write_report(build_report(entries, failed, args.policy_path, pull_request.get('number')),
                     report_config.github_output_path)

    return EXIT_VIOLATIONS if failed else EXIT_OK


_ISSUE_TRACKER_URL = "https://github.com/technic960183/repo-size-guardian/issues"

#: Appended to a configuration error's ::error:: annotation and job summary,
#: so a reader lands on "this repository's setup is broken" rather than
#: mistaking exit code 2 for a bug in the tool or a policy violation.
_CONFIG_ERROR_SENTENCE = (
    "This is a problem with this repository's repo-size-guardian setup, "
    "not with the pull request. A maintainer needs to fix it."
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


def _report_config_error(message: str) -> None:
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
    """
    print(message, file=sys.stderr)
    emit_error_annotation(f"{message} {_CONFIG_ERROR_SENTENCE}", stream=sys.stdout)
    _write_status_summary("Configuration error", message, _CONFIG_ERROR_SENTENCE)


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
        "repo-size-guardian v{0}: internal error ({1}: {2}). This is a BUG in "
        "repo-size-guardian itself, not a policy violation in your PR -- see "
        "the traceback above for details, and please report it (with that "
        "traceback) at {3}".format(__version__, type(exc).__name__, exc, _ISSUE_TRACKER_URL)
    )


def main() -> int:
    """Main CLI entry point."""
    parser = _build_arg_parser()
    args = parser.parse_args()

    try:
        return run(args)
    except ConfigError as exc:
        _report_config_error(f"repo-size-guardian: error: {exc}")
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
