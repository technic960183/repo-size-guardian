"""
Integration tests for the main.py CLI pipeline, over real temporary git
repositories (see tests/test_base.py).

These exercise the full wiring: input/policy validation -> ref resolution ->
merge-base -> blob enumeration -> size/type augmentation -> rule evaluation
-> reporting -> exit code. Lower-level behavior of each stage (glob
matching, evaluation order, report formatting, ...) is already covered by
test_rule_engine.py/test_evaluator.py/test_reporting.py; these tests focus
on whether main.py wires the pieces together correctly, including the
policy/quick-start-input exclusivity and the exit code table (0/1/2/3).
"""

import argparse
import contextlib
import io
import json
import os
import random
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from repo_size_guardian import main as main_module
from repo_size_guardian.report_file import REPORT_FILE_ENV, parse_report
from tests.test_base import GitRepoTestBase, isolate_github_environment


def run_cli(argv):
    """
    Run the CLI's `main()` with the given args, capturing output.

    Args:
        argv: CLI arguments, excluding the program name.

    Returns:
        A `(exit_code, stdout, stderr)` tuple.
    """
    stdout = io.StringIO()
    stderr = io.StringIO()
    with mock.patch('sys.argv', ['repo-size-guardian'] + argv):
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            exit_code = main_module.main()
    return exit_code, stdout.getvalue(), stderr.getvalue()


class TestCleanAndViolatingPR(GitRepoTestBase):
    """A clean PR passes; a PR introducing an oversized binary fails."""

    def setUp(self):
        super().setUp()
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')

    def test_clean_pr_exits_zero(self):
        self.helper.commit_file('notes.txt', 'just some notes', 'Add notes')

        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--max-text-size-kb', '1000', '--max-binary-size-kb', '1000',
        ])

        self.assertEqual(exit_code, 0)
        self.assertIn('No violations found', stdout)

    def test_oversized_binary_exits_one(self):
        self.helper.create_and_commit_file(
            'big.bin', b'\x00' * (300 * 1024), 'Add oversized binary')

        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--max-binary-size-kb', '100',
        ])

        self.assertEqual(exit_code, 1)
        self.assertIn('big.bin', stdout)
        self.assertIn('ERROR', stdout)
        self.assertIn('Binary file over the 100 KB limit', stdout)


class TestDisallowExtensionsInput(GitRepoTestBase):
    """The `--disallow-extensions` quick-start input acts as a rule."""

    def setUp(self):
        super().setUp()
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')

    def test_disallowed_extension_fails_the_job(self):
        self.helper.commit_file('a.exe', 'binary-ish', 'Add an exe')

        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--disallow-extensions', 'exe, dll',
        ])

        self.assertEqual(exit_code, 1)
        self.assertIn(".exe files aren't allowed", stdout)

    def test_extension_not_in_the_list_passes(self):
        self.helper.commit_file('a.txt', 'just text', 'Add a text file')

        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--disallow-extensions', 'exe, dll',
        ])

        self.assertEqual(exit_code, 0)
        self.assertIn('No violations found', stdout)

    def test_leading_dots_and_extra_whitespace_are_tolerated(self):
        self.helper.commit_file('a.DLL', 'binary-ish', 'Add a dll')

        exit_code, _stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--disallow-extensions', '  .exe ,\t.dll  ',
        ])

        self.assertEqual(exit_code, 1)


class TestQuickStartSizeInputs(GitRepoTestBase):
    """The size inputs act as rules, whatever their magnitude."""

    def test_large_limit_is_valid(self):
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.commit_file('a.txt', 'X' * 2000, 'Add a text file')

        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--max-text-size-kb', '1048576',
        ])

        self.assertEqual(exit_code, 0)
        self.assertIn('No violations found', stdout)


class TestQuickStartRuleOrder(GitRepoTestBase):
    """
    A file matching several quick-start-input rules gets one entry that
    lists every hit, in the table's fixed order.
    """

    def test_disallowed_extension_and_oversized_reported_together(self):
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.commit_file('a.exe', 'X' * 2000, 'Add an oversized exe')

        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--disallow-extensions', 'exe',
            '--max-text-size-kb', '1',
        ])

        self.assertEqual(exit_code, 1)
        entry_line = next(
            line for line in stdout.splitlines() if 'a.exe' in line and 'ERROR' in line)
        self.assertIn(".exe files aren't allowed", entry_line)
        self.assertIn('Text file over the 1 KB limit', entry_line)
        self.assertIn('[rules: disallow_extensions, max_text_size_kb]', entry_line)


class TestPolicyAndInputsConflict(GitRepoTestBase):
    """A policy file and any quick-start input are mutually exclusive."""

    def setUp(self):
        super().setUp()
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.commit_file('more.txt', 'content', 'Add more')
        self.helper.create_file('policy.yml', "rules: []\n")

    def test_conflict_with_one_input_exits_two(self):
        exit_code, _stdout, stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--policy-path', 'policy.yml', '--max-text-size-kb', '500',
        ])
        self.assertEqual(exit_code, 2)
        self.assertIn(
            "The policy file `policy.yml` can't be used together with these "
            "inputs: `max_text_size_kb`. Remove one or the other.", stderr)

    def test_an_empty_policy_file_still_conflicts(self):
        self.helper.create_file('empty_policy.yml', '')
        exit_code, _stdout, stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--policy-path', 'empty_policy.yml', '--max-binary-size-kb', '100',
        ])
        self.assertEqual(exit_code, 2)
        self.assertIn("The policy file `empty_policy.yml` can't be used together", stderr)

    def test_message_lists_every_set_input_in_table_order(self):
        exit_code, _stdout, stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--policy-path', 'policy.yml',
            '--max-binary-size-kb', '200',
            '--disallow-extensions', 'exe',
            '--max-text-size-kb', '500',
        ])
        self.assertEqual(exit_code, 2)
        self.assertIn(
            "inputs: `disallow_extensions`, `max_text_size_kb`, `max_binary_size_kb`.", stderr)

    def test_no_conflict_when_policy_file_does_not_exist(self):
        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--policy-path', 'does-not-exist.yml', '--max-text-size-kb', '1000',
        ])
        self.assertEqual(exit_code, 0)
        self.assertIn('No violations found', stdout)

    def test_no_conflict_when_no_quick_start_input_is_set(self):
        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--policy-path', 'policy.yml',
        ])
        self.assertEqual(exit_code, 0)
        self.assertIn('Nothing was checked', stdout)

    def test_conflict_is_checked_before_any_git_work(self):
        # A base ref that cannot possibly resolve; if the conflict check
        # did not run first, this would fail with a *different* error
        # (an unresolvable ref), not the policy/inputs conflict.
        exit_code, _stdout, stderr = run_cli([
            '--base-ref', 'no-such-ref-at-all', '--head-ref', 'feature',
            '--policy-path', 'policy.yml', '--max-text-size-kb', '500',
        ])
        self.assertEqual(exit_code, 2)
        self.assertIn("can't be used together", stderr)


