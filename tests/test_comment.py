"""
Tests for the comment action's code.

`FakeApi` answers the REST calls from canned data, so these check which
pull request and comment are chosen and what is written. The HTTP client
itself runs against a real local server.
"""

import contextlib
import http.server
import io
import json
import os
import re
import tempfile
import threading
import unittest
import urllib.error
import zipfile
from unittest import mock

import yaml

from repo_size_guardian import comment
from repo_size_guardian.report_file import MAX_FILES, ReportedFile, ScanReport

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_HEAD = 'd' * 40
_BASE = 'b' * 40
_WORKFLOW = '.github/workflows/check.yml'
_POLICY = '.github/repo-size-guardian.yml'


def make_run(**changes):
    """Build a `workflow_run` object for a pull request from a fork."""
    run = {
        'id': 99, 'event': 'pull_request', 'conclusion': 'success', 'path': _WORKFLOW,
        'head_sha': _HEAD, 'head_branch': 'main', 'html_url': 'https://github.test/run/99',
        'head_repository': {'id': 5, 'owner': {'login': 'fork'}}, 'pull_requests': [],
    }
    run.update(changes)
    return run


def make_pull_request(number=4, head_sha=_HEAD, repo_id=5):
    """Build a pull request as the API lists it."""
    return {'number': number, 'base': {'sha': 'e' * 40},
            'head': {'sha': head_sha, 'repo': {'id': repo_id}}}


def make_report(files=None, **changes):
    """Build a report with one warning unless told otherwise."""
    if files is None:
        files = [ReportedFile('pic.png', 'warn', 2048, ['Picture'])]
    values = {'failed': False, 'fail_on': 'error', 'scan_mode': 'history',
              'file_count': len(files), 'files': files,
              'error_file_count': sum(item.severity == 'error' for item in files),
              'policy_path': _POLICY, 'pull_request': 4}
    values.update(changes)
    return ScanReport(**values)


def zip_report(report):
    """Pack a report the way the artifact API returns it."""
    text = report if isinstance(report, str) else json.dumps(
        {'version': 1, **vars(report), 'files': [vars(item) for item in report.files]})
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('repo-size-guardian-report.json', text)
    return buffer.getvalue()


class FakeApi:
    """Stands in for `GitHubApi`; `written` records every write."""

    def __init__(self, report=None, pull_requests=None, comments=None, changed=()):
        self.artifact = None if report is None else (
            report if isinstance(report, bytes) else zip_report(report))
        self.pull_requests = [make_pull_request()] if pull_requests is None else pull_requests
        self.comments = comments or []
        self.changed = changed
        self.written = []

    def request(self, method, path, body=None):
        if method != 'GET':
            self.written.append((method, path, body['body']))
            return {}
        if '/artifacts?' in path:
            found = [{'id': 1, 'expired': False}] if self.artifact is not None else []
            return {'artifacts': found}
        if path.startswith('/compare/'):
            return {'merge_base_commit': {'sha': _BASE}}
        items = self.pull_requests if path.startswith('/pulls?') else self.comments
        page = int(re.search(r'&page=(\d+)', path).group(1))
        return items[(page - 1) * 100:page * 100]

    def get_or_none(self, path):
        name, _, ref = path[len('/contents/'):].partition('?ref=')
        return {'sha': 'new' if name in self.changed and ref == _HEAD else 'old'}

    def download(self, path, limit):
        return self.artifact[:limit + 1]


def run_action(api, **run):
    """Run the action quietly against a fake API and return what it wrote."""
    with contextlib.redirect_stdout(io.StringIO()):
        comment.run_action({'workflow_run': make_run(**run)}, api)
    return api.written


def bot_comment(comment_id=1, user_type='Bot'):
    """Build a comment that starts with the marker."""
    return {'id': comment_id, 'user': {'type': user_type}, 'body': comment.MARKER + '\nold'}


