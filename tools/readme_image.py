"""
Draw the README's example comment, in GitHub's light and dark colors.

Scans a small demo repository, renders the comment with the real
`comment.format_comment`, and saves it as `comment-light.png` and
`comment-dark.png`. To change what the image shows, edit `POLICY`,
which the README shows too, and `COMMITS`. The images live on the `resource` branch, under `images/`.

Usage, with this repository installed (`pip install -e .`):

    pip install playwright && playwright install chromium
    python tools/readme_image.py <output directory>

The text uses the first installed font of `_STYLE`'s list, so a small change
is easiest to compare on the same machine. The published images use Inter.
"""

import argparse
import html
import os
import re
import subprocess
import sys
import tempfile

from playwright.sync_api import sync_playwright

from repo_size_guardian.comment import MARKER, format_comment
from repo_size_guardian.report_file import REPORT_FILE_ENV, parse_report

POLICY = """\
rules:
  - id: allowed
    match: { globs: ["vendor/**", "docs/intro.mp4"] }
    action: stop    # skip the rules below for these files
  - id: videos
    description: Videos belong on the project website
    match: { extensions: [mp4, mov], size: ">1MB" }
  - id: executables
    description: Download tools in CI instead of committing them
    match: { extensions: [exe, dll] }
  - id: notebook-output
    description: Clear the notebook's output before committing
    match: { extensions: [ipynb], size: ">500KB" }
    action: warn    # report the file, but don't fail the check
"""

#: The demo pull request: one `{path: size in bytes}` per commit, where None
#: deletes the file.
COMMITS = [
    {'docs/demo.mp4': 40_160_000},
    {'docs/demo.mp4': None, 'tools/convert.exe': 4_500_000,
     'notebooks/benchmark.ipynb': 1_950_000},
]

#: Shown at the bottom of the comment.
HEAD_SHA = '4f2c9ab'

_COLORS = {
    'light': {'background': '#ffffff', 'header': '#f6f8fa', 'border': '#d1d9e0',
              'text': '#1f2328', 'muted': '#59636e', 'link': '#0969da', 'code': '#818b981f'},
    'dark': {'background': '#0d1117', 'header': '#151b23', 'border': '#3d444d',
             'text': '#f0f6fc', 'muted': '#9198a1', 'link': '#4493f8', 'code': '#656c7633'},
}

_STYLE = """
body { margin: 0; width: 830px; background: transparent; color: var(--text);
  font: 14px/1.5 -apple-system, "Segoe UI", Inter, "Noto Sans", Helvetica, Arial,
    "Noto Color Emoji", sans-serif; }
#comment { border: 1px solid var(--border); border-radius: 6px; overflow: hidden;
  background: var(--background); }
header { display: flex; align-items: center; gap: 7px; padding: 8px 16px;
  background: var(--header); border-bottom: 1px solid var(--border); color: var(--muted); }
header b { color: var(--text); font-weight: 600; }
header i { border: 1px solid var(--border); border-radius: 2em; padding: 0 7px;
  font-size: 12px; font-style: normal; font-weight: 500; line-height: 18px; }
header u { text-underline-offset: 3px; }
header s { margin-left: auto; text-decoration: none; letter-spacing: 1px; font-weight: 700; }
header span { width: 24px; height: 24px; border: 1px solid var(--border); border-radius: 50%;
  box-sizing: border-box; display: grid; place-items: center; }
main { padding: 16px; }
h3 { margin: 0 0 16px; font-size: 17.5px; line-height: 1.25; font-weight: 600; }
p { margin: 0 0 16px; }
p:last-child { margin: 0; }
strong { font-weight: 600; }
table { border-collapse: collapse; margin: 0 0 16px; }
td, th { border: 1px solid var(--border); padding: 6px 13px; }
th { font-weight: 600; }
td:nth-child(3) { white-space: nowrap; }
code { background: var(--code); border-radius: 6px; padding: .2em .4em; white-space: nowrap;
  font: 85% ui-monospace, SFMono-Regular, Menlo, "DejaVu Sans Mono", monospace; }
a { color: var(--link); text-decoration: underline; text-underline-offset: 3px; }
"""