class TestFailOnSeverity(GitRepoTestBase):
    """fail_on=any vs fail_on=error changes the exit code for a warn-only violation."""

    def setUp(self):
        super().setUp()
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.create_file('policy.yml', (
            "rules:\n"
            "  - id: warn-on-warnme\n"
            "    match:\n"
            "      extensions: [\"warnme\"]\n"
            "    action: \"warn\"\n"
        ))
        self.helper.commit_file('thing.warnme', 'content', 'Add a .warnme file')

    def test_fail_on_error_does_not_fail_on_warn_violation(self):
        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--policy-path', 'policy.yml', '--fail-on', 'error',
        ])
        self.assertEqual(exit_code, 0)
        self.assertIn('WARN', stdout)

    def test_fail_on_any_fails_on_warn_violation(self):
        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--policy-path', 'policy.yml', '--fail-on', 'any',
        ])
        self.assertEqual(exit_code, 1)
        self.assertIn('WARN', stdout)


class TestSettingsReachTheReports(GitRepoTestBase):
    """`fail_on` and `policy_path` change what the reports say."""

    def _scan(self, policy):
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.commit_file('a.exe', 'x', 'Add an exe')
        self.helper.create_file('custom.yml', policy)
        with tempfile.TemporaryDirectory() as directory:
            summary_path = os.path.join(directory, 'summary.md')
            report_path = os.path.join(directory, 'report.json')
            env = {'GITHUB_STEP_SUMMARY': summary_path, REPORT_FILE_ENV: report_path}
            with mock.patch.dict(os.environ, env):
                run_cli(['--base-ref', 'main', '--head-ref', 'feature',
                         '--policy-path', 'custom.yml', '--fail-on', 'any'])
            with open(summary_path, encoding='utf-8') as summary, \
                    open(report_path, encoding='utf-8') as report:
                return summary.read(), parse_report(report.read())

    def test_fail_on_any(self):
        summary, report = self._scan(
            'rules:\n  - match: {extensions: [exe]}\n    action: warn\n')
        self.assertIn('Warnings fail this check too.', summary)
        self.assertEqual((report.failed, report.fail_on), (True, 'any'))

    def test_policy_path(self):
        summary, report = self._scan('rules: []\n')
        self.assertIn('The policy file `custom.yml` has no rules.', summary)
        self.assertEqual((report.policy_path, report.missing_rules),
                         ('custom.yml', 'empty_policy'))


class TestUploadReport(GitRepoTestBase):
    """A scan writes the comment action's report, pass or fail."""

    def _scan(self, *argv):
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.commit_file('a.exe', 'x', 'Add an exe')
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'report.json')
            with mock.patch.dict(os.environ, {REPORT_FILE_ENV: path}):
                exit_code, _stdout, _stderr = run_cli([
                    '--base-ref', 'main', '--head-ref', 'feature',
                    '--disallow-extensions', 'exe', *argv])
            if not os.path.exists(path):
                return exit_code, None
            with open(path, 'r', encoding='utf-8') as handle:
                return exit_code, parse_report(handle.read())

    def test_failing_scan_writes_the_report(self):
        exit_code, report = self._scan()
        self.assertEqual(exit_code, 1)
        self.assertTrue(report.failed)
        self.assertEqual([item.path for item in report.files], ['a.exe'])
        self.assertEqual(report.policy_path, '.github/repo-size-guardian.yml')

    def test_report_says_when_there_were_no_rules(self):
        _exit_code, report = self._scan('--disallow-extensions', '')
        self.assertEqual(report.missing_rules, 'no_policy')

    def test_turned_off(self):
        self.assertEqual(self._scan('--upload-report', 'false'), (1, None))


class TestStopRule(GitRepoTestBase):
    """A policy `stop` rule excludes a file from every rule listed after it."""

    def test_stop_rule_excludes_a_file_a_later_rule_would_flag(self):
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.create_file('policy.yml', (
            "rules:\n"
            "  - id: skip-vendor\n"
            "    match: {globs: [\"vendor/**\"]}\n"
            "    action: stop\n"
            "  - id: no-exe\n"
            "    match: {extensions: [\"exe\"]}\n"
            "    action: error\n"
        ))
        self.helper.commit_file('vendor/a.exe', 'binary-ish', 'Add a vendored exe')

        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--policy-path', 'policy.yml',
        ])
        self.assertEqual(exit_code, 0)
        self.assertIn('No violations found', stdout)


class TestTransientPolicyRule(GitRepoTestBase):
    """A `match: {transient: true}` policy rule catches a file added and
    removed again within the same PR, end to end through the CLI."""

    def setUp(self):
        super().setUp()
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.create_file('policy.yml', (
            "rules:\n"
            "  - id: no-transient-files\n"
            "    match: {transient: true}\n"
            "    action: error\n"
        ))

    def test_added_then_deleted_file_fails_the_job(self):
        self.helper.commit_file('scratch.txt', 'temporary content', 'Add scratch')
        self.helper.delete_file('scratch.txt', 'Remove scratch again')

        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--policy-path', 'policy.yml',
        ])

        self.assertEqual(exit_code, 1)
        self.assertIn('scratch.txt', stdout)
        self.assertIn("Matches the rule 'no-transient-files'", stdout)

    def test_report_says_an_earlier_commit_still_contains_it(self):
        self.helper.commit_file('scratch.txt', 'temporary content', 'Add scratch')
        self.helper.delete_file('scratch.txt', 'Remove scratch again')

        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--policy-path', 'policy.yml',
        ])

        self.assertEqual(exit_code, 1)
        self.assertIn(
            'Deleted later, but an earlier commit still contains it.', stdout)

    def test_a_file_that_stays_passes(self):
        self.helper.commit_file('keep.txt', 'stays around', 'Add a file that stays')

        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--policy-path', 'policy.yml',
        ])

        self.assertEqual(exit_code, 0)
        self.assertIn('No violations found', stdout)


class TestScanModeHistoryVsDiff(GitRepoTestBase):
    """
    history mode catches a blob added and then deleted within the PR;
    diff mode does not. This is the tool's entire reason to exist.
    """

    def setUp(self):
        super().setUp()
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.create_and_commit_file(
            'big.bin', b'\x00' * (300 * 1024), 'Add oversized binary')
        self.helper.delete_file('big.bin', 'Remove it again')

    def test_history_mode_catches_transient_blob(self):
        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--scan-mode', 'history', '--max-binary-size-kb', '100',
        ])
        self.assertEqual(exit_code, 1)
        self.assertIn('big.bin', stdout)

    def test_diff_mode_misses_transient_blob(self):
        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--scan-mode', 'diff', '--max-binary-size-kb', '100',
        ])
        self.assertEqual(exit_code, 0)
        self.assertIn('No violations found', stdout)