class TestRunAction(unittest.TestCase):

    def test_violations_create_a_comment(self):
        written = run_action(FakeApi(make_report()))
        self.assertEqual([item[:2] for item in written], [('POST', '/issues/4/comments')])
        self.assertTrue(written[0][2].startswith(comment.MARKER))

    def test_existing_comment_is_updated(self):
        written = run_action(FakeApi(make_report(), comments=[bot_comment(8)]))
        self.assertEqual([item[:2] for item in written], [('PATCH', '/issues/comments/8')])

    def test_clean_pull_request_gets_no_comment(self):
        self.assertEqual(run_action(FakeApi(make_report([]))), [])

    def test_existing_comment_is_updated_once_clean(self):
        written = run_action(FakeApi(make_report([]), comments=[bot_comment()]))
        self.assertIn('✅', written[0][2])

    def test_clean_result_under_a_changed_policy_is_reported(self):
        written = run_action(FakeApi(make_report([]), changed=(_POLICY,)))
        self.assertIn('changes the policy', written[0][2])

    def test_missing_report_is_reported(self):
        written = run_action(FakeApi(None), conclusion='failure')
        self.assertIn('no results', written[0][2])

    def test_outdated_run_leaves_the_comment_alone(self):
        # The run for the newer commit updates it.
        newer = [make_pull_request(head_sha='f' * 40)]
        api = FakeApi(make_report(), pull_requests=newer, comments=[bot_comment()])
        self.assertEqual(run_action(api), [])

    def test_other_events_and_conclusions_are_ignored(self):
        for changes in ({'event': 'push'}, {'conclusion': 'cancelled'},
                        {'conclusion': 'action_required'}):
            with self.subTest(changes):
                self.assertEqual(run_action(FakeApi(make_report()), **changes), [])

    def test_wrong_event_is_an_error(self):
        with self.assertRaises(comment.CommentError):
            comment.run_action({'pull_request': {}}, FakeApi())


class TestDownloadReport(unittest.TestCase):

    def _download(self, artifact):
        with contextlib.redirect_stdout(io.StringIO()):
            return comment.download_report(FakeApi(artifact), 99)

    def test_valid_report(self):
        self.assertEqual(self._download(make_report()), make_report())

    def test_unusable_artifacts_are_ignored(self):
        empty = io.BytesIO()
        zipfile.ZipFile(empty, 'w').close()
        cases = {
            'no artifact': None,
            'not a zip': b'hello',
            'empty zip': empty.getvalue(),
            'not a report': zip_report('{}'),
            'expands past the limit': zip_report(' ' * (3 * 1024 * 1024)),
            'zip past the limit': os.urandom(1024 * 1024 + 1),
        }
        for name, artifact in cases.items():
            with self.subTest(name):
                self.assertIsNone(self._download(artifact))


class TestFindPullRequest(unittest.TestCase):

    def _find(self, pull_requests, report=None, **run):
        found = comment.find_pull_request(
            FakeApi(pull_requests=pull_requests), make_run(**run), report)
        return found and found['number']

    def test_matching_head(self):
        self.assertEqual(self._find([make_pull_request(4)]), 4)

    def test_match_on_a_later_page(self):
        others = [make_pull_request(number, 'f' * 40) for number in range(100, 200)]
        self.assertEqual(self._find(others + [make_pull_request(4)]), 4)

    def test_newer_commits_make_the_run_outdated(self):
        self.assertIsNone(self._find([make_pull_request(head_sha='f' * 40)]))

    def test_same_commit_in_another_repository(self):
        self.assertIsNone(self._find([make_pull_request(repo_id=6)]))

    def test_deleted_fork(self):
        self.assertIsNone(self._find([make_pull_request()], head_repository=None))

    def test_report_picks_between_pull_requests_with_the_same_head(self):
        both = [make_pull_request(4), make_pull_request(5)]
        self.assertEqual(self._find(both, make_report(pull_request=5)), 5)
        self.assertIsNone(self._find(both, make_report(pull_request=6)))
        self.assertIsNone(self._find(both))

    def test_report_cannot_name_another_pull_request(self):
        self.assertEqual(self._find([make_pull_request(4)], make_report(pull_request=1)), 4)


class TestFindChangedSetup(unittest.TestCase):

    def _find(self, changed, report=None, **run):
        return comment.find_changed_setup(
            FakeApi(changed=changed), make_run(**run), make_pull_request(), report)

    def test_nothing_changed(self):
        self.assertEqual(self._find((), make_report()), (None, None))

    def test_workflow_and_policy_changed(self):
        self.assertEqual(self._find((_WORKFLOW, _POLICY), make_report()), (_WORKFLOW, _POLICY))

    def test_policy_path_with_a_leading_dot(self):
        report = make_report(policy_path='./' + _POLICY)
        self.assertEqual(self._find((_POLICY,), report), (None, _POLICY))

    def test_ref_suffix_of_the_workflow_path(self):
        self.assertEqual(self._find((_WORKFLOW,), path=_WORKFLOW + '@main'), (_WORKFLOW, None))


