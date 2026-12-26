"""
Test suite for the reporting module.

Covers console report formatting, the Markdown job summary, GitHub
workflow-command annotation escaping and truncation, GITHUB_OUTPUT /
GITHUB_STEP_SUMMARY file handling (including graceful degradation), and
the report() orchestrator -- all against the `ReportEntry`/`Violation`
("hit") model, including an entry with several hits.
"""

import io
import os
import tempfile
import unittest

from repo_size_guardian.models import Blob, ReportEntry, Violation
from repo_size_guardian.reporting import (
    ReportConfig,
    ScanStats,
    emit_annotations,
    emit_error_annotation,
    emit_warning,
    format_console_report,
    format_step_summary,
    how_to_fix,
    report,
    write_github_output,
)


def make_violation(rule_name='threshold', message='File exceeds size threshold',
                   severity='error'):
    """Build a single hit for tests."""
    return Violation(rule_name=rule_name, message=message, severity=severity)


def make_entry(path='big.bin', blob_sha='a' * 40, commit_sha='c' * 40,
               status='A', size_bytes=1024, violations=None, later_change=None):
    """Build a Blob + ReportEntry pair for tests."""
    blob = Blob(path=path, blob_sha=blob_sha, commit_sha=commit_sha,
                status=status, size_bytes=size_bytes, later_change=later_change)
    return ReportEntry(blob=blob, violations=violations or [make_violation()])


def summarize(entries, stats=None, failed=True, **config):
    """Render a job summary for tests."""
    return format_step_summary(entries, stats or ScanStats(), ReportConfig(**config), failed)


class TestReportEntryShape(unittest.TestCase):
    """Sanity check that models.ReportEntry has the fields this module needs."""

    def test_entry_exposes_blob_fields(self):
        entry = make_entry()
        self.assertEqual(entry.path, 'big.bin')
        self.assertEqual(entry.commit_sha, 'c' * 40)
        self.assertEqual(entry.size_bytes, 1024)

    def test_severity_is_highest_among_violations(self):
        entry = make_entry(violations=[
            make_violation(severity='warn'), make_violation(severity='error')])
        self.assertEqual(entry.severity, 'error')

    def test_severity_is_warn_when_no_error_present(self):
        entry = make_entry(violations=[make_violation(severity='warn')])
        self.assertEqual(entry.severity, 'warn')


