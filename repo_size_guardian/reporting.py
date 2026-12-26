"""
Reporting utilities for scan results.

Renders the report entries produced by the evaluator into the four surfaces
a GitHub Actions run offers: a plain-text console report (job log),
PR-annotation workflow commands, a Markdown job summary, and `GITHUB_OUTPUT`
step outputs. This module owns the entire user-facing experience of the
action; it does not decide *what* is a violation, only how to present one.
"""

import os
import sys
from collections import Counter
from dataclasses import dataclass, field
from typing import Optional, Sequence, TextIO

from .formatting import append_sentence, format_count, format_size, short_sha
from .models import ReportEntry

#: Table/annotation truncation limit for the Markdown job summary.
_STEP_SUMMARY_MAX_ROWS = 100

#: Maps a Violation.severity value to the GitHub workflow-command keyword.
#: 'warn' (a rule's `action: warn`) maps to GitHub's own 'warning' command
#: name.
_SEVERITY_TO_ANNOTATION_COMMAND = {
    'error': 'error',
    'warn': 'warning',
}

#: Appended to a file version's reason when a later commit deleted or changed
#: it (see `models.Blob.later_change`), since a reader who only looks at the
#: pull request's final state would not find it.
LATER_CHANGE_NOTES = {
    'deleted': "Deleted later, but an earlier commit still contains it.",
    'changed': "Changed later, but an earlier commit still contains this version.",
}

#: Why a scan had no rules to apply. `{0}` is the policy path, formatted as
#: inline code.
MISSING_RULES_REASONS = {
    'empty_policy': "The policy file {0} has no rules.",
    'no_policy': "There is no policy file at {0}, and no limits are set in the workflow.",
}

#: What it takes to pass, per scan mode. Says what has to change but not how:
#: which Git commands fit, and where a large file should go instead, differ
#: from one repository to the next.
_HOW_TO_FIX = {
    'history': (
        "Deleting or changing a file in a new commit isn't enough, because the "
        "earlier commit still contains it. To pass the check, rewrite the pull "
        "request's Git history so that no commit adds a file that breaks the "
        "rules."
    ),
    'diff': "Delete the files, or make them meet the rules, in a new commit.",
}


@dataclass
class ReportConfig:
    """
    Configuration controlling how a scan's results are reported.

    Attributes:
        annotate_pr: Whether to emit GitHub workflow-command annotations.
        max_annotations: Maximum number of annotations to emit; 0 means
            unlimited. Defaults to 10: GitHub's own `actions/toolkit`
            problem-matchers documentation caps annotations to 10 warnings
            + 10 errors + 10 notices *per step* (50 per job, summed across
            steps) -- and this action emits everything from a single step,
            so 10 errors/10 warnings is the real per-severity budget.
            Anything past that is dropped by GitHub itself, reportedly
            non-deterministically, and the `::notice::` line this module
            emits about the rest also competes for the notice budget. The
            job log always lists every entry. One annotation is emitted per
            report entry (a file version), not per hit.
        fail_on: The `fail_on` input: `'error'` or `'any'`.
        policy_path: The `policy_path` input.
        step_summary_path: Path to append the Markdown job summary to.
            Defaults to the `GITHUB_STEP_SUMMARY` environment variable
            (unset/empty outside of GitHub Actions, which disables it).
        github_output_path: Path to append `GITHUB_OUTPUT` step outputs to.
            Defaults to the `GITHUB_OUTPUT` environment variable (unset/empty
            outside of GitHub Actions, which disables it).
    """
    annotate_pr: bool = True
    max_annotations: int = 10
    fail_on: str = 'error'
    policy_path: str = '.github/repo-size-guardian.yml'
    step_summary_path: Optional[str] = field(
        default_factory=lambda: os.environ.get('GITHUB_STEP_SUMMARY') or None)
    github_output_path: Optional[str] = field(
        default_factory=lambda: os.environ.get('GITHUB_OUTPUT') or None)


@dataclass
class ScanStats:
    """
    What a scan covered, for reporting.

    Attributes:
        commits_scanned: Number of commits in the scanned range.
        file_changes: Number of file changes found in it, including
            deletions.
        scan_mode: `'history'` or `'diff'`.
        missing_rules: Why there was no rule to apply, as a key of
            `MISSING_RULES_REASONS`, or None if there was at least one.
    """
    commits_scanned: int = 0
    file_changes: int = 0
    scan_mode: str = 'history'
    missing_rules: Optional[str] = None


def _violation_count(entries: Sequence[ReportEntry]) -> int:
    """Total number of hits across every entry."""
    return sum(len(entry.violations) for entry in entries)


def _violating_file_count(entries: Sequence[ReportEntry]) -> int:
    """Number of distinct paths among the given entries."""
    return len({entry.path for entry in entries})