class TestOldestFirstDedupeOrdering(GitRepoTestBase):
    """
    evaluate_blobs keeps the FIRST occurrence of a (blob_sha, path) pair and
    does not sort; main.py must feed it blobs oldest-commit-first (list_commits
    is newest-first) so "first occurrence" means "earliest in history".
    """

    def test_dedupe_keeps_earliest_commit(self):
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')

        oversized = 'X' * 2000  # ~1.95 KB, over a 1 KB threshold
        small = 'y'

        first_sha = self.helper.commit_file('file.txt', oversized, 'Introduce oversized content')
        self.helper.commit_file('file.txt', small, 'Shrink it')
        self.helper.commit_file('file.txt', oversized, 'Restore the exact same oversized content')

        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--max-text-size-kb', '1',
        ])

        self.assertEqual(exit_code, 1)
        # Exactly one violation should be reported (deduped on (blob_sha,
        # path)), and it must be attributed to the EARLIEST commit that
        # introduced that content, not the later one that happens to
        # restore identical (and therefore identically-SHA'd) content.
        violation_lines = [
            line for line in stdout.splitlines()
            if 'file.txt' in line and line.strip().startswith(('ERROR', 'WARN'))
        ]
        self.assertEqual(len(violation_lines), 1)
        self.assertIn(first_sha[:7], violation_lines[0])

    def test_dedupe_disabled_reports_every_occurrence(self):
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')

        oversized = 'X' * 2000
        small = 'y'

        self.helper.commit_file('file.txt', oversized, 'Introduce oversized content')
        self.helper.commit_file('file.txt', small, 'Shrink it')
        self.helper.commit_file('file.txt', oversized, 'Restore the exact same oversized content')

        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--max-text-size-kb', '1', '--dedupe-blobs', 'false',
        ])

        self.assertEqual(exit_code, 1)
        violation_lines = [
            line for line in stdout.splitlines()
            if 'file.txt' in line and line.strip().startswith(('ERROR', 'WARN'))
        ]
        self.assertEqual(len(violation_lines), 2)


class TestShallowClonePreflight(unittest.TestCase):
    """A shallow clone fails fast with exit code 2 and an actionable message."""

    def setUp(self):
        isolate_github_environment(self)
        self.original_cwd = os.getcwd()
        self.source_dir = tempfile.mkdtemp()
        self.shallow_dir = tempfile.mkdtemp()

        def run_git(cwd, *args):
            subprocess.run(['git'] + list(args), cwd=cwd, capture_output=True,
                           text=True, check=True)

        run_git(self.source_dir, 'init', '-q', '--initial-branch=main')
        run_git(self.source_dir, 'config', 'user.name', 'Test User')
        run_git(self.source_dir, 'config', 'user.email', 'test@example.com')
        with open(os.path.join(self.source_dir, 'a.txt'), 'w') as handle:
            handle.write('one')
        run_git(self.source_dir, 'add', 'a.txt')
        run_git(self.source_dir, 'commit', '-q', '-m', 'one')
        with open(os.path.join(self.source_dir, 'a.txt'), 'w') as handle:
            handle.write('two')
        run_git(self.source_dir, 'add', 'a.txt')
        run_git(self.source_dir, 'commit', '-q', '-m', 'two')

        subprocess.run(
            ['git', 'clone', '-q', '--depth', '1', 'file://' + self.source_dir, self.shallow_dir],
            capture_output=True, text=True, check=True,
        )
        os.chdir(self.shallow_dir)

    def tearDown(self):
        os.chdir(self.original_cwd)
        shutil.rmtree(self.source_dir, ignore_errors=True)
        shutil.rmtree(self.shallow_dir, ignore_errors=True)

    def test_shallow_clone_exits_two_with_actionable_message(self):
        exit_code, _stdout, stderr = run_cli(['--base-ref', 'HEAD~1', '--head-ref', 'HEAD'])
        self.assertEqual(exit_code, 2)
        self.assertIn('fetch-depth: 0', stderr)
        self.assertIn('full history', stderr)

    def test_shallow_clone_emits_error_annotation_without_bug_wording(self):
        # A shallow clone is a configuration mistake (missing
        # fetch-depth: 0), not a bug in this tool -- it must get the
        # ::error:: annotation treatment but not the internal-error wording.
        exit_code, stdout, _stderr = run_cli(['--base-ref', 'HEAD~1', '--head-ref', 'HEAD'])
        self.assertEqual(exit_code, 2)
        self.assertIn('::error::', stdout)
        annotation_line = next(
            line for line in stdout.splitlines() if line.startswith('::error::'))
        self.assertIn('fetch-depth', annotation_line)
        self.assertNotIn('bug', annotation_line.lower())
        self.assertNotIn('repo-size-guardian/issues', annotation_line)

    def test_shallow_clone_writes_a_configuration_error_job_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary_path = os.path.join(tmp, 'summary.md')
            with mock.patch.dict(os.environ, {'GITHUB_STEP_SUMMARY': summary_path}):
                exit_code, _stdout, _stderr = run_cli(
                    ['--base-ref', 'HEAD~1', '--head-ref', 'HEAD'])
            self.assertEqual(exit_code, 2)
            with open(summary_path, encoding='utf-8') as handle:
                summary = handle.read()
            self.assertIn('## Repo Size Guardian', summary)
            self.assertIn('**Status:** Configuration error', summary)
            self.assertIn('fetch-depth: 0', summary)
            self.assertIn('fetch-depth: 0\n\nThis is a problem with the repo-size-guardian setup',
                          summary)


class TestMalformedPolicy(GitRepoTestBase):
    """A malformed policy file is a configuration error: exit code 2."""

    def test_malformed_policy_exits_two(self):
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.commit_file('more.txt', 'content', 'Add more')
        self.helper.create_file('bad_policy.yml', 'not_a_real_key: [unterminated\n')

        exit_code, _stdout, stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--policy-path', 'bad_policy.yml',
        ])

        self.assertEqual(exit_code, 2)
        self.assertIn('bad_policy.yml', stderr)

    def test_malformed_policy_is_checked_before_any_git_work(self):
        # No commits at all yet, and a nonsensical base ref: if policy
        # validation did not run first, this would fail on ref resolution
        # instead of the malformed policy.
        self.helper.create_file('bad_policy.yml', 'rules: [unterminated\n')
        exit_code, _stdout, stderr = run_cli([
            '--base-ref', 'no-such-ref', '--head-ref', 'HEAD',
            '--policy-path', 'bad_policy.yml',
        ])
        self.assertEqual(exit_code, 2)
        self.assertIn('bad_policy.yml', stderr)

    def test_malformed_policy_produces_no_violation_output(self):
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.commit_file('more.txt', 'content', 'Add more')
        self.helper.create_file('bad_policy.yml', 'rules: [unterminated\n')

        with tempfile.TemporaryDirectory() as tmp:
            output_path = os.path.join(tmp, 'gh_output')
            open(output_path, 'w', encoding='utf-8').close()
            with mock.patch.dict(os.environ, {'GITHUB_OUTPUT': output_path}):
                exit_code, _stdout, _stderr = run_cli([
                    '--base-ref', 'main', '--head-ref', 'feature',
                    '--policy-path', 'bad_policy.yml',
                ])
            self.assertEqual(exit_code, 2)
            with open(output_path, encoding='utf-8') as handle:
                self.assertEqual(handle.read(), '')