class TestFormatConsoleReport(unittest.TestCase):
    """Tests for format_console_report."""

    def test_no_entries_prints_clean_summary(self):
        text = format_console_report([], ScanStats(commits_scanned=5, file_changes=10))
        self.assertIn('Repo Size Guardian', text)
        self.assertIn('Commits scanned: 5  |  File changes: 10\n', text)
        self.assertIn('No violations found', text)

    def test_diff_mode_does_not_claim_to_scan_each_commit(self):
        stats = ScanStats(commits_scanned=4, file_changes=9, scan_mode='diff')
        self.assertIn('Commits: 4  |  File changes in the final diff: 9\n',
                      format_console_report([], stats))

    def test_missing_rules_are_not_reported_as_clean(self):
        text = format_console_report([], ScanStats(missing_rules='no_policy'))
        self.assertIn('Nothing was checked', text)
        self.assertNotIn('No violations found', text)

    def test_entry_line_contains_all_fields(self):
        entry = make_entry(
            path='assets/video.mp4', commit_sha='c1' * 20, size_bytes=int(4.2 * 1024 * 1024),
            violations=[make_violation(
                severity='error', rule_name='max_binary_size_kb',
                message='Binary file over the 200 KB limit')])
        stats = ScanStats(commits_scanned=1, file_changes=1)
        text = format_console_report([entry], stats)

        self.assertIn('ERROR', text)
        self.assertIn('c1c1c1c', text)  # short sha (first 7 chars)
        self.assertIn('assets/video.mp4', text)
        self.assertIn('4.2 MB', text)
        self.assertIn('Binary file over the 200 KB limit', text)
        self.assertIn('[rule: max_binary_size_kb]', text)

    def test_multiple_hits_joined_with_semicolon_and_rules_plural(self):
        entry = make_entry(violations=[
            make_violation(rule_name='r1', message='first reason'),
            make_violation(rule_name='r2', message='second reason'),
        ])
        text = format_console_report([entry], ScanStats())
        self.assertIn('first reason; second reason', text)
        self.assertIn('[rules: r1, r2]', text)

    def test_warn_severity_rendered_uppercase(self):
        entry = make_entry(violations=[make_violation(severity='warn')])
        text = format_console_report([entry], ScanStats())
        self.assertIn('WARN', text)

    def test_totals_line_matches_summary_wording(self):
        entries = [
            make_entry(path='a.bin', violations=[make_violation(severity='error')]),
            make_entry(path='b.bin', violations=[
                make_violation(severity='error'), make_violation(severity='warn')]),
        ]
        text = format_console_report(entries, ScanStats())
        self.assertIn('3 violations in 2 files (2 errors, 1 warning)', text)

    def test_missing_commit_sha_renders_placeholder_not_crash(self):
        entry = make_entry(commit_sha='')
        text = format_console_report([entry], ScanStats())
        self.assertIn('-------', text)

    def test_line_break_in_a_path_cannot_start_a_workflow_command(self):
        text = format_console_report([make_entry(path='a\n::error::b')], ScanStats())
        self.assertNotIn('\n::error::', text)

    def test_unknown_size_renders_placeholder(self):
        entry = make_entry(size_bytes=None)
        text = format_console_report([entry], ScanStats())
        self.assertIn('unknown size', text)

    def test_no_ansi_or_box_drawing_characters(self):
        entry = make_entry()
        text = format_console_report([entry], ScanStats(
            commits_scanned=1, file_changes=1))
        self.assertNotIn('\x1b', text)
        for ch in '┌┐└┘│─├┤┬┴┼║╔╗╚╝':
            self.assertNotIn(ch, text)

    def test_human_size_formatting_boundaries(self):
        cases = [
            (500, 'B'),
            (12595, 'KB'),   # ~12.3 KB
            (4404019, 'MB'),  # ~4.2 MB
        ]
        for size_bytes, unit in cases:
            entry = make_entry(size_bytes=size_bytes)
            text = format_console_report([entry], ScanStats())
            self.assertIn(unit, text)