def _build_summary_text(entries: Sequence[ReportEntry], stats: ScanStats) -> str:
    """
    Build the one-line summary shared by the console report's totals line,
    the job summary's status line, and the `summary` GITHUB_OUTPUT value.

    Args:
        entries: Report entries found during the scan.
        stats: What the scan covered.

    Returns:
        E.g. `"3 violations in 2 files (2 errors, 1 warning)"`, omitting a
        severity whose count is 0; `"No violations found"`; or
        `"Nothing was checked"` if there were no rules.
    """
    if stats.missing_rules:
        return "Nothing was checked"
    if not entries:
        return "No violations found"

    severity_counts = Counter(
        violation.severity for entry in entries for violation in entry.violations)
    counts_text = ", ".join(
        format_count(severity_counts[severity], noun)
        for severity, noun in (('error', 'error'), ('warn', 'warning'))
        if severity_counts[severity])
    return "{0} in {1} ({2})".format(
        format_count(_violation_count(entries), "violation"),
        format_count(_violating_file_count(entries), "file"), counts_text)


def how_to_fix(scan_mode: str) -> str:
    """
    Explain what it takes to pass a failed check.

    Args:
        scan_mode: `'history'` or `'diff'`.

    Returns:
        Two short paragraphs, valid both as Markdown and as plain text.
    """
    return _HOW_TO_FIX[scan_mode] + "\n\nIf a file belongs here, ask a maintainer."


def warnings_note(fail_on: str) -> str:
    """
    Say whether warnings matter for the check's result.

    Args:
        fail_on: `'error'` or `'any'`.

    Returns:
        One sentence.
    """
    if fail_on == 'any':
        return "Warnings fail this check too."
    return "Warnings don't fail the check."


def _entry_reason(entry: ReportEntry) -> str:
    """
    Build the reason text shown for one report entry: its hits' messages,
    joined by "; ", the same text used for the console line, the job
    summary's Reason column, and the annotation message alike.

    A note is appended if a later commit deleted or changed this file
    version (see `LATER_CHANGE_NOTES`).

    Args:
        entry: The report entry.

    Returns:
        The reason text.
    """
    reason = "; ".join(violation.message for violation in entry.violations)
    if entry.blob.later_change:
        reason = append_sentence(reason, LATER_CHANGE_NOTES[entry.blob.later_change])
    return reason


def _entry_rule_label(entry: ReportEntry) -> str:
    """`"rule: x"`, or `"rules: x, y"` when the entry collected several hits."""
    rule_names = [violation.rule_name for violation in entry.violations]
    if len(rule_names) == 1:
        return "rule: {0}".format(rule_names[0])
    return "rules: {0}".format(", ".join(rule_names))


def _scan_counts(stats: ScanStats) -> str:
    """Build the job log's line of scan counts."""
    if stats.scan_mode == 'diff':
        template = "Commits: {0}  |  File changes in the final diff: {1}"
    else:
        template = "Commits scanned: {0}  |  File changes: {1}"
    return template.format(stats.commits_scanned, stats.file_changes)


def _scan_sentence(stats: ScanStats) -> str:
    """Build the job summary's sentence about what was scanned."""
    commits = format_count(stats.commits_scanned, "commit")
    changes = format_count(stats.file_changes, "file change")
    if stats.scan_mode == 'diff':
        return "Scanned the final diff of {0}: {1}.".format(commits, changes)
    return "Scanned {0} with {1}.".format(commits, changes)


def format_console_report(entries: Sequence[ReportEntry], stats: ScanStats) -> str:
    """
    Render a plain-text report of a scan for the job log.

    Deliberately avoids ANSI colour codes (GitHub's log viewer mangles
    them) and box-drawing characters, so it stays readable both in the
    Actions UI and in a plain terminal when run locally.

    Args:
        entries: Report entries found during the scan, in report order.
        stats: What the scan covered.

    Returns:
        The full console report as a single string, ending in a newline.
    """
    lines = [
        "Repo Size Guardian scan report",
        "=" * 32,
        _scan_counts(stats),
        "",
    ]

    for entry in entries:
        lines.append(
            "  {severity:<5}  {sha}  {path}  ({size})  {message}  [{rule_label}]".format(
                severity=entry.severity.upper(),
                sha=short_sha(entry.commit_sha),
                # A line break in a path could start a workflow command.
                path=" ".join(entry.path.splitlines()),
                size=format_size(entry.size_bytes),
                message=_entry_reason(entry),
                rule_label=_entry_rule_label(entry),
            )
        )

    if entries:
        lines.append("")
    lines.append(_build_summary_text(entries, stats))

    return "\n".join(lines) + "\n"


