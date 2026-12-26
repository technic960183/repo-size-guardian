"""Tests for the JSON report passed to the comment action."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from repo_size_guardian.models import Blob, ReportEntry, Violation
from repo_size_guardian.report_file import (
    MAX_FILES,
    REPORT_FILE_ENV,
    ReportFormatError,
    build_report,
    parse_report,
    write_report,
)
from repo_size_guardian.reporting import ScanStats


def make_entry(path='a.bin', size_bytes=1024, severity='error', rule='r1',
               message='Too large', later_change=None):
    """Build a report entry with a single violation."""
    blob = Blob(path=path, blob_sha='a' * 40, commit_sha='c' * 40, status='A',
                size_bytes=size_bytes, later_change=later_change)
    return ReportEntry(blob=blob, violations=[Violation(rule, message, severity)])


def build(entries, failed=True, stats=None, pull_request=None):
    """Build a report for tests."""
    return build_report(entries, failed, 'error', stats or ScanStats(), 'p.yml', pull_request)


class TestBuildReport(unittest.TestCase):

    def test_versions_of_one_path_are_merged(self):
        report = build([
            make_entry(size_bytes=10, message='10 B', later_change='changed'),
            make_entry(size_bytes=30, message='30 B', severity='warn'),
            make_entry(size_bytes=20, message='other', rule='r2'),
        ])
        self.assertEqual(report.file_count, 1)
        merged = report.files[0]
        self.assertEqual(merged.severity, 'error')
        self.assertEqual(merged.size_bytes, 30)
        self.assertEqual(merged.reasons, ['30 B', 'other'])
        self.assertIsNone(merged.later_change)

    def test_later_change_needs_every_version_gone(self):
        for later_change in ('deleted', 'changed'):
            report = build([make_entry(later_change=later_change)] * 2)
            self.assertEqual(report.files[0].later_change, later_change)

    def test_missing_rules(self):
        report = build([], False, ScanStats(missing_rules='empty_policy'))
        self.assertEqual(report.missing_rules, 'empty_policy')

    def test_errors_first_then_largest(self):
        report = build([
            make_entry('small', 1), make_entry('warn', 99, 'warn'),
            make_entry('unknown', None), make_entry('large', 50),
        ])
        self.assertEqual([item.path for item in report.files],
                         ['large', 'small', 'unknown', 'warn'])

    def test_file_list_is_limited_but_counted(self):
        entries = [make_entry(f'{index}.bin') for index in range(MAX_FILES + 5)]
        entries.append(make_entry('warn.bin', severity='warn'))
        report = build(entries)
        self.assertEqual(len(report.files), MAX_FILES)
        self.assertEqual(report.file_count, MAX_FILES + 6)
        self.assertEqual(report.error_file_count, MAX_FILES + 5)


class TestWriteReport(unittest.TestCase):

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = os.path.join(directory.name, 'report.json')
        self.output_path = os.path.join(directory.name, 'output.txt')
        self.report = build([make_entry('截圖|`x`.png', later_change='deleted')], False,
                            pull_request=7)

    def test_round_trip(self):
        with mock.patch.dict(os.environ, {REPORT_FILE_ENV: self.path}):
            write_report(self.report, self.output_path)
        with open(self.path, 'r', encoding='utf-8') as handle:
            self.assertEqual(parse_report(handle.read()), self.report)
        with open(self.output_path, 'r', encoding='utf-8') as handle:
            self.assertEqual(handle.read(), f'report_file={self.path}\n')

    def test_no_op_without_the_variable(self):
        with mock.patch.dict(os.environ):
            os.environ.pop(REPORT_FILE_ENV, None)
            write_report(self.report, self.output_path)
        self.assertFalse(os.path.exists(self.output_path))

    def test_unwritable_path_only_warns(self):
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, {REPORT_FILE_ENV: self.path + '/no/such'}), \
                contextlib.redirect_stderr(stderr):
            write_report(self.report, self.output_path)
        self.assertIn('could not write', stderr.getvalue())
        self.assertFalse(os.path.exists(self.output_path))


class TestParseReport(unittest.TestCase):

    def _data(self, **changes):
        data = {'version': 1, 'failed': True, 'fail_on': 'error', 'scan_mode': 'history',
                'file_count': 1, 'error_file_count': 1, 'policy_path': 'p.yml',
                'missing_rules': None, 'pull_request': None, 'files': [
                    {'path': 'a', 'severity': 'error', 'size_bytes': None,
                     'reasons': ['x'], 'later_change': None}]}
        data.update(changes)
        return data

    def _file(self, **changes):
        return self._data(files=[{**self._data()['files'][0], **changes}])

    def test_valid_report(self):
        self.assertEqual(parse_report(json.dumps(self._data())).files[0].path, 'a')

    def test_malformed_reports_are_rejected(self):
        cases = {
            'not an object': [],
            'other version': self._data(version=2),
            'count is a bool': self._data(file_count=True),
            'count is text': self._data(file_count='1'),
            'error count is text': self._data(error_file_count='1'),
            'unknown fail_on': self._data(fail_on='warn'),
            'unknown scan mode': self._data(scan_mode='commits'),
            'unknown missing rules': self._data(missing_rules='<b>'),
            'files is an object': self._data(files={}),
            'file is text': self._data(files=['a']),
            'unknown severity': self._file(severity='fatal'),
            'unknown later change': self._file(later_change='moved'),
            'path is missing': self._file(path=None),
            'reason is a number': self._file(reasons=[1]),
            'size is text': self._file(size_bytes='1'),
            'size is negative': self._file(size_bytes=-1),
            'size is absurd': self._file(size_bytes=10 ** 400),
            'policy path is not text': self._data(policy_path='\ud800'),
            'failed without files': self._data(files=[], file_count=0, error_file_count=0),
            'files without rules': self._data(missing_rules='no_policy'),
            'pull request is text': self._data(pull_request='7'),
        }
        for name, data in cases.items():
            with self.subTest(name), self.assertRaises(ReportFormatError):
                parse_report(json.dumps(data))

    def test_error_count_stays_within_the_file_count(self):
        for given, expected in ((99, 1), (-5, 1), (0, 1)):
            report = parse_report(json.dumps(self._data(error_file_count=given)))
            self.assertEqual(report.error_file_count, expected)

    def test_invalid_json_is_rejected(self):
        for text in ('', '{', '[' * 100000):
            with self.subTest(text[:5]), self.assertRaises(ReportFormatError):
                parse_report(text)

    def test_oversized_values_are_cut(self):
        item = {**self._data()['files'][0], 'reasons': ['x' * 9999] * 99}
        report = parse_report(json.dumps(self._data(files=[item] * 99)))
        self.assertEqual(len(report.files), MAX_FILES)
        self.assertEqual(report.file_count, MAX_FILES)
        self.assertLess(len(''.join(report.files[0].reasons)), 11000)


if __name__ == '__main__':
    unittest.main()
