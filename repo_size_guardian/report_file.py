"""
The JSON report that carries a scan's result to the comment action.

The scan runs with a read-only token on a pull request from a fork, so it
cannot comment on the pull request itself. Instead it writes this file,
`action.yml` uploads it as an artifact, and `comment/action.yml` reads it back
in a separate workflow that is allowed to comment (see `comment.py`).

The file holds data only, never Markdown: a pull request can change the
workflow that produces it, so the reader must be able to check every field
and stay in control of what the comment looks like.
"""

import json
import os
import sys
from dataclasses import asdict, dataclass, field
from typing import Any, Collection, Dict, List, Optional, Sequence

from .models import ReportEntry
from .reporting import LATER_CHANGE_NOTES, MISSING_RULES_REASONS, ScanStats, append_to_file

#: Set by action.yml. Unset when running locally, which disables the report.
REPORT_FILE_ENV = 'REPO_SIZE_GUARDIAN_REPORT_FILE'

#: Files listed in the comment. The job summary and the job log have more.
MAX_FILES = 20

_FORMAT_VERSION = 1
_MAX_PATH_LENGTH = 4096
_MAX_REASONS = 20
_MAX_REASON_LENGTH = 500
_MAX_SIZE_BYTES = 2 ** 63


class ReportFormatError(Exception):
    """Raised when a report file does not have the expected shape."""


@dataclass
class ReportedFile:
    """
    One violating path, with all its violating versions merged.

    Attributes:
        path: The file's path.
        severity: The highest severity among its versions.
        size_bytes: The size of its largest violating version, if known.
        reasons: The violation messages, one per rule that matched.
        later_change: `'deleted'` or `'changed'` if none of its violating
            versions is left at the end of the pull request, depending on
            whether the path is still there; None if one is left.
    """
    path: str
    severity: str
    size_bytes: Optional[int] = None
    reasons: List[str] = field(default_factory=list)
    later_change: Optional[str] = None


@dataclass
class ScanReport:
    """
    A scan's result, as the comment needs it.

    Attributes:
        failed: Whether the violations fail the job.
        fail_on: The `fail_on` input: `'error'` or `'any'`.
        scan_mode: `'history'` or `'diff'`.
        file_count: Number of violating paths, including any not in `files`.
        error_file_count: How many of them have an error.
        files: The first `MAX_FILES` violating paths, errors first, then
            largest first.
        policy_path: The `policy_path` input, whether or not the file exists.
        missing_rules: Why there was no rule to apply, as a key of
            `reporting.MISSING_RULES_REASONS`, or None if there was one.
        pull_request: The pull request's number, if known.
    """
    failed: bool
    fail_on: str
    scan_mode: str
    file_count: int
    error_file_count: int
    files: List[ReportedFile]
    policy_path: str
    missing_rules: Optional[str] = None
    pull_request: Optional[int] = None


def _merge_versions(path: str, entries: Sequence[ReportEntry]) -> ReportedFile:
    """Merge every violating version of one path into a `ReportedFile`."""
    by_size = sorted(entries, key=lambda entry: entry.size_bytes or 0, reverse=True)
    # Each rule is quoted once.
    reasons: Dict[str, str] = {}
    for entry in by_size:
        for violation in entry.violations:
            reasons.setdefault(violation.rule_name, violation.message)
    # Whether the path itself is still there is the same for every version, so
    # they can only differ in whether this one is what's left.
    later_changes = [entry.blob.later_change for entry in entries]
    return ReportedFile(
        path=path,
        severity='error' if any(e.severity == 'error' for e in entries) else 'warn',
        size_bytes=by_size[0].size_bytes,
        reasons=[reason[:_MAX_REASON_LENGTH] for reason in reasons.values()][:_MAX_REASONS],
        later_change=later_changes[0] if all(later_changes) else None,
    )


def build_report(entries: Sequence[ReportEntry], failed: bool, fail_on: str,
                 stats: ScanStats, policy_path: str,
                 pull_request: Optional[int] = None) -> ScanReport:
    """
    Build the report for a finished scan.

    Args:
        entries: Report entries found during the scan.
        failed: Whether the violations fail the job.
        fail_on: The `fail_on` input.
        stats: What the scan covered.
        policy_path: The `policy_path` input.
        pull_request: The pull request's number, if known.

    Returns:
        The report.
    """
    by_path: Dict[str, List[ReportEntry]] = {}
    for entry in entries:
        by_path.setdefault(entry.path, []).append(entry)

    files = [_merge_versions(path, versions) for path, versions in by_path.items()]
    files.sort(key=lambda item: (item.severity != 'error', -(item.size_bytes or 0), item.path))
    return ScanReport(
        failed=failed,
        fail_on=fail_on,
        scan_mode=stats.scan_mode,
        file_count=len(files),
        error_file_count=sum(item.severity == 'error' for item in files),
        files=files[:MAX_FILES],
        policy_path=policy_path,
        missing_rules=stats.missing_rules,
        pull_request=pull_request,
    )