def _escape_markdown_cell(text: str) -> str:
    """
    Escape text so it can sit inside a single Markdown table cell.

    Args:
        text: Raw text (a path or a message), possibly containing table-
            breaking characters or newlines.

    Returns:
        Text safe to place between `|` delimiters on one table row.
    """
    return (
        text.replace('\\', '\\\\')
        .replace('|', '\\|')
        .replace('`', '\\`')
        .replace('\r\n', ' ')
        .replace('\n', ' ')
        .replace('\r', ' ')
    )


def format_step_summary(entries: Sequence[ReportEntry], stats: ScanStats,
                        config: ReportConfig, failed: bool) -> str:
    """
    Render a GitHub-flavoured Markdown job summary for a scan.

    The Commit column is left out in `scan_mode: diff`, where every entry
    would name the head commit.

    Args:
        entries: Report entries found during the scan, in report order.
        stats: What the scan covered.
        config: Reporting configuration.
        failed: Whether the violations fail the job.

    Returns:
        Markdown text intended to be appended to `GITHUB_STEP_SUMMARY`.
    """
    lines = [
        "## Repo Size Guardian",
        "",
        "**Status:** {0}  \n{1}".format(
            _build_summary_text(entries, stats), _scan_sentence(stats)),
        "",
    ]
    if stats.missing_rules:
        lines += [MISSING_RULES_REASONS[stats.missing_rules].format(
            "`{0}`".format(config.policy_path)), ""]
    if not entries:
        return "\n".join(lines) + "\n"

    if any(violation.severity == 'warn' for entry in entries for violation in entry.violations):
        lines += [warnings_note(config.fail_on), ""]

    columns = ["Severity", "File", "Size", "Commit", "Reason", "Rules"]
    if stats.scan_mode == 'diff':
        columns.remove("Commit")
    lines.append("| {0} |".format(" | ".join(columns)))
    lines.append("| {0} |".format(" | ".join(["---"] * len(columns))))
    for entry in entries[:_STEP_SUMMARY_MAX_ROWS]:
        rules = ", ".join(violation.rule_name for violation in entry.violations)
        cells = {
            "Severity": entry.severity.upper(),
            "File": "`{0}`".format(_escape_markdown_cell(entry.path)),
            "Size": format_size(entry.size_bytes),
            "Commit": "`{0}`".format(short_sha(entry.commit_sha)),
            "Reason": _escape_markdown_cell(_entry_reason(entry)),
            "Rules": "`{0}`".format(_escape_markdown_cell(rules)),
        }
        lines.append("| {0} |".format(" | ".join(cells[column] for column in columns)))
    lines.append("")

    if len(entries) > _STEP_SUMMARY_MAX_ROWS:
        lines += [
            "This table shows the first {0} of {1} results. The job log lists "
            "all of them.".format(_STEP_SUMMARY_MAX_ROWS, len(entries)),
            "",
        ]
    if failed:
        lines += ["### How to fix", "", how_to_fix(stats.scan_mode), ""]

    return "\n".join(lines) + "\n"


def _escape_annotation_message(text: str) -> str:
    """
    Escape text for use as a workflow-command *message* (the part after
    `::`). Percent must be escaped first so the later escapes' own
    percent signs are not themselves re-escaped.

    Args:
        text: Raw text.

    Returns:
        Text safe to place as a workflow-command message.
    """
    return text.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')


def _escape_annotation_property(text: str) -> str:
    """
    Escape text for use as a workflow-command *property value* (e.g. the
    `file=` value), which additionally escapes `:` and `,`.

    Args:
        text: Raw text.

    Returns:
        Text safe to place as a workflow-command property value.
    """
    escaped = _escape_annotation_message(text)
    return escaped.replace(':', '%3A').replace(',', '%2C')


def emit_annotations(entries: Sequence[ReportEntry], config: ReportConfig,
                     stream: TextIO = sys.stdout) -> None:
    """
    Emit GitHub workflow-command annotations, one per report entry.

    Annotations are file-level only (no `line=`): a historical blob from an
    older commit cannot be reliably anchored to a line in the PR's diff. An
    entry with several hits gets one annotation whose message lists every
    hit. Emits nothing if `config.annotate_pr` is False. Respects
    `config.max_annotations` (0 means unlimited, and counts entries, not
    hits); when the entry list is truncated, a final `::notice::` line says
    how many are missing and points at the job log, which has all of them.

    Each message ends with the file's size, if known: unlike the other
    reports, an annotation has no other place for it.

    Args:
        entries: Report entries found during the scan, in report order.
        config: Reporting configuration.
        stream: Stream to write workflow commands to (normally stdout, so
            the GitHub Actions runner picks them up from the job log).
    """
    if not config.annotate_pr:
        return

    total = len(entries)
    limit = config.max_annotations
    truncate = limit > 0 and total > limit
    emitted = entries[:limit] if limit > 0 else entries

    for entry in emitted:
        command = _SEVERITY_TO_ANNOTATION_COMMAND.get(entry.severity, 'error')
        file_value = _escape_annotation_property(entry.path)
        message = _entry_reason(entry)
        if entry.size_bytes is not None:
            message = append_sentence(
                message, "File size: {0}.".format(format_size(entry.size_bytes)))
        stream.write("::{0} file={1}::{2}\n".format(
            command, file_value, _escape_annotation_message(message)))

    if truncate:
        stream.write("::notice::{0}. The job log lists all of them.\n".format(
            format_count(total - limit, "more result isn't shown as an annotation",
                         "more results aren't shown as annotations")))