class TestEmptyConfigWarning(GitRepoTestBase):
    """No policy and no quick-start inputs -> a prominent warning, but exit 0."""

    def test_empty_config_warns_but_does_not_fail(self):
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.commit_file('more.txt', 'content', 'Add more')

        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
        ])

        self.assertEqual(exit_code, 0)
        self.assertIn('::warning::', stdout)
        self.assertIn('Nothing was checked: there is no policy file at', stdout)

    def test_configured_thresholds_suppress_the_warning(self):
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.commit_file('more.txt', 'content', 'Add more')

        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--max-text-size-kb', '1000',
        ])

        self.assertEqual(exit_code, 0)
        self.assertNotIn('::warning::', stdout)

    def test_disallow_extensions_alone_suppresses_the_warning(self):
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.commit_file('more.txt', 'content', 'Add more')

        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--disallow-extensions', 'exe',
        ])

        self.assertEqual(exit_code, 0)
        self.assertNotIn('::warning::', stdout)

    def test_policy_file_with_rules_suppresses_the_warning(self):
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.commit_file('more.txt', 'content', 'Add more')
        self.helper.create_file('policy.yml', (
            "rules:\n  - match: {extensions: [\"exe\"]}\n    action: error\n"
        ))

        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--policy-path', 'policy.yml',
        ])

        self.assertEqual(exit_code, 0)
        self.assertNotIn('::warning::', stdout)

    def test_policy_file_with_no_rules_still_warns(self):
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.commit_file('more.txt', 'content', 'Add more')
        self.helper.create_file('policy.yml', "rules: []\n")

        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--policy-path', 'policy.yml',
        ])

        self.assertEqual(exit_code, 0)
        self.assertIn('::warning::', stdout)
        self.assertIn('Nothing was checked: the policy file `policy.yml` has no rules.', stdout)


class TestResolveRefs(unittest.TestCase):
    """Unit tests for the ref-resolution priority chain (no git repo needed)."""

    def _args(self, base_ref=None, head_ref=None):
        return argparse.Namespace(base_ref=base_ref, head_ref=head_ref)

    def test_explicit_cli_args_win(self):
        event = {'pull_request': {'base': {'sha': 'eventbase'}, 'head': {'sha': 'eventhead'}}}
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as handle:
            json.dump(event, handle)
            event_path = handle.name
        try:
            env = {'GITHUB_EVENT_PATH': event_path, 'GITHUB_BASE_REF': 'main'}
            with mock.patch.dict(os.environ, env, clear=True):
                base, head = main_module.resolve_refs(
                    self._args(base_ref='cli-base', head_ref='cli-head'))
            self.assertEqual(base, 'cli-base')
            self.assertEqual(head, 'cli-head')
        finally:
            os.unlink(event_path)

    def test_event_path_used_when_no_cli_args(self):
        event = {'pull_request': {'base': {'sha': 'eventbase'}, 'head': {'sha': 'eventhead'}}}
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as handle:
            json.dump(event, handle)
            event_path = handle.name
        try:
            env = {'GITHUB_EVENT_PATH': event_path}
            with mock.patch.dict(os.environ, env, clear=True):
                base, head = main_module.resolve_refs(self._args())
            self.assertEqual(base, 'eventbase')
            self.assertEqual(head, 'eventhead')
        finally:
            os.unlink(event_path)

    def _resolve_base_with_event(self, base_branch_exists):
        event = {'pull_request': {'base': {'sha': 'eventbase'}, 'head': {'sha': 'eventhead'}}}
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as handle:
            json.dump(event, handle)
        self.addCleanup(os.unlink, handle.name)
        env = {'GITHUB_EVENT_PATH': handle.name, 'GITHUB_BASE_REF': 'develop'}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(main_module, 'git_cat_file_exists',
                                  return_value=base_branch_exists):
            return main_module.resolve_refs(self._args())

    def test_base_branch_wins_over_event_sha(self):
        self.assertEqual(self._resolve_base_with_event(True), ('origin/develop', 'eventhead'))

    def test_event_sha_used_when_base_branch_is_not_in_checkout(self):
        self.assertEqual(self._resolve_base_with_event(False), ('eventbase', 'eventhead'))

    def test_malformed_event_file_falls_through(self):
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as handle:
            handle.write('{not valid json')
            event_path = handle.name
        try:
            env = {'GITHUB_EVENT_PATH': event_path, 'GITHUB_BASE_REF': 'develop'}
            with mock.patch.dict(os.environ, env, clear=True):
                base, head = main_module.resolve_refs(self._args())
            self.assertEqual(base, 'origin/develop')
            self.assertEqual(head, 'HEAD')
        finally:
            os.unlink(event_path)

    def test_event_without_pull_request_falls_through(self):
        event = {'ref': 'refs/heads/main'}
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as handle:
            json.dump(event, handle)
            event_path = handle.name
        try:
            env = {'GITHUB_EVENT_PATH': event_path, 'GITHUB_BASE_REF': 'develop'}
            with mock.patch.dict(os.environ, env, clear=True):
                base, head = main_module.resolve_refs(self._args())
            self.assertEqual(base, 'origin/develop')
            self.assertEqual(head, 'HEAD')
        finally:
            os.unlink(event_path)

    def test_missing_event_path_falls_through_to_origin_base_ref(self):
        with mock.patch.dict(os.environ, {'GITHUB_BASE_REF': 'develop'}, clear=True):
            base, head = main_module.resolve_refs(self._args())
        self.assertEqual(base, 'origin/develop')
        self.assertEqual(head, 'HEAD')

    def test_unresolvable_base_ref_raises(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(main_module.ConfigError):
                main_module.resolve_refs(self._args())

    def test_non_pull_request_event_names_the_event_in_the_error(self):
        # This tool is PR-only by design; the most common way to hit this
        # path is `on: push` (or another trigger) instead of
        # `on: pull_request`. The error should say so explicitly rather
        # than a generic "couldn't resolve a ref" message.
        with mock.patch.dict(os.environ, {'GITHUB_EVENT_NAME': 'push'}, clear=True):
            with self.assertRaises(main_module.ConfigError) as caught:
                main_module.resolve_refs(self._args())
        message = str(caught.exception)
        self.assertIn('pull_request', message)
        self.assertIn('the push event', message)
        self.assertIn('on: pull_request', message)

    def test_without_an_event_the_error_names_the_command_line_option(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(main_module.ConfigError) as caught:
                main_module.resolve_refs(self._args())
        self.assertIn('`--base-ref`', str(caught.exception))


class TestNonPullRequestEventCli(GitRepoTestBase):
    """
    End-to-end: running the CLI with no explicit refs on a non-pull_request
    event must exit 2 with a message naming the actual triggering event,
    not a generic "couldn't resolve a ref" failure.
    """

    def test_push_event_exits_two_with_actionable_message(self):
        self.helper.commit_file('README.md', 'hello', 'Base commit')

        with mock.patch.dict(os.environ, {'GITHUB_EVENT_NAME': 'push'}):
            exit_code, _stdout, stderr = run_cli(['--max-text-size-kb', '1000'])

        self.assertEqual(exit_code, 2)
        self.assertIn('pull_request', stderr)
        self.assertIn('the push event', stderr)


class TestBoolean(unittest.TestCase):
    """Boolean inputs arrive as strings and must be parsed as such."""

    parse = staticmethod(main_module._boolean('dedupe_blobs'))

    def test_true_like_values(self):
        for value in ('true', 'True', 'TRUE', '1', 'yes', 'YES'):
            self.assertIs(self.parse(value), True, msg=value)

    def test_false_like_values(self):
        for value in ('false', 'False', 'FALSE', '0', 'no', 'NO'):
            self.assertIs(self.parse(value), False, msg=value)


class TestExtensionList(unittest.TestCase):
    """`disallow_extensions` splits on commas and/or whitespace."""

    def test_separators(self):
        for value in ('exe,dll', 'exe, dll', 'exe   dll', ' , exe ,, dll ,'):
            self.assertEqual(main_module._extension_list(value), ['exe', 'dll'], msg=value)

    def test_leading_dots_preserved_for_later_matching(self):
        # matches_extension itself is dot-insensitive; the split just keeps
        # whatever was written.
        self.assertEqual(main_module._extension_list('.exe, .dll'), ['.exe', '.dll'])

    def test_empty_value_is_not_set(self):
        self.assertEqual(main_module._extension_list(''), [])


class TestDiffModeUsesMergeBase(GitRepoTestBase):
    """
    diff mode must diff MERGE-BASE..head, not base-tip..head.

    A two-tree diff of the base branch tip against the PR head also reports
    every file the base branch changed after the PR branched: those files
    differ between the two trees even though the PR never touched them, and
    the PR-side (older) blob would be attributed to the PR. That is a false
    positive that blocks somebody's PR over a file they did not write --
    the most expensive possible failure mode for this tool. GitHub's own
    "Files changed" view uses the three-dot/merge-base diff for the same
    reason.
    """

    def setUp(self):
        super().setUp()
        # Base commit carries a large binary.
        self.helper.create_and_commit_file(
            'data.bin', b'\x00' * (300 * 1024), 'Base commit with big data.bin')
        self.helper.create_branch('feature')
        # The PR touches only notes.txt.
        self.helper.commit_file('notes.txt', 'just some notes', 'PR adds notes')
        # Meanwhile the base branch moves on and shrinks data.bin.
        self.helper.checkout('main')
        self.helper.create_and_commit_file('data.bin', b'\x00', 'Base shrinks data.bin')
        self.helper.checkout('feature')

    def test_diff_mode_does_not_report_a_file_only_base_changed(self):
        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--scan-mode', 'diff', '--max-binary-size-kb', '100',
        ])
        self.assertNotIn('data.bin', stdout)
        self.assertEqual(exit_code, 0)

    def test_diff_mode_does_not_report_a_file_only_added_on_base(self):
        self.helper.checkout('main')
        self.helper.create_and_commit_file(
            'base_only.bin', b'\x01' * (400 * 1024), 'Base adds another big file')
        self.helper.checkout('feature')
        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--scan-mode', 'diff', '--max-binary-size-kb', '100',
        ])
        self.assertNotIn('base_only.bin', stdout)
        self.assertEqual(exit_code, 0)

    def test_diff_mode_still_reports_a_file_the_pr_added(self):
        # Guard against over-correcting the fix into a false negative.
        self.helper.create_and_commit_file(
            'pr_added.bin', b'\x02' * (500 * 1024), 'PR adds a big file')
        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--scan-mode', 'diff', '--max-binary-size-kb', '100',
        ])
        self.assertEqual(exit_code, 1)
        self.assertIn('pr_added.bin', stdout)

    def test_history_mode_is_unaffected_by_an_advanced_base(self):
        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--scan-mode', 'history', '--max-binary-size-kb', '100',
        ])
        self.assertNotIn('data.bin', stdout)
        self.assertEqual(exit_code, 0)