class TestFormatStepSummary(unittest.TestCase):
    """Tests for format_step_summary."""

    def test_no_entries(self):
        self.assertEqual(
            summarize([], ScanStats(commits_scanned=2, file_changes=1), failed=False),
            '## Repo Size Guardian\n\n'
            '**Status:** No violations found  \n'
            'Scanned 2 commits with 1 file change.\n\n')

    def test_missing_rules_are_explained(self):
        cases = {
            'empty_policy': 'The policy file `p.yml` has no rules.',
            'no_policy': 'There is no policy file at `p.yml`, and no limits are set in the workflow.',
        }
        for missing_rules, reason in cases.items():
            with self.subTest(missing_rules):
                text = summarize([], ScanStats(missing_rules=missing_rules), failed=False,
                                 policy_path='p.yml')
                self.assertIn('**Status:** Nothing was checked', text)
                self.assertIn(reason, text)

    def test_table_row_contains_entry_data(self):
        entry = make_entry(
            path='notes/plan.md', size_bytes=int(612 * 1024),
            violations=[make_violation(
                severity='warn', rule_name='max_text_size_kb',
                message='Text file over the 500 KB limit')])
        text = summarize([entry])
        self.assertIn('| Severity | File | Size | Commit | Reason | Rules |\n'
                      '| --- | --- | --- | --- | --- | --- |\n'
                      '| WARN | `notes/plan.md` | 612.0 KB | `ccccccc` | '
                      'Text file over the 500 KB limit | `max_text_size_kb` |\n', text)

    def test_diff_mode_has_no_commit_column(self):
        text = summarize([make_entry()], ScanStats(
            commits_scanned=4, file_changes=9, scan_mode='diff'))
        self.assertIn('Scanned the final diff of 4 commits: 9 file changes.', text)
        self.assertIn('| Severity | File | Size | Reason | Rules |', text)
        self.assertNotIn('ccccccc', text)

    def test_table_row_lists_every_rule_and_message(self):
        entry = make_entry(violations=[
            make_violation(rule_name='r1', message='first'),
            make_violation(rule_name='r2', message='second'),
        ])
        text = summarize([entry])
        self.assertIn('first; second', text)
        self.assertIn('`r1, r2`', text)

    def test_how_to_fix_is_shown_only_when_the_check_fails(self):
        entry = make_entry(violations=[make_violation(severity='warn')])
        self.assertIn('### How to fix', summarize([entry], fail_on='any'))
        self.assertNotIn('### How to fix', summarize([entry], failed=False))

    def test_warnings_note(self):
        warning = make_entry(violations=[make_violation(severity='warn')])
        self.assertIn("Warnings don't fail the check.", summarize([warning, make_entry()]))
        self.assertIn('Warnings fail this check too.', summarize([warning], fail_on='any'))
        self.assertNotIn('Warnings', summarize([make_entry()]))

    def test_status_line_reports_counts(self):
        entries = [
            make_entry(path='a', violations=[make_violation(severity='error')]),
            make_entry(path='b', violations=[make_violation(severity='warn')]),
        ]
        self.assertIn('2 violations in 2 files (1 error, 1 warning)', summarize(entries))
        self.assertIn('1 violation in 1 file (1 error)', summarize(entries[:1]))

    def test_truncates_at_100_rows_with_overflow_line(self):
        entries = [make_entry(path='file{0}.bin'.format(i)) for i in range(105)]
        text = summarize(entries)
        row_lines = [ln for ln in text.splitlines() if ln.startswith('| ERROR')]
        self.assertEqual(len(row_lines), 100)
        self.assertIn('This table shows the first 100 of 105 results. '
                      'The job log lists all of them.', text)

    def test_exactly_100_rows_no_overflow_line(self):
        entries = [make_entry(path='file{0}.bin'.format(i)) for i in range(100)]
        text = summarize(entries)
        self.assertNotIn('This table shows', text)

    def test_pipe_and_backtick_in_path_are_escaped(self):
        entry = make_entry(path='weird|path`with`chars.bin',
                           violations=[make_violation(message='has | pipe and ` backtick')])
        text = summarize([entry])
        self.assertIn('weird\\|path\\`with\\`chars.bin', text)
        self.assertIn('has \\| pipe and \\` backtick', text)

    def test_newline_in_message_does_not_break_table_row(self):
        entry = make_entry(violations=[make_violation(message='line one\nline two\r\nline three')])
        text = summarize([entry])
        table_rows = [ln for ln in text.splitlines() if ln.startswith('| ERROR')]
        self.assertEqual(len(table_rows), 1)
        self.assertIn('line one line two line three', table_rows[0])


class TestLaterChangeNote(unittest.TestCase):
    """The note about a file version that a later commit deleted or changed."""

    def test_every_report_includes_the_note(self):
        notes = {
            'deleted': 'Deleted later, but an earlier commit still contains it.',
            'changed': 'Changed later, but an earlier commit still contains this version.',
        }
        for later_change, note in notes.items():
            with self.subTest(later_change):
                entry = make_entry(later_change=later_change)
                stream = io.StringIO()
                emit_annotations([entry], ReportConfig(), stream=stream)
                for text in (format_console_report([entry], ScanStats()), summarize([entry]),
                             stream.getvalue()):
                    self.assertIn('File exceeds size threshold. ' + note, text)

    def test_no_note_for_a_version_that_stays(self):
        text = format_console_report([make_entry()], ScanStats())
        self.assertNotIn('later', text)

    def test_reason_that_already_ends_a_sentence(self):
        entry = make_entry(later_change='deleted', violations=[make_violation(message='No media.')])
        self.assertIn('No media. Deleted later', format_console_report([entry], ScanStats()))


