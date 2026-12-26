"""
The JSON report that carries a scan's result to the comment action.

The scan runs with a read-only token on a pull request from a fork, so it
cannot comment on the pull request itself. With `upload_report: true` it
writes this file, `action.yml` uploads it as an artifact, and
`comment/action.yml` reads it back in a separate workflow that is allowed to
comment (see `comment.py`).

The file holds data only, never Markdown: a pull request can change the
workflow that produces it, so the reader must be able to check every field
and stay in control of what the comment looks like.
"""

import json
import os
import sys
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from .models import ReportEntry
from .reporting import append_to_file

#: Set by action.yml. Unset when running locally, which disables the report.
REPORT_FILE_ENV = 'REPO_SIZE_GUARDIAN_REPORT_FILE'

#: Files listed in the comment. The job summary and the job log have more.
MAX_FILES = 20

_FORMAT_VERSION = 1
_MAX_PATH_LENGTH = 4096
_MAX_REASONS = 20
_MAX_REASON_LENGTH = 500
_SEVERITIES = ('error', 'warn')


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
        removed_later: True when none of its violating versions is left at
            the end of the pull request.
    """
    path: str
    severity: str
    size_bytes: Optional[int] = None
    reasons: List[str] = field(default_factory=list)
    removed_later: bool = False


@dataclass
class ScanReport:
    """
    A scan's result, as the comment needs it.

    Attributes:
        failed: Whether the violations fail the job.
        file_count: Number of violating paths, including any not in `files`.
        files: The first `MAX_FILES` violating paths, errors first, then
            largest first.
        policy_path: The `policy_path` input, whether or not the file exists.
        pull_request: The pull request's number, if known.
    """
    failed: bool
    file_count: int
    files: List[ReportedFile]
    policy_path: str
    pull_request: Optional[int] = None


def _merge_versions(path: str, entries: Sequence[ReportEntry]) -> ReportedFile:
    """Merge every violating version of one path into a `ReportedFile`."""
    by_size = sorted(entries, key=lambda entry: entry.size_bytes or 0, reverse=True)
    # Each rule is quoted once, for the largest version it matched, since
    # its message usually contains the size.
    reasons: Dict[str, str] = {}
    for entry in by_size:
        for violation in entry.violations:
            reasons.setdefault(violation.rule_name, violation.message)
    return ReportedFile(
        path=path,
        severity='error' if any(e.severity == 'error' for e in entries) else 'warn',
        size_bytes=by_size[0].size_bytes,
        reasons=[reason[:_MAX_REASON_LENGTH] for reason in reasons.values()][:_MAX_REASONS],
        removed_later=all(entry.blob.is_transient_version for entry in entries),
    )


def build_report(entries: Sequence[ReportEntry], failed: bool, policy_path: str,
                 pull_request: Optional[int] = None) -> ScanReport:
    """
    Build the report for a finished scan.

    Args:
        entries: Report entries found during the scan.
        failed: Whether the violations fail the job.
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
    return ScanReport(failed=failed, file_count=len(files), files=files[:MAX_FILES],
                      policy_path=policy_path, pull_request=pull_request)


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


def _parse_file(data: Any) -> ReportedFile:
    """Check one item of the report's `files` list."""
    if not isinstance(data, dict):
        raise ReportFormatError("each item of 'files' must be an object")
    severity = _get(data, 'severity', str)
    if severity not in _SEVERITIES:
        raise ReportFormatError(f"unknown severity {severity!r}")
    reasons = _get(data, 'reasons', list)
    if not all(isinstance(reason, str) for reason in reasons):
        raise ReportFormatError("'reasons' must be a list of strings")
    return ReportedFile(
        path=_get(data, 'path', str)[:_MAX_PATH_LENGTH],
        severity=severity,
        size_bytes=_get(data, 'size_bytes', int, optional=True),
        reasons=[reason[:_MAX_REASON_LENGTH] for reason in reasons[:_MAX_REASONS]],
        removed_later=_get(data, 'removed_later', bool),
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
    return ScanReport(
        failed=_get(data, 'failed', bool),
        file_count=max(_get(data, 'file_count', int), len(files)),
        files=files,
        policy_path=_get(data, 'policy_path', str)[:_MAX_PATH_LENGTH],
        pull_request=_get(data, 'pull_request', int, optional=True),
    )