class TestFormatComment(unittest.TestCase):

    def test_warnings_do_not_fail_the_check(self):
        text = comment.format_comment(make_report(), make_run())
        self.assertIn('### ⚠️ Repo Size Guardian: 1 file with warnings\n', text)
        self.assertIn("Warnings don't fail the check.", text)
        self.assertIn('| ⚠️ | `pic.png` | 2.0\u00a0KB | Picture |', text)
        self.assertIn('[Details](https://github.test/run/99) · Commit ddddddd', text)
        self.assertNotIn('How to fix', text)

    def test_failed_check(self):
        files = [ReportedFile('a.exe', 'error', 1, ['Blocked']), ReportedFile('b', 'warn')]
        text = comment.format_comment(make_report(files, failed=True), make_run())
        self.assertIn('### ❌ Repo Size Guardian: 1 file not allowed, 1 file with warnings\n', text)
        self.assertIn("Warnings don't fail the check.", text)
        self.assertIn('**How to fix**\n\nDeleting or changing a file in a new commit', text)

    def test_errors_only(self):
        files = [ReportedFile('a.exe', 'error', 1, ['Blocked'])] * 2
        text = comment.format_comment(make_report(files, failed=True), make_run())
        self.assertIn('### ❌ Repo Size Guardian: 2 files not allowed\n', text)
        self.assertNotIn('Warnings', text)

    def test_warnings_that_fail_the_check(self):
        text = comment.format_comment(
            make_report(failed=True, fail_on='any', scan_mode='diff'), make_run())
        self.assertIn('### ❌ Repo Size Guardian: 1 file with warnings\n', text)
        self.assertIn('Warnings fail this check too.', text)
        self.assertIn('make them meet the rules, in a new commit.', text)

    def test_file_changed_by_a_later_commit(self):
        for later_change, note in (('deleted', 'Deleted later'), ('changed', 'Changed later')):
            files = [ReportedFile('a', 'warn', 1, ['Picture'], later_change)]
            text = comment.format_comment(make_report(files), make_run())
            self.assertIn(f'Picture. {note}, but an earlier commit still contains', text)

    def test_nothing_was_checked(self):
        reasons = {
            'empty_policy': f'The policy file `{_POLICY}` has no rules.',
            'no_policy': f'There is no policy file at `{_POLICY}`, and no limits are set',
        }
        for missing_rules, reason in reasons.items():
            text = comment.format_comment(make_report([], missing_rules=missing_rules), make_run())
            self.assertIn('### ⚠️ Repo Size Guardian: nothing was checked\n', text)
            self.assertIn(reason, text)

    def test_clean_result_of_a_changed_workflow(self):
        text = comment.format_comment(make_report([]), make_run(), changed_workflow=_WORKFLOW)
        self.assertIn('### ⚠️ Repo Size Guardian: results not verified\n', text)

    def test_changed_workflow_without_rules(self):
        text = comment.format_comment(make_report([], missing_rules='empty_policy'), make_run(),
                                      changed_workflow=_WORKFLOW)
        self.assertIn('### ⚠️ Repo Size Guardian: results not verified\n', text)

    def test_removed_policy(self):
        text = comment.format_comment(make_report([], missing_rules='no_policy'), make_run(),
                                      changed_policy=_POLICY)
        self.assertIn(f'removes the policy, `{_POLICY}`.', text)
        self.assertNotIn('results use the policy', text)

    def test_reason_is_shown_as_text(self):
        reason = '![x](http://e.test/i.png) <img> @org/team *a* `b` \\| see https://e.test/a_b'
        text = comment.format_comment(
            make_report([ReportedFile('a', 'warn', 1, [reason])]), make_run())
        self.assertIn('!\\[x](http://e.test/i.png) \\<img> @\u200borg/team \\*a\\* \\`b\\` '
                      '\\\\\\| see https://e.test/a_b |', text)

    def test_files_past_the_limit_are_counted(self):
        files = [ReportedFile(f'{index}', 'warn') for index in range(MAX_FILES)]
        text = comment.format_comment(make_report(files, file_count=MAX_FILES + 3), make_run())
        self.assertIn('3 more files in the details.', text)

    def test_changed_workflow_is_marked_unverified(self):
        text = comment.format_comment(make_report(), make_run(), changed_workflow=_WORKFLOW)
        self.assertIn(f"`{_WORKFLOW}`, so the results can't be verified", text)

    def test_awkward_file_names_stay_in_one_cell(self):
        cases = {
            'a|b.txt': '`a\\|b.txt`',
            'a`b.txt': '`` a`b.txt ``',
            'a\nb.txt': '`a b.txt`',
            '@org/team.txt': '`@org/team.txt`',
            'a\udcffb.txt': '`a?b.txt`',
        }
        for path, expected in cases.items():
            with self.subTest(path):
                text = comment.format_comment(
                    make_report([ReportedFile(path, 'warn', 1, ['x|\ny'])]), make_run())
                self.assertIn(f'| ⚠️ | {expected} | 1\u00a0B | x\\| y |', text)