def write_report(report: ScanReport, github_output_path: Optional[str] = None) -> None:
    """
    Write the report to `$REPO_SIZE_GUARDIAN_REPORT_FILE`.

    Also writes a `report_file` step output, which tells action.yml that
    there is a file to upload. No-ops if the variable is not set, and only
    prints a warning if the file can't be written.

    Args:
        report: The report to write.
        github_output_path: Path of the `GITHUB_OUTPUT` file, if any.
    """
    path = os.environ.get(REPORT_FILE_ENV)
    if not path:
        return
    try:
        with open(path, 'w', encoding='utf-8') as handle:
            json.dump({'version': _FORMAT_VERSION, **asdict(report)}, handle)
    except OSError as exc:
        print(f"repo_size_guardian: warning: could not write to '{path}': {exc}", file=sys.stderr)
        return
    if github_output_path:
        append_to_file(github_output_path, f'report_file={path}\n')


def _get(data: Dict[str, Any], key: str, expected: type, optional: bool = False) -> Any:
    """Return `data[key]`, checking its type exactly (a bool is not an int)."""
    value = data.get(key)
    if value is None and optional:
        return None
    if type(value) is not expected:  # pylint: disable=unidiomatic-typecheck
        raise ReportFormatError(f"'{key}' must be of type {expected.__name__}")
    return value


def _get_choice(data: Dict[str, Any], key: str, choices: Collection[str],
                optional: bool = False) -> Any:
    """Return `data[key]`, checking that it is one of `choices`."""
    value = _get(data, key, str, optional)
    if value is not None and value not in choices:
        raise ReportFormatError(f"unknown '{key}': {value!r}")
    return value


def _parse_file(data: Any) -> ReportedFile:
    """Check one item of the report's `files` list."""
    if not isinstance(data, dict):
        raise ReportFormatError("each item of 'files' must be an object")
    reasons = _get(data, 'reasons', list)
    if not all(isinstance(reason, str) for reason in reasons):
        raise ReportFormatError("'reasons' must be a list of strings")
    size_bytes = _get(data, 'size_bytes', int, optional=True)
    if size_bytes is not None and not 0 <= size_bytes <= _MAX_SIZE_BYTES:
        raise ReportFormatError("'size_bytes' is out of range")
    return ReportedFile(
        path=_get(data, 'path', str)[:_MAX_PATH_LENGTH],
        severity=_get_choice(data, 'severity', ('error', 'warn')),
        size_bytes=size_bytes,
        reasons=[reason[:_MAX_REASON_LENGTH] for reason in reasons[:_MAX_REASONS]],
        later_change=_get_choice(data, 'later_change', LATER_CHANGE_NOTES, optional=True),
    )


def parse_report(text: str) -> ScanReport:
    """
    Read a report back, checking every field.

    Args:
        text: The file's content.

    Returns:
        The report.

    Raises:
        ReportFormatError: If the content is not a valid report.
    """
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise ReportFormatError(f'not valid JSON: {exc}') from exc
    if not isinstance(data, dict) or data.get('version') != _FORMAT_VERSION:
        raise ReportFormatError(f'not a version {_FORMAT_VERSION} report')
    files = [_parse_file(item) for item in _get(data, 'files', list)[:MAX_FILES]]
    file_count = max(_get(data, 'file_count', int), len(files))
    listed_errors = sum(item.severity == 'error' for item in files)
    failed = _get(data, 'failed', bool)
    missing_rules = _get_choice(data, 'missing_rules', MISSING_RULES_REASONS, optional=True)
    if failed and not file_count or missing_rules and file_count:
        raise ReportFormatError('the result contradicts the list of files')
    policy_path = _get(data, 'policy_path', str)[:_MAX_PATH_LENGTH]
    try:
        policy_path.encode('utf-8')
    except UnicodeEncodeError as exc:
        raise ReportFormatError("'policy_path' is not valid text") from exc
    return ScanReport(
        failed=failed,
        fail_on=_get_choice(data, 'fail_on', ('error', 'any')),
        scan_mode=_get_choice(data, 'scan_mode', ('history', 'diff')),
        file_count=file_count,
        error_file_count=min(max(_get(data, 'error_file_count', int), listed_errors), file_count),
        files=files,
        policy_path=policy_path,
        missing_rules=missing_rules,
        pull_request=_get(data, 'pull_request', int, optional=True),
    )