# A generic icon, since GitHub's own logo is a trademark.
_HEADER = """
<header><span><svg width="14" height="14" viewBox="0 0 16 16" fill="none"
  stroke="var(--muted)" stroke-width="1.6"><circle cx="8" cy="8" r="6.6"/><path
  d="M6.4 5.2 11 8l-4.6 2.8z" fill="var(--muted)" stroke="none"/></svg></span>
<b>github-actions</b><i>Bot</i><u>now</u><s>···</s></header>
"""


def scan_demo() -> str:
    """Build the demo repository, scan it, and return the comment's Markdown."""
    with tempfile.TemporaryDirectory() as directory:
        repository = os.path.join(directory, 'repository')

        def git(*args: str) -> None:
            subprocess.run(['git', '-C', repository, '-c', 'user.name=demo',
                            '-c', 'user.email=demo@example.invalid',
                            '-c', 'commit.gpgsign=false', *args], check=True)

        subprocess.run(['git', 'init', '-q', '-b', 'main', repository], check=True)
        git('commit', '-q', '--allow-empty', '-m', 'Base')
        git('checkout', '-q', '-b', 'pr')
        for files in COMMITS:
            for path, size in files.items():
                full_path = os.path.join(repository, path)
                if size is None:
                    os.unlink(full_path)
                    continue
                os.makedirs(os.path.dirname(full_path), exist_ok=True)
                with open(full_path, 'wb') as handle:
                    handle.write(b'x' * size)
            git('add', '-A')
            git('commit', '-q', '-m', 'Change files')

        policy_path = os.path.join(directory, 'policy.yml')
        with open(policy_path, 'w', encoding='utf-8') as handle:
            handle.write(POLICY)
        report_path = os.path.join(directory, 'report.json')
        # Exits with 1, since the demo has violations.
        subprocess.run(
            [sys.executable, '-m', 'repo_size_guardian', '--base-ref', 'main', '--head-ref', 'pr',
             '--policy-path', policy_path, '--annotate-pr', 'false'],
            cwd=repository, env={**os.environ, REPORT_FILE_ENV: report_path}, check=False)
        with open(report_path, 'r', encoding='utf-8') as handle:
            report = parse_report(handle.read())
    return format_comment(report, {'html_url': '#', 'head_sha': HEAD_SHA})


def _inline(text: str) -> str:
    """Convert the inline Markdown that the comment uses."""
    text = html.escape(text, quote=False)
    text = re.sub(r'`([^`]+)`', r'<code>\1</code>', text)
    text = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', text)
    text = re.sub(r'\[(.+?)\]\(.+?\)', r'<a>\1</a>', text)
    # GitHub turns a commit SHA into a link on its own.
    return text.replace(f'Commit {HEAD_SHA}', f'Commit <code><a>{HEAD_SHA}</a></code>')


def to_html(markdown: str) -> str:
    """Convert the comment's Markdown, which has only a few kinds of blocks."""
    blocks = []
    for block in markdown.replace(MARKER, '').strip().split('\n\n'):
        if block.startswith('### '):
            blocks.append(f'<h3>{_inline(block[4:])}</h3>')
        elif block.startswith('|'):
            header, _separator, *rows = [
                [cell.strip() for cell in line[1:-1].split('|')] for line in block.split('\n')]
            table = ''.join(f'<th>{_inline(cell)}</th>' for cell in header)
            for row in rows:
                table += '<tr>' + ''.join(f'<td>{_inline(cell)}</td>' for cell in row)
            blocks.append(f'<table><tr>{table}</table>')
        else:
            blocks.append(f'<p>{_inline(block)}</p>')
    return f'<div id="comment">{_HEADER}<main>{"".join(blocks)}</main></div>'


def main() -> None:
    """Draw both images."""
    parser = argparse.ArgumentParser(description="Draw the README's example comment.")
    parser.add_argument('output_directory')
    output_directory = parser.parse_args().output_directory
    os.makedirs(output_directory, exist_ok=True)

    body = to_html(scan_demo())
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        for name, colors in _COLORS.items():
            page = browser.new_page(viewport={'width': 830, 'height': 300}, device_scale_factor=2)
            variables = ''.join(f'--{key}: {value};' for key, value in colors.items())
            page.set_content(
                f'<meta charset="utf-8"><style>:root {{{variables}}}{_STYLE}</style>{body}')
            path = os.path.join(output_directory, f'comment-{name}.png')
            page.locator('#comment').screenshot(path=path, omit_background=True)
            print(path)
        browser.close()


if __name__ == '__main__':
    main()