class TestHowToFix(unittest.TestCase):

    def test_history_mode_says_a_new_commit_is_not_enough(self):
        text = how_to_fix('history')
        self.assertIn("a new commit isn't enough", text)
        self.assertIn('Git history', text)

    def test_diff_mode_does_not_ask_to_rewrite_history(self):
        text = how_to_fix('diff')
        self.assertIn('in a new commit', text)
        self.assertNotIn('history', text)


class TestEmitAnnotations(unittest.TestCase):
    """Tests for emit_annotations, including escaping and truncation."""

    def test_error_and_warning_commands(self):
        entries = [
            make_entry(path='a.bin', violations=[
                       make_violation(severity='error', message='err msg')]),
            make_entry(path='b.bin', violations=[
                       make_violation(severity='warn', message='warn msg')]),
        ]
        stream = io.StringIO()
        emit_annotations(entries, ReportConfig(), stream=stream)
        output = stream.getvalue()
        self.assertIn('::error file=a.bin::err msg. File size: 1.0 KB.\n', output)
        self.assertIn('::warning file=b.bin::warn msg. File size: 1.0 KB.\n', output)

    def test_entry_with_several_hits_lists_every_message(self):
        entry = make_entry(violations=[
            make_violation(message='first'), make_violation(message='second')])
        stream = io.StringIO()
        emit_annotations([entry], ReportConfig(), stream=stream)
        self.assertIn('first; second', stream.getvalue())

    def test_unknown_size_is_left_out(self):
        stream = io.StringIO()
        emit_annotations([make_entry(size_bytes=None)], ReportConfig(), stream=stream)
        self.assertNotIn('File size', stream.getvalue())

    def test_annotate_pr_false_emits_nothing(self):
        entry = make_entry()
        stream = io.StringIO()
        emit_annotations([entry], ReportConfig(annotate_pr=False), stream=stream)
        self.assertEqual(stream.getvalue(), '')

    def test_message_percent_escaped_first(self):
        entry = make_entry(violations=[make_violation(message='100% done')])
        stream = io.StringIO()
        emit_annotations([entry], ReportConfig(), stream=stream)
        self.assertIn('100%25 done', stream.getvalue())

    def test_message_newline_and_cr_escaped(self):
        entry = make_entry(violations=[make_violation(message='line1\nline2\rline3')])
        stream = io.StringIO()
        emit_annotations([entry], ReportConfig(), stream=stream)
        output = stream.getvalue()
        self.assertIn('line1%0Aline2%0Dline3', output)
        self.assertNotIn('\n', output.split('::error', 1)[1].split('\n')[0])

    def test_percent_escaped_before_other_escapes_no_double_escaping(self):
        entry = make_entry(violations=[make_violation(message='literal %0A text')])
        stream = io.StringIO()
        emit_annotations([entry], ReportConfig(), stream=stream)
        output = stream.getvalue()
        self.assertIn('literal %250A text', output)

    def test_file_property_escapes_colon_and_comma(self):
        entry = make_entry(path='weird:path,name.bin')
        stream = io.StringIO()
        emit_annotations([entry], ReportConfig(), stream=stream)
        output = stream.getvalue()
        self.assertIn('file=weird%3Apath%2Cname.bin::', output)

    def test_message_does_not_escape_colon_or_comma(self):
        entry = make_entry(violations=[make_violation(message='reason: too big, sorry')])
        stream = io.StringIO()
        emit_annotations([entry], ReportConfig(), stream=stream)
        output = stream.getvalue()
        self.assertIn('::reason: too big, sorry. File size', output)

    def test_max_annotations_default_is_10(self):
        config = ReportConfig()
        self.assertEqual(config.max_annotations, 10)

    def test_exactly_max_annotations_emits_no_notice(self):
        entries = [make_entry(path='f{0}.bin'.format(i)) for i in range(50)]
        stream = io.StringIO()
        emit_annotations(entries, ReportConfig(max_annotations=50), stream=stream)
        output = stream.getvalue()
        self.assertEqual(output.count('::error'), 50)
        self.assertNotIn('::notice::', output)

    def test_one_over_max_annotations_emits_notice_for_one_suppressed(self):
        entries = [make_entry(path='f{0}.bin'.format(i)) for i in range(51)]
        stream = io.StringIO()
        emit_annotations(entries, ReportConfig(max_annotations=50), stream=stream)
        output = stream.getvalue()
        self.assertEqual(output.count('::error'), 50)
        self.assertIn("::notice::1 more result isn't shown as an annotation. "
                      'The job log lists all of them.\n', output)

    def test_max_annotations_counts_entries_not_hits(self):
        # An entry with several hits is still a single annotation.
        entry = make_entry(violations=[make_violation(), make_violation(), make_violation()])
        stream = io.StringIO()
        emit_annotations([entry], ReportConfig(max_annotations=1), stream=stream)
        self.assertEqual(stream.getvalue().count('::error'), 1)

    def test_max_annotations_zero_is_unlimited(self):
        entries = [make_entry(path='f{0}.bin'.format(i)) for i in range(200)]
        stream = io.StringIO()
        emit_annotations(entries, ReportConfig(max_annotations=0), stream=stream)
        output = stream.getvalue()
        self.assertEqual(output.count('::error'), 200)
        self.assertNotIn('::notice::', output)

    def test_no_line_anchor_in_annotations(self):
        entry = make_entry()
        stream = io.StringIO()
        emit_annotations([entry], ReportConfig(), stream=stream)
        self.assertNotIn('line=', stream.getvalue())


