"""
Comment a scan's result on its pull request.

Entry point of `comment/action.yml`, which runs on `workflow_run` after the
workflow that scans. That event runs the default branch's version of the
workflow with a token that may write, even for a pull request from a fork,
so nothing here checks out or runs code from the pull request.

What the pull request controls, and how it is handled:

- The report (see `report_file.py`): every field is checked, and it is only
  ever shown as text.
- Which pull request to comment on: taken from GitHub's own record of the
  run. The number in the report only picks between pull requests that share
  the same head commit.
- The scanning workflow and the policy file: compared with the version the
  pull request branched from, and the comment says so if either differs.

Uses only the standard library, so a job with a write token installs nothing.
"""

import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from typing import Any, Dict, List, Optional, Tuple

from .formatting import append_sentence, format_count, format_size, short_sha
from .report_file import ReportedFile, ReportFormatError, ScanReport, parse_report
from .reporting import LATER_CHANGE_NOTES, MISSING_RULES_REASONS, how_to_fix, warnings_note

#: Name of the artifact, as uploaded by action.yml.
ARTIFACT_NAME = 'repo-size-guardian-report'

#: First line of the comment, invisible when rendered. Finds the comment to
#: update on the next run.
MARKER = '<!-- repo-size-guardian -->'

_MAX_ARTIFACT_BYTES = 1024 * 1024
_TIMEOUT_SECONDS = 30
_SEVERITY_ICONS = {'error': '❌', 'warn': '⚠️'}


class CommentError(Exception):
    """Raised for a setup problem that keeps the action from commenting."""