class TestHistoryModeIgnoresBaseBranchFiles(GitRepoTestBase):
    """
    A file version counts against a PR only if the PR's commits introduce it
    and it is not already in the base branch's history, however the two
    branches have been merged into each other.
    """

    def _scan(self, *argv):
        exit_code, stdout, stderr = run_cli(['--disallow-extensions', 'bin', *argv])
        self.assertEqual(stderr, '')
        return exit_code, stdout

    def _merge_newer_main_into_pr(self):
        """Branch off main, advance main, merge it; return main's old commit."""
        old_main = self.helper.commit_file('base.txt', 'base', 'Base commit')
        self.helper.create_branch('pr')
        self.helper.commit_file('mine.txt', 'mine', 'Add mine')
        self.helper.checkout('main')
        self.helper.commit_file('main.bin', 'main', 'Add main.bin')
        self.helper.checkout('pr')
        self.helper.merge_branch('main', 'Merge main')
        return old_main

    def test_base_branch_merged_into_pr(self):
        self._merge_newer_main_into_pr()
        exit_code, stdout = self._scan('--base-ref', 'main', '--head-ref', 'pr')
        self.assertIn('Commits scanned: 2  |  File changes: 1\n', stdout)
        self.assertEqual(exit_code, 0)

    def test_event_base_sha_older_than_the_merged_base_branch(self):
        old_main = self._merge_newer_main_into_pr()
        self.helper.run_git('update-ref', 'refs/remotes/origin/main', 'main')
        head_sha = self.helper.run_git('rev-parse', 'pr').stdout.strip()
        event = {'pull_request': {'base': {'sha': old_main}, 'head': {'sha': head_sha}}}
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as handle:
            json.dump(event, handle)
        self.addCleanup(os.unlink, handle.name)

        env = {'GITHUB_EVENT_PATH': handle.name, 'GITHUB_BASE_REF': 'main'}
        with mock.patch.dict(os.environ, env):
            exit_code, stdout = self._scan()
        self.assertIn('Commits scanned: 2  |  File changes: 1\n', stdout)
        self.assertEqual(exit_code, 0)

    def test_same_branch_merged_into_both_sides(self):
        self.helper.commit_file('base.txt', 'base', 'Base commit')
        self.helper.run_git('branch', 'x')
        self.helper.commit_file('main.bin', 'main', 'Add main.bin')
        self.helper.create_branch('pr')
        self.helper.commit_file('mine.txt', 'mine', 'Add mine')
        self.helper.checkout('x')
        self.helper.commit_file('x.bin', 'x', 'Add x.bin')
        for branch in ('pr', 'main'):
            self.helper.checkout(branch)
            self.helper.merge_branch('x', 'Merge x')
        merge_bases = self.helper.run_git('merge-base', '--all', 'main', 'pr').stdout.split()
        self.assertEqual(len(merge_bases), 2)

        exit_code, stdout = self._scan('--base-ref', 'main', '--head-ref', 'pr')
        self.assertIn('Commits scanned: 2  |  File changes: 1\n', stdout)
        self.assertEqual(exit_code, 0)

    def _build_random_history(self, rng, prefix):
        """
        Grow branches `<prefix>-main`, `-pr` and `-x` from one root with
        random commits and merges, and return the first two.

        A merge takes each file from either parent, and sometimes writes a
        new version, as a conflict resolution does. Every write has unique
        content, so a blob SHA identifies one file version. The history is
        written with a single `git fast-import`, which keeps many histories
        affordable.
        """
        stream = []
        commit_count = 0

        def commit(branch, tree, *parents):
            nonlocal commit_count
            commit_count += 1
            stream.extend([f'commit refs/heads/{prefix}-{branch}', f'mark :{commit_count}',
                           f'committer Test <test@example.com> {1700000000 + commit_count} +0000',
                           'data 0'])
            stream.extend(f'{"merge" if index else "from"} :{mark}'
                          for index, mark in enumerate(parents))
            stream.append('deleteall')
            for path, content in sorted(tree.items()):
                stream.extend([f'M 100644 inline {path}', f'data {len(content)}', content])
            return commit_count, tree

        def write(tree):
            tree[f'file{rng.randrange(4)}.txt'] = f'{prefix} version {commit_count}'

        root = commit('main', {'file0.txt': f'{prefix} base'})
        tips = {'main': root, 'pr': root, 'x': root}
        for _step in range(12):
            branch, other = rng.sample(sorted(tips), 2)
            (mark, tree), (other_mark, other_tree) = tips[branch], tips[other]
            if rng.random() < 0.5:
                tree = dict(tree)
                write(tree)
                if rng.random() < 0.2:
                    del tree[rng.choice(sorted(tree))]
                tips[branch] = commit(branch, tree, mark)
            elif mark != other_mark:
                merged = {}
                for path in sorted({*tree, *other_tree}):
                    source = rng.choice([tree, other_tree])
                    if path in source:
                        merged[path] = source[path]
                if rng.random() < 0.3:
                    write(merged)
                tips[branch] = commit(branch, merged, mark, other_mark)
        for branch, (mark, _tree) in tips.items():
            stream.extend([f'reset refs/heads/{prefix}-{branch}', f'from :{mark}', ''])

        subprocess.run(['git', 'fast-import', '--quiet', '--force'],
                       input='\n'.join(stream) + '\n', text=True, check=True)
        return f'{prefix}-main', f'{prefix}-pr'

    def _blobs_in_history(self, ref):
        objects = self.helper.run_git('rev-list', '--objects', ref).stdout.splitlines()
        return {line.split(' ')[0] for line in objects if line.endswith('.txt')}

    def test_random_histories_match_git(self):
        for seed in range(40):
            with self.subTest(seed=seed):
                base, head = self._build_random_history(random.Random(seed), f'seed{seed}')
                merge_base = main_module.get_merge_base(base, head)
                blobs, _commits = main_module._collect_blobs(
                    'history', base, merge_base, head, head)
                self.assertEqual(
                    {blob.blob_sha for blob in blobs if not blob.is_deleted},
                    self._blobs_in_history(head) - self._blobs_in_history(base))