class TestEmitErrorAnnotation(unittest.TestCase):
    """
    Tests for emit_error_annotation: the ad-hoc ::error:: annotation used
    outside the per-entry path (config errors, internal crashes).
    """

    def test_writes_a_plain_error_annotation(self):
        stream = io.StringIO()
        emit_error_annotation('something went wrong', stream=stream)
        self.assertEqual(stream.getvalue(), '::error::something went wrong\n')

    def test_no_file_property(self):
        stream = io.StringIO()
        emit_error_annotation('oops', stream=stream)
        self.assertNotIn('file=', stream.getvalue())

    def test_reuses_the_same_message_escaping_as_emit_annotations(self):
        stream = io.StringIO()
        emit_error_annotation('100% done\nline2\rline3', stream=stream)
        output = stream.getvalue()
        self.assertEqual(output, '::error::100%25 done%0Aline2%0Dline3\n')


class TestEmitWarning(unittest.TestCase):
    """Tests for emit_warning: the ad-hoc ::warning:: annotation."""

    def test_writes_a_plain_warning_annotation(self):
        stream = io.StringIO()
        emit_warning('nothing is being enforced', stream=stream)
        self.assertEqual(stream.getvalue(), '::warning::nothing is being enforced\n')

    def test_reuses_the_same_message_escaping_as_emit_error_annotation(self):
        stream = io.StringIO()
        emit_warning('100% done\nline2', stream=stream)
        self.assertEqual(stream.getvalue(), '::warning::100%25 done%0Aline2\n')