class TestFindComment(unittest.TestCase):

    def test_comment_on_a_later_page(self):
        others = [{'id': 0, 'user': None, 'body': None}] * 100
        found = comment.find_comment(FakeApi(comments=others + [bot_comment(7)]), 4)
        self.assertEqual(found['id'], 7)

    def test_marker_copied_by_a_person(self):
        api = FakeApi(comments=[bot_comment(user_type='User')])
        self.assertIsNone(comment.find_comment(api, 4))


class _Handler(http.server.BaseHTTPRequestHandler):
    """Records each request; `/redirect` points at the server's other name."""

    def do_GET(self):  # pylint: disable=invalid-name
        self.server.seen.append((self.path, self.headers.get('Authorization')))
        if self.path.endswith('/redirect'):
            self.send_response(302)
            self.send_header('Location', f'http://localhost:{self.server.server_port}/file')
            self.end_headers()
            return
        self.send_response(404 if self.path.endswith('/missing') else 200)
        self.end_headers()
        self.wfile.write(b'{"a": 1}')

    def do_POST(self):  # pylint: disable=invalid-name
        body = self.rfile.read(int(self.headers['Content-Length']))
        self.send_response(201)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # pylint: disable=arguments-differ
        pass


class TestGitHubApi(unittest.TestCase):

    def setUp(self):
        self.server = http.server.HTTPServer(('127.0.0.1', 0), _Handler)
        self.server.seen = []
        thread = threading.Thread(target=self.server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        proxies = mock.patch.dict(os.environ, {'no_proxy': '*', 'NO_PROXY': '*'})
        proxies.start()
        self.addCleanup(proxies.stop)
        self.api = comment.GitHubApi(
            'o/r', 'secret', f'http://127.0.0.1:{self.server.server_port}')

    def test_get(self):
        self.assertEqual(self.api.request('GET', '/x'), {'a': 1})
        self.assertEqual(self.server.seen, [('/repos/o/r/x', 'Bearer secret')])

    def test_post_sends_json(self):
        self.assertEqual(self.api.request('POST', '/x', {'body': '⚠️'}), {'body': '⚠️'})

    def test_missing_resource(self):
        self.assertIsNone(self.api.get_or_none('/missing'))
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.api.request('GET', '/missing')
        caught.exception.close()

    def test_redirect_does_not_receive_the_token(self):
        self.assertEqual(self.api.download('/redirect', 3), b'{"a"')
        self.assertEqual(self.server.seen,
                         [('/repos/o/r/redirect', 'Bearer secret'), ('/file', None)])


class TestMain(unittest.TestCase):

    def _main(self, error):
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as handle:
            json.dump({'workflow_run': make_run()}, handle)
        self.addCleanup(os.unlink, handle.name)
        env = {'GITHUB_EVENT_PATH': handle.name, 'GITHUB_REPOSITORY': 'o/r', 'GITHUB_TOKEN': 't'}
        stdout = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(stdout), \
                mock.patch.object(comment, 'run_action', side_effect=error):
            return comment.main(), stdout.getvalue()

    def test_success(self):
        self.assertEqual(self._main(None), (0, ''))

    def test_missing_permission_names_the_permissions(self):
        error = urllib.error.HTTPError(
            'https://x.test/repos/o/r/issues', 403, 'Forbidden', {}, None)
        exit_code, stdout = self._main(error)
        self.assertEqual(exit_code, 1)
        self.assertIn('pull-requests: write', stdout)

    def test_wrong_event(self):
        exit_code, stdout = self._main(comment.CommentError('wrong event'))
        self.assertEqual(exit_code, 1)
        self.assertIn('::error::', stdout)


class TestCommentActionYml(unittest.TestCase):

    def test_artifact_name_matches_the_scanning_action(self):
        with open(os.path.join(_REPO_ROOT, 'action.yml'), 'r', encoding='utf-8') as handle:
            steps = yaml.safe_load(handle)['runs']['steps']
        upload = [step for step in steps if 'upload-artifact' in step.get('uses', '')]
        self.assertEqual(upload[0]['with']['name'], comment.ARTIFACT_NAME)

    def test_script_has_no_interpolated_expression(self):
        with open(os.path.join(_REPO_ROOT, 'comment', 'action.yml'), 'r',
                  encoding='utf-8') as handle:
            steps = yaml.safe_load(handle)['runs']['steps']
        for step in steps:
            self.assertNotIn('${{', step.get('run', ''))


if __name__ == '__main__':
    unittest.main()