class TestCommitsScannedCount(GitRepoTestBase):
    """
    "Commits scanned" is the user's main sanity check that the action looked
    at the range they expected, so it must count the commits in the range,
    not just the ones that happened to touch a file.
    """

    def test_counts_commits_with_no_file_changes(self):
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.commit_file('a.txt', 'a', 'Commit 1')
        self.helper.run_git('commit', '--allow-empty', '-m', 'Empty commit')
        self.helper.commit_file('b.txt', 'b', 'Commit 3')

        _exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--max-text-size-kb', '1000',
        ])
        self.assertIn('Commits scanned: 3', stdout)

    def test_diff_mode_reports_the_real_commit_count(self):
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.commit_file('a.txt', 'a', 'Commit 1')
        self.helper.commit_file('b.txt', 'b', 'Commit 2')

        _exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--scan-mode', 'diff', '--max-text-size-kb', '1000',
        ])
        self.assertIn('Commits: 2  |', stdout)


class TestReportOrdering(GitRepoTestBase):
    """
    Blobs are fed oldest-commit-first for dedupe, but the files *within* one
    commit must keep their natural (git diff, path-sorted) order rather than
    being reversed along with the commits.
    """

    def test_files_within_a_commit_keep_their_order(self):
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.create_file('a.txt', 'X' * 2000)
        self.helper.create_file('b.txt', 'X' * 3000)
        self.helper.run_git('add', 'a.txt', 'b.txt')
        self.helper.run_git('commit', '-m', 'Add both in one commit')
        self.helper.commit_file('c.txt', 'X' * 4000, 'Add c later')

        _exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--max-text-size-kb', '1',
        ])
        order = [line.split()[2] for line in stdout.splitlines()
                 if line.strip().startswith(('ERROR', 'WARN'))]
        self.assertEqual(order, ['a.txt', 'b.txt', 'c.txt'])


class TestNoMergeBase(GitRepoTestBase):
    """Unrelated histories produce a config error with an actionable message."""

    def test_unrelated_histories_exit_two_with_clear_message(self):
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_orphan_branch('unrelated')
        self.helper.commit_file('other.txt', 'other', 'Unrelated root commit')

        exit_code, stdout, stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'unrelated',
        ])
        self.assertEqual(exit_code, 2)
        self.assertNotIn('ask a maintainer', stdout)
        self.assertIn('`main` and `unrelated` have no commit in common', stderr)


class TestMissingCommitInCheckout(GitRepoTestBase):
    """
    A PR head (or base) SHA named in the event payload but absent from
    this checkout -- e.g. a stale `refs/pull/N/merge` ref after a push
    that conflicts with the base branch -- gets a specific, correctly
    targeted message. `git merge-base` alone fails the same way it would
    for genuinely unrelated histories.
    """

    def _run_with_event(self, base_sha, head_sha):
        event = {'pull_request': {
            'base': {'sha': base_sha},
            'head': {'sha': head_sha},
        }}
        # Deliberately not under self.test_dir: tearDown's rmtree of that
        # directory runs before addCleanup callbacks, which would make the
        # unlink below fail with FileNotFoundError.
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as handle:
            json.dump(event, handle)
            event_path = handle.name
        self.addCleanup(os.unlink, event_path)

        with mock.patch.dict(os.environ, {'GITHUB_EVENT_PATH': event_path}, clear=False):
            return run_cli([])

    def test_missing_head_sha_asks_the_author_to_push(self):
        base_sha = self.helper.commit_file('README.md', 'hello', 'Base commit')
        missing_head_sha = 'f' * 40  # syntactically valid, never committed

        exit_code, stdout, stderr = self._run_with_event(base_sha, missing_head_sha)

        self.assertEqual(exit_code, 2)
        self.assertIn(f"The commit to scan, `{missing_head_sha}`, isn't in this checkout", stderr)
        self.assertIn('Resolve any conflicts', stderr)
        self.assertIn('::error::', stdout)
        # The author can fix this one, so it must not blame the setup.
        self.assertNotIn('ask a maintainer', stdout)

    def test_pull_request_target_is_a_setup_problem(self):
        base_sha = self.helper.commit_file('README.md', 'hello', 'Base commit')
        with mock.patch.dict(os.environ, {'GITHUB_EVENT_NAME': 'pull_request_target'}):
            exit_code, stdout, stderr = self._run_with_event(base_sha, 'f' * 40)
        self.assertEqual(exit_code, 2)
        self.assertIn('Use `on: pull_request`.', stderr)
        self.assertIn('ask a maintainer', stdout)

    def test_missing_base_sha(self):
        head_sha = self.helper.commit_file('README.md', 'hello', 'Head commit')
        missing_base_sha = 'e' * 40  # syntactically valid, never committed

        exit_code, stdout, stderr = self._run_with_event(missing_base_sha, head_sha)

        self.assertEqual(exit_code, 2)
        self.assertIn(f"The base commit, `{missing_base_sha}`, isn't in this checkout", stderr)
        self.assertIn('ask a maintainer', stdout)

    def test_wrong_input_is_named(self):
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        for argv, name in ((['--base-ref', 'mian'], 'base_ref'),
                           (['--base-ref', 'main', '--head-ref', 'mian'], 'head_ref')):
            exit_code, _stdout, stderr = run_cli(argv)
            self.assertEqual(exit_code, 2)
            self.assertIn(f"`{name}` is set to `mian`, which isn't in this checkout", stderr)