class TestWriteGithubOutput(unittest.TestCase):
    """Tests for write_github_output, including graceful degradation."""

    def test_none_path_is_noop(self):
        write_github_output([make_entry()], ScanStats(), ReportConfig(github_output_path=None))

    def test_writes_counts_and_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'gh_output')
            entries = [
                make_entry(path='a.bin', violations=[make_violation(severity='error')]),
                make_entry(path='b.bin', violations=[make_violation(severity='warn')]),
            ]
            write_github_output(entries, ScanStats(), ReportConfig(github_output_path=path))
            with open(path) as f:
                content = f.read()
            self.assertIn('violating_file_count=2\n', content)
            self.assertIn('violation_count=2\n', content)
            summary_lines = [ln for ln in content.splitlines() if ln.startswith('summary=')]
            self.assertEqual(len(summary_lines), 1)
            self.assertIn('2 violations in 2 files', summary_lines[0])

    def test_counts_distinct_files_not_entries(self):
        # Two entries for the same path (two file versions) count as one
        # violating file, even though they add up to two hits.
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'gh_output')
            entries = [
                make_entry(path='a.txt', blob_sha='sha1', commit_sha='c1' * 20),
                make_entry(path='a.txt', blob_sha='sha2', commit_sha='c2' * 20),
            ]
            write_github_output(entries, ScanStats(), ReportConfig(github_output_path=path))
            with open(path) as f:
                content = f.read()
            self.assertIn('violating_file_count=1\n', content)
            self.assertIn('violation_count=2\n', content)

    def test_zero_entries_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'gh_output')
            write_github_output([], ScanStats(), ReportConfig(github_output_path=path))
            with open(path) as f:
                content = f.read()
            self.assertIn('violating_file_count=0\n', content)
            self.assertIn('violation_count=0\n', content)
            self.assertIn('summary=No violations found\n', content)

    def test_appends_rather_than_overwrites(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'gh_output')
            with open(path, 'w') as f:
                f.write('some_other_step_output=hello\n')
            write_github_output([make_entry()], ScanStats(), ReportConfig(github_output_path=path))
            with open(path) as f:
                content = f.read()
            self.assertIn('some_other_step_output=hello\n', content)
            self.assertIn('violation_count=1\n', content)

    def test_unwritable_path_warns_on_stderr_and_does_not_raise(self):
        bad_path = os.path.join(tempfile.gettempdir(),
                                'repo-size-guardian-does-not-exist-dir', 'gh_output')
        stderr_capture = io.StringIO()
        import sys
        original_stderr = sys.stderr
        sys.stderr = stderr_capture
        try:
            write_github_output([make_entry()], ScanStats(),
                                ReportConfig(github_output_path=bad_path))
        finally:
            sys.stderr = original_stderr
        self.assertIn('warning', stderr_capture.getvalue().lower())