def emit_error_annotation(message: str, stream: TextIO = sys.stdout) -> None:
    """
    Emit a single ad-hoc GitHub ``::error::`` annotation.

    Unlike `emit_annotations` (one annotation per `ReportEntry`, with a
    `file=` property), this is for conditions that are not a violation at
    all -- a configuration error or an internal crash in main.py -- but
    that still need to surface prominently in the Actions UI rather than as
    a plain log line easy to miss inside a (typically collapsed) step.
    Reuses the same message-escaping as `emit_annotations` so a message
    containing a literal `%`, CR, or LF renders as one intact annotation
    instead of corrupting the workflow-command stream or being cut off at
    the first embedded newline.

    Args:
        message: Human-readable annotation text. May contain newlines.
        stream: Stream to write the workflow command to (normally stdout,
            so the runner picks it up from the job log).
    """
    stream.write("::error::{0}\n".format(_escape_annotation_message(message)))


def emit_warning(message: str, stream: TextIO = sys.stdout) -> None:
    """
    Emit a single ad-hoc GitHub ``::warning::`` annotation.

    Used for anything the scan wants to flag without failing the run: an
    empty configuration, MIME matching that can't work on this runner, or a
    file version whose size could not be read. Reuses the same message-
    escaping as `emit_error_annotation`.

    Args:
        message: Human-readable warning text. May contain newlines.
        stream: Stream to write the workflow command to (normally stdout).
    """
    stream.write("::warning::{0}\n".format(_escape_annotation_message(message)))


def append_to_file(path: str, content: str) -> None:
    """
    Append text to a file, degrading gracefully on failure.

    Used for the `GITHUB_STEP_SUMMARY` and `GITHUB_OUTPUT` files (which
    other steps in the same job may also write to, hence append rather than
    overwrite) as well as the job summary written for a configuration or
    internal error. Never raises: an unwritable path (e.g. a misconfigured
    environment) prints a warning to stderr instead of failing the run. A path
    that isn't valid UTF-8 is written with its odd bytes escaped.

    Args:
        path: File path to append to.
        content: Text to append.
    """
    try:
        with open(path, 'a', encoding='utf-8', errors='backslashreplace') as handle:
            handle.write(content)
    except OSError as exc:
        print(
            "repo_size_guardian: warning: could not write to '{0}': {1}".format(
                path, exc),
            file=sys.stderr,
        )


def write_github_output(entries: Sequence[ReportEntry], stats: ScanStats,
                        config: ReportConfig) -> None:
    """
    Append `violating_file_count`, `violation_count` and `summary` to the
    `GITHUB_OUTPUT` file.

    No-ops silently if `config.github_output_path` is None (e.g. running
    locally outside GitHub Actions). Only called after a scan completes, so
    these outputs are never written for a configuration or internal error.

    Args:
        entries: Report entries found during the scan.
        stats: What the scan covered.
        config: Reporting configuration.
    """
    if not config.github_output_path:
        return

    content = "violating_file_count={0}\nviolation_count={1}\nsummary={2}\n".format(
        _violating_file_count(entries), _violation_count(entries),
        _build_summary_text(entries, stats))
    append_to_file(config.github_output_path, content)


def report(entries: Sequence[ReportEntry], stats: ScanStats, config: ReportConfig,
           failed: bool, stream: TextIO = sys.stdout) -> None:
    """
    Produce the full report for a scan: console output, annotations, the
    job summary, and step outputs.

    Args:
        entries: Report entries found during the scan, in report order.
        stats: What the scan covered.
        config: Reporting configuration.
        failed: Whether the violations fail the job.
        stream: Stream for the console report and annotations (normally
            stdout).
    """
    stream.write(format_console_report(entries, stats))
    emit_annotations(entries, config, stream=stream)

    if config.step_summary_path:
        append_to_file(config.step_summary_path,
                       format_step_summary(entries, stats, config, failed))

    write_github_output(entries, stats, config)