class TestNotARepository(unittest.TestCase):
    """Running without a checkout says to add one."""

    def test_missing_checkout(self):
        isolate_github_environment(self)
        original_cwd = os.getcwd()
        self.addCleanup(os.chdir, original_cwd)
        with tempfile.TemporaryDirectory() as directory:
            os.chdir(directory)
            exit_code, _stdout, stderr = run_cli(['--max-text-size-kb', '1'])
            os.chdir(original_cwd)
        self.assertEqual(exit_code, 2)
        self.assertIn('Add an `actions/checkout` step', stderr)


class TestInputValidation(GitRepoTestBase):
    """
    A bad input value is a configuration error that names the input, with an
    annotation, rather than argparse's `usage:` block.
    """

    def test_messages(self):
        cases = {
            ('--fail-on', 'warning'): "`fail_on` must be `error` or `any`, got 'warning'",
            ('--scan-mode', 'full'): "`scan_mode` must be `history` or `diff`, got 'full'",
            ('--dedupe-blobs', 'maybe'): "`dedupe_blobs` must be `true` or `false`, got 'maybe'",
            # Would silently mean unlimited.
            ('--max-annotations', '-1'): '`max_annotations` must be 0 or more, got -1',
            ('--max-annotations', 'lots'): "`max_annotations` must be a whole number, got 'lots'",
            # Would make every single file a violation.
            ('--max-text-size-kb', '-5'): '`max_text_size_kb` must be 0 or more, got -5',
            ('--max-binary-size-kb', '1MB'): "`max_binary_size_kb` must be a number, got '1MB'",
            ('--max-binary-size-kb', 'nan'): "`max_binary_size_kb` must be a number, got 'nan'",
            # An empty match.extensions list imposes no condition, so this
            # would disallow every file.
            ('--disallow-extensions', ' , '):
                "`disallow_extensions` must list at least one extension, got ' , '",
        }
        for argv, message in cases.items():
            with self.subTest(argv):
                exit_code, stdout, stderr = run_cli(list(argv))
                self.assertEqual(exit_code, 2)
                self.assertEqual(stderr, f'repo-size-guardian: error: {message}\n')
                self.assertIn(f'::error::repo-size-guardian: error: {message}', stdout)

    def test_zero_max_annotations_is_accepted_as_unlimited(self):
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.commit_file('more.txt', 'content', 'Add more')
        exit_code, _stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--max-annotations', '0', '--max-text-size-kb', '1000',
        ])
        self.assertEqual(exit_code, 0)


class TestUnexpectedExceptionExitCode(GitRepoTestBase):
    """
    An internal crash must not be reported as exit code 1 (violations) or
    exit code 2 (a configuration error the user caused): it gets its own
    exit code 3.
    """

    def test_internal_error_exits_three(self):
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.commit_file('more.txt', 'content', 'Add more')

        with mock.patch.object(main_module, 'evaluate_blobs',
                               side_effect=RuntimeError('boom')):
            exit_code, _stdout, stderr = run_cli([
                '--base-ref', 'main', '--head-ref', 'feature',
                '--max-text-size-kb', '1000',
            ])
        self.assertEqual(exit_code, 3)
        self.assertIn('internal error', stderr)
        self.assertIn('RuntimeError', stderr)

    def test_internal_error_emits_error_annotation_with_version_and_issue_link(self):
        # A plain log line inside a (typically collapsed) step is easy to
        # miss; an internal crash must also surface as a GitHub ::error::
        # annotation, carrying the version (for an actionable bug report)
        # and a direct link to the issue tracker.
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.commit_file('more.txt', 'content', 'Add more')

        with mock.patch.object(main_module, 'evaluate_blobs',
                               side_effect=RuntimeError('boom')):
            exit_code, stdout, _stderr = run_cli([
                '--base-ref', 'main', '--head-ref', 'feature',
                '--max-text-size-kb', '1000',
            ])

        self.assertEqual(exit_code, 3)
        self.assertIn('::error::', stdout)
        annotation_line = next(
            line for line in stdout.splitlines() if line.startswith('::error::'))
        self.assertIn(main_module.__version__, annotation_line)
        self.assertIn(
            'https://github.com/technic960183/repo-size-guardian/issues',
            annotation_line,
        )
        self.assertIn('RuntimeError', annotation_line)
        self.assertIn('bug', annotation_line.lower())

    def test_internal_error_does_not_leave_partial_github_output_or_summary(self):
        # report() is only ever reached after the pipeline succeeds, so a
        # crash earlier in the pipeline (as simulated here) must leave
        # GITHUB_OUTPUT exactly as it found it -- never a partially-written
        # entry a downstream step (e.g. one gated on `if: always()`) could
        # misread as real scan results. GITHUB_STEP_SUMMARY, unlike
        # GITHUB_OUTPUT, does get an internal-error summary appended (see
        # test_internal_error_writes_a_job_summary below); this test only
        # pins down GITHUB_OUTPUT.
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.commit_file('more.txt', 'content', 'Add more')

        with tempfile.TemporaryDirectory() as tmp_dir:
            output_path = os.path.join(tmp_dir, 'github_output')
            open(output_path, 'w', encoding='utf-8').close()

            env = dict(os.environ)
            env['GITHUB_OUTPUT'] = output_path

            with mock.patch.object(main_module, 'evaluate_blobs',
                                   side_effect=RuntimeError('boom')):
                with mock.patch.dict(os.environ, env, clear=True):
                    exit_code, _stdout, _stderr = run_cli([
                        '--base-ref', 'main', '--head-ref', 'feature',
                        '--max-text-size-kb', '1000',
                    ])

            self.assertEqual(exit_code, 3)
            with open(output_path, encoding='utf-8') as handle:
                self.assertEqual(handle.read(), '')

    def test_internal_error_writes_a_job_summary(self):
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.commit_file('more.txt', 'content', 'Add more')

        with tempfile.TemporaryDirectory() as tmp:
            summary_path = os.path.join(tmp, 'summary.md')
            with mock.patch.object(main_module, 'evaluate_blobs',
                                   side_effect=RuntimeError('boom')):
                with mock.patch.dict(os.environ, {'GITHUB_STEP_SUMMARY': summary_path}):
                    exit_code, _stdout, _stderr = run_cli([
                        '--base-ref', 'main', '--head-ref', 'feature',
                        '--max-text-size-kb', '1000',
                    ])
            self.assertEqual(exit_code, 3)
            with open(summary_path, encoding='utf-8') as handle:
                summary = handle.read()
            self.assertIn('## Repo Size Guardian', summary)
            self.assertIn('**Status:** Internal error', summary)
            self.assertIn('RuntimeError', summary)


