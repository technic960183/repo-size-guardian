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


def make_entry(path='a.bin', size_bytes=1024, severity='error', rule='r1',
               message='Too large', transient_version=False):
    """Build a report entry with a single violation."""
    blob = Blob(path=path, blob_sha='a' * 40, commit_sha='c' * 40, status='A',
                size_bytes=size_bytes, is_transient_version=transient_version)
    return ReportEntry(blob=blob, violations=[Violation(rule, message, severity)])


class TestBuildReport(unittest.TestCase):

    def test_versions_of_one_path_are_merged(self):
        report = build_report([
            make_entry(size_bytes=10, message='10 B', transient_version=True),
            make_entry(size_bytes=30, message='30 B', severity='warn'),
            make_entry(size_bytes=20, message='other', rule='r2'),
        ], True, 'p.yml')
        self.assertEqual(report.file_count, 1)
        merged = report.files[0]
        self.assertEqual(merged.severity, 'error')
        self.assertEqual(merged.size_bytes, 30)
        self.assertEqual(merged.reasons, ['30 B', 'other'])
        self.assertFalse(merged.removed_later)

    def test_removed_later_needs_every_version_gone(self):
        report = build_report([make_entry(transient_version=True)] * 2, True, 'p.yml')
        self.assertTrue(report.files[0].removed_later)

    def test_errors_first_then_largest(self):
        report = build_report([
            make_entry('small', 1), make_entry('warn', 99, 'warn'),
            make_entry('unknown', None), make_entry('large', 50),
        ], True, 'p.yml')
        self.assertEqual([item.path for item in report.files],
                         ['large', 'small', 'unknown', 'warn'])

    def test_file_list_is_limited_but_counted(self):
        entries = [make_entry(f'{index}.bin') for index in range(MAX_FILES + 5)]
        report = build_report(entries, True, 'p.yml')
        self.assertEqual(len(report.files), MAX_FILES)
        self.assertEqual(report.file_count, MAX_FILES + 5)


class TestWriteReport(unittest.TestCase):

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = os.path.join(directory.name, 'report.json')
        self.output_path = os.path.join(directory.name, 'output.txt')
        self.report = build_report([make_entry('截圖|`x`.png')], False, 'p.yml', 7)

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
        data = {'version': 1, 'failed': True, 'file_count': 1, 'policy_path': 'p.yml',
                'pull_request': None, 'files': [
                    {'path': 'a', 'severity': 'error', 'size_bytes': None,
                     'reasons': ['x'], 'removed_later': False}]}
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
            'files is an object': self._data(files={}),
            'file is text': self._data(files=['a']),
            'unknown severity': self._file(severity='fatal'),
            'path is missing': self._file(path=None),
            'reason is a number': self._file(reasons=[1]),
            'size is text': self._file(size_bytes='1'),
            'pull request is text': self._data(pull_request='7'),
        }
        for name, data in cases.items():
            with self.subTest(name), self.assertRaises(ReportFormatError):
                parse_report(json.dumps(data))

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