class GitHubApi:
    """A minimal GitHub REST client for one repository."""

    def __init__(self, repository: str, token: str, api_url: str = 'https://api.github.com'):
        self._base_url = f'{api_url}/repos/{repository}'
        self._token = token

    def _open(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Any:
        data = None if body is None else json.dumps(body).encode('utf-8')
        request = urllib.request.Request(self._base_url + path, data=data, method=method)
        request.add_header('Accept', 'application/vnd.github+json')
        request.add_header('User-Agent', 'repo-size-guardian')
        if data is not None:
            request.add_header('Content-Type', 'application/json')
        # An artifact download redirects to another host, which must not
        # receive the token.
        request.add_unredirected_header('Authorization', f'Bearer {self._token}')
        return urllib.request.urlopen(request, timeout=_TIMEOUT_SECONDS)

    def request(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Any:
        """Send a request and return the decoded JSON response."""
        with self._open(method, path, body) as response:
            return json.loads(response.read().decode('utf-8'))

    def get_or_none(self, path: str) -> Any:
        """Like a GET `request`, but return None if the resource doesn't exist."""
        try:
            return self.request('GET', path)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise

    def download(self, path: str, limit: int) -> bytes:
        """Download at most `limit` + 1 bytes."""
        with self._open('GET', path) as response:
            return response.read(limit + 1)


# ---------------------------------------------------------------------------
# Reading the run
# ---------------------------------------------------------------------------

def download_report(api: GitHubApi, run_id: int) -> Optional[ScanReport]:
    """
    Download and check the report a workflow run uploaded.

    Args:
        api: The API client.
        run_id: The scanning workflow run's ID.

    Returns:
        The report, or None if there is no usable one.
    """
    name = urllib.parse.quote(ARTIFACT_NAME)
    listing = api.request('GET', f'/actions/runs/{run_id}/artifacts?name={name}&per_page=100')
    artifacts = [item for item in listing['artifacts'] if not item['expired']]
    if not artifacts:
        print('The run has no report artifact.')
        return None

    newest = max(artifacts, key=lambda item: item['id'])
    content = api.download(f"/actions/artifacts/{newest['id']}/zip", _MAX_ARTIFACT_BYTES)
    try:
        if len(content) > _MAX_ARTIFACT_BYTES:
            raise ReportFormatError('the artifact is too large')
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            with archive.open(archive.namelist()[0]) as member:
                text = member.read(_MAX_ARTIFACT_BYTES + 1)
        if len(text) > _MAX_ARTIFACT_BYTES:
            raise ReportFormatError('the report is too large')
        return parse_report(text.decode('utf-8'))
    # RuntimeError and NotImplementedError: an encrypted archive, or one
    # with an unknown compression method.
    except (ReportFormatError, zipfile.BadZipFile, IndexError, UnicodeDecodeError,
            RuntimeError, NotImplementedError, OSError) as exc:
        print(f'Ignoring the report artifact: {exc}')
        return None


def find_pull_request(api: GitHubApi, run: Dict[str, Any],
                      report: Optional[ScanReport]) -> Optional[Dict[str, Any]]:
    """
    Find the open pull request a workflow run belongs to.

    GitHub leaves the run's own `pull_requests` list empty for a pull request
    from a fork, so this looks through the open ones for the run's head
    commit. The API's `head=owner:branch` filter would be shorter, but it can
    miss a pull request when the owner has several repositories in the same
    fork network.

    Args:
        api: The API client.
        run: The `workflow_run` object of the event.
        report: The run's report, if any.

    Returns:
        The pull request, or None if it was closed, has newer commits, or
        can't be told apart from another one with the same head commit.
    """
    head_repository = run.get('head_repository')
    if not head_repository:
        return None
    candidates: List[Dict[str, Any]] = []
    page = 1
    # A new commit updates every pull request it belongs to, so they are next
    # to each other in this order and the first page nearly always has them.
    while not candidates:
        pull_requests = api.request(
            'GET', f'/pulls?state=open&sort=updated&direction=desc&per_page=100&page={page}')
        candidates = [
            item for item in pull_requests
            if item['head']['sha'] == run['head_sha']
            and (item['head']['repo'] or {}).get('id') == head_repository['id']
        ]
        if len(pull_requests) < 100:
            break
        page += 1
    if len(candidates) > 1:
        number = report.pull_request if report else None
        candidates = [item for item in candidates if item['number'] == number]
    return candidates[0] if candidates else None


def _file_sha(api: GitHubApi, path: str, commit_sha: str) -> Optional[str]:
    """Return the blob SHA of a file at a commit, or None if there is no such file."""
    content = api.get_or_none(f'/contents/{urllib.parse.quote(path)}?ref={commit_sha}')
    return content['sha'] if isinstance(content, dict) else None


def find_changed_setup(api: GitHubApi, run: Dict[str, Any], pull_request: Dict[str, Any],
                       report: Optional[ScanReport]) -> Tuple[Optional[str], Optional[str]]:
    """
    Check whether the pull request changes the workflow or the policy.

    Compares the scanned commit, not the pull request's latest one, so
    reverting a change after the scan doesn't hide it.

    Args:
        api: The API client.
        run: The `workflow_run` object of the event.
        pull_request: The pull request.
        report: The run's report, if any.

    Returns:
        A `(workflow_path, policy_path)` tuple, each None if unchanged.
    """
    head_sha = run['head_sha']
    comparison = api.request(
        'GET', f"/compare/{pull_request['base']['sha']}...{head_sha}?per_page=1")
    merge_base = comparison['merge_base_commit']['sha']

    def changed(path: str) -> bool:
        return _file_sha(api, path, merge_base) != _file_sha(api, path, head_sha)

    workflow_path = run['path'].split('@')[0]
    policy_path = os.path.normpath(report.policy_path) if report else None
    return (
        workflow_path if changed(workflow_path) else None,
        policy_path if policy_path and changed(policy_path) else None,
    )


# ---------------------------------------------------------------------------
# Writing the comment
# ---------------------------------------------------------------------------

def _code(text: str) -> str:
    """Format text as inline code."""
    text = text.encode('utf-8', 'replace').decode('utf-8')
    text = re.sub(r'\s', ' ', text)
    fence = '`' * (max((len(run) for run in re.findall('`+', text)), default=0) + 1)
    padding = ' ' if '`' in text else ''
    return f'{fence}{padding}{text}{padding}{fence}'


def _cell(text: str) -> str:
    """Format plain text for a table cell, keeping a size such as "1 MB" on one line."""
    text = text.encode('utf-8', 'replace').decode('utf-8')
    text = re.sub(r'\s', ' ', text)
    # A reason can contain a rule's description, which a pull request can
    # change. It must not add images or notify people in the bot's name.
    # Plain URLs still become links.
    text = re.sub(r'([\\`*\[<])', r'\\\1', text).replace('@', '@\u200b')
    text = text.replace('|', '\\|')
    return re.sub(r'(\d) (?=[KMG]?B\b)', '\\1\u00a0', text)


def _file_row(item: ReportedFile) -> str:
    reason = '; '.join(item.reasons)
    if item.later_change:
        reason = append_sentence(reason, LATER_CHANGE_NOTES[item.later_change])
    path = _code(item.path).replace('|', '\\|')
    return (f'| {_SEVERITY_ICONS[item.severity]} | {path} '
            f'| {_cell(format_size(item.size_bytes))} | {_cell(reason)} |')


def _title(report: Optional[ScanReport], changed_workflow: Optional[str]) -> str:
    """Build the comment's title: an icon, and what was found."""
    if report is None:
        return '⚠️ Repo Size Guardian: no results'
    if not report.file_count:
        if changed_workflow:
            return '⚠️ Repo Size Guardian: results not verified'
        if report.missing_rules:
            return '⚠️ Repo Size Guardian: nothing was checked'
        return '✅ Repo Size Guardian: no problems found'

    errors = report.error_file_count
    warnings = report.file_count - errors
    counts = []
    if errors:
        counts.append(f"{format_count(errors, 'file')} not allowed")
    if warnings:
        counts.append(f"{format_count(warnings, 'file')} with warnings")
    icon = '❌' if report.failed else '⚠️'
    return f"{icon} Repo Size Guardian: {', '.join(counts)}"


def format_comment(report: Optional[ScanReport], run: Dict[str, Any],
                   changed_workflow: Optional[str] = None,
                   changed_policy: Optional[str] = None) -> str:
    """
    Render the comment.

    Args:
        report: The run's report, or None if there is no usable one.
        run: The `workflow_run` object of the event.
        changed_workflow: Path of the scanning workflow, if the pull request
            changes it.
        changed_policy: Path of the policy file, if the pull request changes it.

    Returns:
        The comment's Markdown.
    """
    parts = [f'{MARKER}\n### {_title(report, changed_workflow)}']

    if changed_workflow:
        parts.append(f'> ⚠️ This pull request changes the workflow that runs this check, '
                     f"{_code(changed_workflow)}, so the results can't be verified.")
    if changed_policy and report and report.missing_rules == 'no_policy':
        parts.append(f'> ⚠️ This pull request removes the policy, {_code(changed_policy)}.')
    elif changed_policy:
        parts.append(f'> ⚠️ This pull request changes the policy, {_code(changed_policy)}. '
                     'The results use the policy from this pull request.')

    if report is None:
        parts.append('There are no results to show here. See the details for the reason.')
    elif report.missing_rules:
        parts.append(MISSING_RULES_REASONS[report.missing_rules].format(
            _code(os.path.normpath(report.policy_path))))
    elif report.file_count:
        if report.file_count > report.error_file_count:
            parts.append(warnings_note(report.fail_on))
        parts.append('\n'.join(['| | File | Size | Reason |', '|---|---|---|---|']
                               + [_file_row(item) for item in report.files]))
        hidden = report.file_count - len(report.files)
        if hidden:
            parts.append(f"{format_count(hidden, 'more file')} in the details.")
        if report.failed:
            parts.append(f'**How to fix**\n\n{how_to_fix(report.scan_mode)}')

    parts.append(f"[Details]({run['html_url']}) · Commit {short_sha(run['head_sha'])}")
    return '\n\n'.join(parts) + '\n'


def find_comment(api: GitHubApi, number: int) -> Optional[Dict[str, Any]]:
    """
    Find the comment an earlier run left on a pull request.

    Args:
        api: The API client.
        number: The pull request's number.

    Returns:
        The comment, or None. Only a bot's comment counts, since anyone can
        copy the marker into their own.
    """
    page = 1
    while True:
        comments: List[Dict[str, Any]] = api.request(
            'GET', f'/issues/{number}/comments?per_page=100&page={page}')
        for comment in comments:
            if ((comment['user'] or {}).get('type') == 'Bot'
                    and (comment['body'] or '').startswith(MARKER)):
                return comment
        if len(comments) < 100:
            return None
        page += 1


def run_action(event: Dict[str, Any], api: GitHubApi) -> None:
    """
    Create or update the comment for a finished workflow run.

    A pull request with nothing to report gets no comment, unless an earlier
    run left one to update.

    Args:
        event: The `workflow_run` event payload.
        api: The API client.

    Raises:
        CommentError: If the workflow runs on another event.
    """
    run = event.get('workflow_run')
    if not run:
        raise CommentError('The comment action only supports the `workflow_run` event. '
                           'Use `on: workflow_run`.')
    if run['event'] != 'pull_request' or run['conclusion'] not in ('success', 'failure'):
        print(f"Nothing to do for a {run['event']!r} run that ended as {run['conclusion']!r}.")
        return

    report = download_report(api, run['id'])
    pull_request = find_pull_request(api, run, report)
    if pull_request is None:
        print(f"No open pull request has {short_sha(run['head_sha'])} as its latest commit.")
        return
    number = pull_request['number']

    changed_workflow, changed_policy = find_changed_setup(api, run, pull_request, report)
    comment = find_comment(api, number)
    clean = report is not None and not report.file_count
    if clean and not (comment or changed_workflow or changed_policy):
        print(f'Nothing to report on pull request {number}.')
        return

    body = {'body': format_comment(report, run, changed_workflow, changed_policy)}
    if comment:
        api.request('PATCH', f"/issues/comments/{comment['id']}", body)
        print(f'Updated the comment on pull request {number}.')
    else:
        api.request('POST', f'/issues/{number}/comments', body)
        print(f'Commented on pull request {number}.')


def main() -> int:
    """Entry point of the comment action."""
    try:
        with open(os.environ['GITHUB_EVENT_PATH'], 'r', encoding='utf-8') as handle:
            event = json.load(handle)
        api = GitHubApi(os.environ['GITHUB_REPOSITORY'], os.environ['GITHUB_TOKEN'],
                        os.environ.get('GITHUB_API_URL') or 'https://api.github.com')
        run_action(event, api)
    except CommentError as exc:
        print(f'::error::repo-size-guardian: error: {exc}')
        return 1
    except urllib.error.HTTPError as exc:
        hint = ''
        if exc.code in (403, 404):
            hint = (' The workflow needs these permissions: actions: read, contents: read, '
                    'pull-requests: write.')
        print(f'::error::repo-size-guardian: error: GitHub answered {exc.code} {exc.reason} '
              f'for {urllib.parse.urlsplit(exc.filename).path}.{hint}')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