class TestReportConfigDefaults(unittest.TestCase):
    """Tests for ReportConfig's environment-variable-based defaults."""

    def test_defaults_read_from_environment_at_construction(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary_path = os.path.join(tmp, 'summary.md')
            output_path = os.path.join(tmp, 'output.txt')
            old_summary = os.environ.get('GITHUB_STEP_SUMMARY')
            old_output = os.environ.get('GITHUB_OUTPUT')
            os.environ['GITHUB_STEP_SUMMARY'] = summary_path
            os.environ['GITHUB_OUTPUT'] = output_path
            try:
                config = ReportConfig()
                self.assertEqual(config.step_summary_path, summary_path)
                self.assertEqual(config.github_output_path, output_path)
            finally:
                if old_summary is None:
                    os.environ.pop('GITHUB_STEP_SUMMARY', None)
                else:
                    os.environ['GITHUB_STEP_SUMMARY'] = old_summary
                if old_output is None:
                    os.environ.pop('GITHUB_OUTPUT', None)
                else:
                    os.environ['GITHUB_OUTPUT'] = old_output

    def test_defaults_none_when_env_absent(self):
        old_summary = os.environ.pop('GITHUB_STEP_SUMMARY', None)
        old_output = os.environ.pop('GITHUB_OUTPUT', None)
        try:
            config = ReportConfig()
            self.assertIsNone(config.step_summary_path)
            self.assertIsNone(config.github_output_path)
        finally:
            if old_summary is not None:
                os.environ['GITHUB_STEP_SUMMARY'] = old_summary
            if old_output is not None:
                os.environ['GITHUB_OUTPUT'] = old_output

    def test_explicit_path_overrides_environment(self):
        os.environ['GITHUB_STEP_SUMMARY'] = '/should/not/be/used'
        try:
            config = ReportConfig(step_summary_path='/explicit/path.md')
            self.assertEqual(config.step_summary_path, '/explicit/path.md')
        finally:
            os.environ.pop('GITHUB_STEP_SUMMARY', None)


class TestReportOrchestrator(unittest.TestCase):
    """End-to-end tests for report()."""

    def test_zero_entries_end_to_end(self):
        stream = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            summary_path = os.path.join(tmp, 'summary.md')
            output_path = os.path.join(tmp, 'output.txt')
            config = ReportConfig(step_summary_path=summary_path, github_output_path=output_path)
            stats = ScanStats(commits_scanned=3, file_changes=9)

            report([], stats, config, failed=False, stream=stream)

            console_text = stream.getvalue()
            self.assertIn('No violations found', console_text)
            self.assertNotEqual(console_text.strip(), '')

            with open(summary_path) as f:
                summary_text = f.read()
            self.assertIn('No violations found', summary_text)

            with open(output_path) as f:
                output_text = f.read()
            self.assertIn('violating_file_count=0', output_text)
            self.assertIn('violation_count=0', output_text)
            self.assertIn('summary=No violations found', output_text)

    def test_with_entries_end_to_end_writes_all_four_surfaces(self):
        stream = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            summary_path = os.path.join(tmp, 'summary.md')
            output_path = os.path.join(tmp, 'output.txt')
            config = ReportConfig(step_summary_path=summary_path, github_output_path=output_path,
                                  max_annotations=50)
            stats = ScanStats(commits_scanned=1, file_changes=2)
            entries = [
                make_entry(path='a.bin', violations=[make_violation(severity='error')]),
                make_entry(path='b.md', violations=[make_violation(severity='warn')]),
            ]

            report(entries, stats, config, failed=True, stream=stream)

            console_text = stream.getvalue()
            self.assertIn('::error file=a.bin::', console_text)
            self.assertIn('::warning file=b.md::', console_text)

            with open(summary_path) as f:
                summary_text = f.read()
            self.assertIn('| Severity | File | Size | Commit | Reason | Rules |', summary_text)
            self.assertIn('### How to fix', summary_text)

            with open(output_path) as f:
                output_text = f.read()
            self.assertIn('violation_count=2', output_text)

    def test_local_run_with_no_github_env_does_not_crash(self):
        old_summary = os.environ.pop('GITHUB_STEP_SUMMARY', None)
        old_output = os.environ.pop('GITHUB_OUTPUT', None)
        try:
            stream = io.StringIO()
            config = ReportConfig()
            self.assertIsNone(config.step_summary_path)
            self.assertIsNone(config.github_output_path)
            stats = ScanStats(commits_scanned=1, file_changes=1)
            report([make_entry()], stats, config, failed=True, stream=stream)
            self.assertIn('Repo Size Guardian scan report', stream.getvalue())
        finally:
            if old_summary is not None:
                os.environ['GITHUB_STEP_SUMMARY'] = old_summary
            if old_output is not None:
                os.environ['GITHUB_OUTPUT'] = old_output

    def test_path_that_is_not_utf8(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'summary.md')
            config = ReportConfig(step_summary_path=path, github_output_path=None)
            report([make_entry(path='caf\udce9.exe')], ScanStats(), config, failed=True,
                   stream=io.StringIO())
            with open(path, encoding='utf-8') as f:
                self.assertIn('caf\\udce9.exe', f.read())

    def test_step_summary_is_appended_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary_path = os.path.join(tmp, 'summary.md')
            with open(summary_path, 'w') as f:
                f.write('# Some other step already wrote this\n')
            config = ReportConfig(step_summary_path=summary_path, github_output_path=None)
            report([make_entry()], ScanStats(), config, failed=True, stream=io.StringIO())
            with open(summary_path) as f:
                content = f.read()
            self.assertTrue(content.startswith('# Some other step already wrote this\n'))
            self.assertIn('## Repo Size Guardian', content)


if __name__ == '__main__':
    unittest.main()
