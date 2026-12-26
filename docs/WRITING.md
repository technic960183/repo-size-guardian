# Writing the docs

Most of these docs follow one person: a maintainer who finds the action, sets
it up in a repository, and later comes back to change a rule or look
something up. Each page meets its reader at one stage.

| Page | Reader | Their question |
|---|---|---|
| `README.md` | Maintainer deciding whether to use it | "Is this worth trying, and how do I start?" |
| `docs/setup.md` | Maintainer who added the README's workflow | "How do I finish the setup, and know that it works?" |
| `docs/policy-guide.md` | Maintainer writing or changing a policy | "How do I describe what my repository allows?" |
| `docs/reference/*.md` | Anyone with one specific question | "What exactly does X do?" |
| `CONTRIBUTING.md` | Someone reporting a bug or opening a pull request here | "What do you need from me?" |
| `docs/development.md` | Contributor working on the code | "How do I run and test this on my machine?" |

Maintainers know Git and use GitHub Actions. What's new to them is this
action.

## The test

For each sentence, ask: does it help this page's reader with their question,
at this point? If it helps a different reader, it goes on that reader's page.

## Where new information goes

- Changes whether the action is worth trying, such as a new capability → the
  README.
- Needed to finish the setup → the setup page, which continues from the
  README's workflow.
- Needed while writing a policy → the policy guide, at the step where the
  reader meets it.
- Needed only to look something up, such as a new option → the reference page
  it belongs to:
  - `workflow.md`: what goes in the workflow files.
  - `policy.md`: what goes in the policy file, and how files are matched.
  - `results.md`: what a run shows, and what its errors mean.

The reference has the full detail. Other pages give enough to act, then link
to it. Pages link to each other's headings, so search for links to a heading
before you change it.

Before writing, read the page you're changing and the ones its reader comes
from: they show the voice, and what the reader has already been told.

## Links and images

The README uses absolute links, because it is also shown on the Marketplace
page. Other pages link relatively.

Images live on the orphan `resource` branch and are linked by raw URL:
`https://raw.githubusercontent.com/technic960183/repo-size-guardian/resource/images/<file>`.

`tools/readme_image.py` draws the README's example comment from the action's
real output. Run it again when the comment changes. The README shows the same
policy as the script, so change them together.

## Changing this file

Change this file when the readers or the pages change. When a page goes
wrong, fix the page; it's the example the next writer copies.