class TestConfigErrorAnnotation(GitRepoTestBase):
    """
    A configuration error (the user's own mistake) is just as easy to miss
    inside a collapsed step as an internal crash, so it also gets a
    ::error:: annotation -- but it must never use the "bug"/issue-tracker
    wording reserved for a genuine internal error.
    """

    def test_malformed_policy_emits_error_annotation_without_bug_wording(self):
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.commit_file('more.txt', 'content', 'Add more')
        self.helper.create_file('bad_policy.yml', 'not_a_real_key: [unterminated\n')

        exit_code, stdout, stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--policy-path', 'bad_policy.yml',
        ])

        self.assertEqual(exit_code, 2)
        self.assertIn('::error::', stdout)
        annotation_line = next(
            line for line in stdout.splitlines() if line.startswith('::error::'))
        self.assertIn('bad_policy.yml', annotation_line)
        self.assertIn('%0A%0AThis is a problem with the repo-size-guardian setup', annotation_line)
        self.assertIn('ask a maintainer to fix it', annotation_line)
        # Must not steer the user toward filing a bug report -- this is
        # their configuration to fix, not ours.
        self.assertNotIn('bug', annotation_line.lower())
        self.assertNotIn('repo-size-guardian/issues', annotation_line)
        self.assertNotIn('bug', stderr.lower())

    def test_negative_threshold_emits_error_annotation_without_bug_wording(self):
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.commit_file('more.txt', 'content', 'Add more')

        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--max-text-size-kb', '-5',
        ])

        self.assertEqual(exit_code, 2)
        self.assertIn('::error::', stdout)
        annotation_line = next(
            line for line in stdout.splitlines() if line.startswith('::error::'))
        self.assertIn('`max_text_size_kb`', annotation_line)
        self.assertNotIn('bug', annotation_line.lower())
        self.assertNotIn('repo-size-guardian/issues', annotation_line)


class TestMimeMatchingUnavailableWarning(GitRepoTestBase):
    """
    MIME matching silently matches nothing without the `file` command.

    `detect_blob_type` only ever produces a mime_type from `file --mime`;
    the content-heuristic fallback reports None, and matches_mime(None, ...)
    is always False. On a runner without `file`, a policy built around
    `match.mime_types` would therefore pass every PR clean -- a false
    negative indistinguishable from a genuinely clean run.
    """

    def setUp(self):
        super().setUp()
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.commit_file('more.txt', 'content', 'Add more')

    def _run_without_file_command(self, policy_text):
        self.helper.create_file('policy.yml', policy_text)
        with mock.patch.object(main_module.shutil, 'which', return_value=None):
            return run_cli(['--base-ref', 'main', '--head-ref', 'feature',
                            '--policy-path', 'policy.yml'])

    def test_warns_when_a_rule_matches_on_mime_types(self):
        _exit_code, stdout, _stderr = self._run_without_file_command(
            "rules:\n"
            "  - id: no-executables\n"
            "    match:\n"
            "      mime_types: [\"application/x-executable\"]\n")
        self.assertIn('::warning::', stdout)
        self.assertIn('`file` command', stdout)

    def test_no_warning_when_the_policy_does_not_use_mime(self):
        _exit_code, stdout, _stderr = self._run_without_file_command(
            "rules:\n  - match: {extensions: [\"exe\"]}\n    action: error\n")
        self.assertNotIn('`file` command', stdout)

    def test_no_warning_when_the_file_command_is_present(self):
        self.helper.create_file(
            'policy.yml',
            "rules:\n  - match: {mime_types: [\"application/x-dosexec\"]}\n    action: error\n")
        _exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--policy-path', 'policy.yml'])
        self.assertNotIn('`file` command', stdout)


class TestTransientMatchingUnavailableWarning(GitRepoTestBase):
    """
    `transient: true` and `transient_version: true` can never hold in
    scan_mode: diff, which only ever sees the final net diff -- exactly what
    already collapses away the file versions they exist to catch.
    """

    def setUp(self):
        super().setUp()
        self.helper.commit_file('README.md', 'hello', 'Base commit')
        self.helper.create_branch('feature')
        self.helper.commit_file('scratch.txt', 'temp', 'Add scratch')
        self.helper.delete_file('scratch.txt', 'Remove scratch again')

    def test_warns_once_in_diff_mode_when_a_rule_uses_transient(self):
        self.helper.create_file('policy.yml', (
            "rules:\n  - match: {transient: true}\n    action: error\n"
        ))
        exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--scan-mode', 'diff', '--policy-path', 'policy.yml',
        ])
        # diff mode collapses the add+delete away entirely, so there is
        # nothing left to flag -- the warning is the only signal.
        self.assertEqual(exit_code, 0)
        self.assertIn('::warning::', stdout)
        self.assertEqual(stdout.count('match nothing with `scan_mode: diff`'), 1)
        self.assertIn('Use `scan_mode: history`', stdout)

    def test_warns_once_in_diff_mode_when_a_rule_uses_transient_version(self):
        self.helper.create_file('policy.yml', (
            "rules:\n  - match: {transient_version: true}\n    action: error\n"
        ))
        _exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--scan-mode', 'diff', '--policy-path', 'policy.yml',
        ])
        self.assertEqual(stdout.count('match nothing with `scan_mode: diff`'), 1)

    def test_warns_only_once_when_a_rule_uses_both_keys(self):
        self.helper.create_file('policy.yml', (
            "rules:\n  - match: {transient: true, transient_version: true}\n    action: error\n"
        ))
        _exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--scan-mode', 'diff', '--policy-path', 'policy.yml',
        ])
        self.assertEqual(stdout.count('match nothing with `scan_mode: diff`'), 1)

    def test_no_warning_when_the_policy_does_not_use_transient(self):
        self.helper.create_file('policy.yml', (
            "rules:\n  - match: {extensions: [\"exe\"]}\n    action: error\n"
        ))
        _exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--scan-mode', 'diff', '--policy-path', 'policy.yml',
        ])
        self.assertNotIn('match nothing with `scan_mode: diff`', stdout)

    def test_no_warning_for_the_value_that_always_holds(self):
        self.helper.create_file('policy.yml', (
            "rules:\n  - match: {transient: false, extensions: [\"exe\"]}\n    action: error\n"
        ))
        _exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--scan-mode', 'diff', '--policy-path', 'policy.yml',
        ])
        self.assertNotIn('match nothing', stdout)

    def test_no_warning_in_history_mode(self):
        self.helper.create_file('policy.yml', (
            "rules:\n  - match: {transient: true}\n    action: error\n"
        ))
        _exit_code, stdout, _stderr = run_cli([
            '--base-ref', 'main', '--head-ref', 'feature',
            '--scan-mode', 'history', '--policy-path', 'policy.yml',
        ])
        self.assertNotIn('match nothing with `scan_mode: diff`', stdout)


if __name__ == '__main__':
    unittest.main()
