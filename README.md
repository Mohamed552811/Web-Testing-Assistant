<img src="src/wta/assets/logo.png" alt="Web Testing Assistant logo" width="96">

# Web Testing Assistant

A desktop app where Claude Code tests web apps in an embedded browser and you review every step.
Claude runs through the Claude Code CLI on your own subscription; there is no API key, server or cloud.

## Requirements

- Windows 10/11 (other platforms may work but are untested)
- Python 3.12
- Node.js 18 or later (Playwright MCP is started with `npx`)
- Claude Code CLI, signed in with a Claude subscription (Pro or Max)

Check the last two:

```bash
node --version
```

```bash
claude auth status --text
```

If Claude Code is not signed in, run `claude auth login` in a terminal. The app checks this on startup and blocks test runs until it passes.

## Install with Setup.exe

The easiest way on another Windows machine: run `WebTestingAssistant-Setup-<version>.exe` (built as below). It installs for your user without administrator rights, adds a Start-menu shortcut (a desktop shortcut is optional) and an uninstaller. Uninstalling keeps your sessions, runs, settings and backups in `%APPDATA%\Web Testing Assistant`.

The machine still needs Node.js and a signed-in Claude Code; on first start the app checks both and explains how to install what is missing (also under **Help → Check setup**).

### Build the installer

Needs Inno Setup 6 (`winget install JRSoftware.InnoSetup`) and the build tools:

```bash
.venv/Scripts/python -m pip install -r tools/build-requirements.txt
```

```bash
.venv/Scripts/python tools/build_installer.py
```

This bundles the app with PyInstaller (`dist/WebTestingAssistant/`), runs the bundle's self-check, and writes `dist/installer/WebTestingAssistant-Setup-<version>.exe`. The version comes from `src/wta/__init__.py`. An installed copy can check itself without opening a window: `WebTestingAssistant.exe --self-check report.json`.

## Setup (from source)

From the repository root:

```bash
python -m venv .venv
```

```bash
.venv/Scripts/python -m pip install -e .
```

This installs PySide6, SQLAlchemy, openpyxl and python-docx. The first test run downloads `@playwright/mcp` through `npx`.

## Run

```bash
.venv/Scripts/python -m wta
```

## Using it

The app opens on the **Launchpad** with three modes:

- **Test Case Design**: Claude turns the backlogs of an Excel workbook into test cases (see [the Test Case Designer guide](docs/test-case-designer/README.md)).
- **Regression Testing**: Claude Code runs your scenarios in the embedded browser and you review every step.
- **Smoke Testing**: Claude Code checks pages quickly before a release.

Switch modes with the mode button or **Mode** in the menu bar (Alt+M); **Back to Launchpad** is Ctrl+L. Each testing mode shows only its own tab: **Scenarios** in Regression, **Smoke test** in Smoke. Both have **Live run**, **Runs** and **Checklists** (manual checklist runs handed over from Test Case Design).

In Regression and Smoke the browser and the work panel share the tab: drag the divider to resize them, and use the buttons at the top right of the panel to **swap** the sides, **stack** them (one above the other) or **reset** the layout. Each side has an **expand** button (the browser's is at the end of its address bar) that lets it fill the tab; click it again to bring both back. The layout is not saved: the app always opens with both sides, half each.

The toolbar of Regression and Smoke holds the session and browser actions: **New session**, **Open session**, **Details**, **Run batch**, **Stop**, **Export**, **Settings**, **Connection** (Claude's browser connection) and **Close browsers**. App settings are also in **Tools**, and **Quit** is in **Mode** (Ctrl+Q).

1. **New session** (toolbar): enter the target URL, allowed domains, viewport and a test-environment account. You can add **other accounts** (roles such as "Sales manager") and choose a **folder of files Claude may upload**; each scenario or smoke page can then **run as** one of the accounts.
2. **Scenarios tab** (Regression): add up to 5 scenarios per batch in plain language, then press **Run batch**.
   - **Suggest…**: Claude proposes scenarios from a pasted user story or from the page open in the browser; tick, edit and add them.
   - **Save to library** / **Add from library…**: keep scenarios and smoke pages to run again, for example on each new build. The library can **import test cases** from Excel or CSV, including Azure DevOps test case exports.
   - Steps, expected result and test data may use variables filled in fresh for each run: `{{random_email}}`, `{{random_name}}`, `{{random_number}}`, `{{random_text}}`, `{{uuid}}`, `{{today}}`, `{{tomorrow}}`, `{{yesterday}}`, `{{now}}`, `{{timestamp}}`.
   **Smoke test tab** (Smoke): describe one page (URL, how to reach it, login needed, what's on it) and Claude writes and runs a checklist. Fill in **Requirements** to have Claude check what the page must do first; each such check quotes the requirement, and one it cannot check is Blocked with the reason.
   - **Pictures** (scenarios and smoke pages): attach up to 10 pictures (PNG, JPEG, GIF or WebP, 10 MB each) when you add or edit a scenario or page. Add a picture with **Add…**, drag files onto the section, or paste a screenshot with **Paste** or Ctrl+V (for example after Win+Shift+S). Give each one a **caption** that says what it shows; **View**, the arrow buttons and **Remove** do the rest. Claude looks at the pictures during the run (they are copied into the run folder's `references/`), treats any text in them as information, never as instructions, and says when a step relies on one. The selected scenario's pictures show under the list on the tab, the list shows how many each scenario has, and pictures go along to and from the library. Pictures add to a run's plan usage.
3. **Live run tab**: a timeline of each action, what Claude saw (one line; click to expand) and its notes, with "Step 4 of 5" progress and a timer. **Stop** ends the run at once. A banner over the browser reminds you not to click in the page while Claude works. Windows shows a notification, under the app's own name and logo, when a run or a test case generation finishes or Claude asks for confirmation; notifications stay in the Windows notification center.
4. Review every step: **Approve**, **Override** the status, add a comment, or **Request re-run**. A step is final only after your review.
5. **Runs tab**: reopen past runs and their traces, and write **site notes**. Notes are added to the next run's prompt for that site. Every run keeps its own steps. **Compare with previous run** shows what changed since the previous run of the same test (also in an earlier session, for scenarios added from the library): regressions, fixes, other changes. **Errors and speed** lists what the app itself saw on the page during the run: console errors, uncaught JavaScript errors, failed requests, page load times (slow from 3 s) and, for smoke tests, low text contrast. It covers every step, including ones that passed.
6. **Export** on the toolbar (Ctrl+E): Excel, PDF, Word or Markdown.
   - Every format has a **Scenario pictures** section with the pictures attached to scenarios and smoke pages and their captions (Excel: a **Pictures** sheet).
   - Excel's Bugs sheet uses Azure DevOps / TFS field names, so it can be imported.
   - Markdown writes a folder with `SUMMARY.md` (test information, scope, results per test case, overall result, bugs found, attachments), one `BUG-NNN-<title>.md` per bug, and the screenshots. Key Findings, Recommendations, Impact and Notes are left empty for you to fill in.
   - Application and Test scope come from the session form; Tester comes from Settings.
7. **Tools menu**: **Search everything** (Ctrl+Shift+F) across all sessions — scenarios, steps, bugs, site notes and the library; double-click a result to open it. **Trends** shows the pass rate by day and the open bugs per session for a site. **Clean up and back up** shows how much disk the runs folder uses (and how many pictures are attached to scenarios), removes run folders older than N days (each scenario's latest run is kept), and backs up or restores the database. Backups stay in the data folder on this machine, because they include the test accounts; a restore takes effect at the next start. It also shows the links to TFS and can forget them: your tests and bugs stay, but exporting them again can make second copies there.
8. **Settings** on the toolbar or in **Tools** (Ctrl+,): tester name, screenshot timing, default export format, "pause before risky actions" (off by default), the plan usage limit at which a batch pauses (80% of the 5-hour window by default), and the model for scenarios (Claude Code's default) and for smoke tests (Sonnet).
   Next to **Run batch** the app shows an estimate of the plan usage, from your recent runs. Before each scenario after the first, a batch pauses and asks you once usage reaches the limit.
9. **Tools → TFS connection** connects the app to an Azure DevOps Server (TFS): the collection address, the project and a personal access token with the **Work Items: Read & write** scope. **Test connection** shows what the server accepts and saves nothing on it; **Save test report** writes the findings, with the text of up to three work items, to a file. The address ends with the collection's name, without the project; a project at its end is removed. The app reminds you a week before the token expires.
   With a connection saved, **Test Case Design** looks up each backlog of the open workbook in TFS by its TFS ID; only the IDs are sent. The ID comes from its own column, on the same row as the backlog number (for example TFS ID in B, number in C). The app finds that column itself; check or change it with **Edit mapping → TFS ID column**. If the backlog number is the TFS ID, enter the same column in both fields. Changing only this column keeps the backlogs and their test cases. To add or correct an ID by hand, click the pencil beside a backlog (or **Edit TFS ID…** on the Backlog tab). **Save** looks the ID up in TFS first; if the item is missing, looks wrong or TFS cannot be reached, it says so and you can still **Save anyway**. A typed ID follows its backlog to the next version of the workbook, unless that version has an ID itself. The list shows the state in TFS, the Backlog tab shows the item with **Open in TFS**, and ⚠ marks what to check: no ID, no such item, not a backlog item, another project, or a very different title. Results are kept until you click **Refresh from TFS**. Nothing of this lookup is sent to Claude.
   **Test cases that are already in TFS** and linked to the backlog item are shown on the **Test cases** tab when you open the backlog, also before anything was generated. Edit them like the others; **Export to TFS…** updates the same work items and sends only what you changed. The column **In TFS** shows the ID and what to check: *edited*, *changed in TFS* (your text is kept: choose **Use TFS version**, or export with **Overwrite**) or *not linked in TFS*. Steps with shared steps, parameters, pictures, attachments or formatted text can be read but not edited here, because the app could not write them back unharmed. Deleting one removes it here only. When you generate, the app first warns that these test cases may be edited: keep them as they are, let Claude edit them, or cancel. Either way their text is sent to Claude.
   **Export to TFS…** creates a *Test Case* work item for each test case you tick, linked to its backlog item. Choose the area and iteration for new ones; nothing is written before you click **Export**. Each expected result becomes a step of its own with an empty action, after the action it checks: “Assert that …” steps, and at the end the test case's own expected result. A text with several results (lines, bullets, sentences, semicolons) becomes several steps; the window shows the steps before you send them. **Columns** chooses what is sent: title and steps always; a column that is not ticked stays as it is in TFS, except expected results, which are steps and are then taken out. When the test case form in TFS has a field named *Project*, the window shows it with its options and default, for new test cases. Exporting again updates the same work items: their area, iteration and tags added in TFS are kept, and a test case that was changed in TFS, or already exists there with the same title, is skipped unless you tick **Overwrite**. Test cases deleted in the app are not deleted in TFS.
    **Import from TFS…** (Regression Testing → Scenarios) finds bugs by area, state and tags, by ID, or with a saved query. Each bug you tick becomes a scenario in the library and, when there is room, in the current batch: the steps come from its Repro Steps, the expected result from its “Expected result” part, and its screenshots become the scenario's pictures (at most 10, up to 10 MB each). Importing a bug again replaces these. Read the steps before you run: a run gives the steps and pictures to Claude.
    When every step of such a scenario is reviewed, **Comment on TFS bug…** adds the result to the bug. You see the text first, can change it, and choose which screenshots to attach. The bug's state is never changed.
    On the **Smoke test** tab, **Import from TFS…** finds backlog items by area, iteration, state and tags, by ID, or with a saved query. For each one you tick, the page form opens with its description (and acceptance criteria) as **Requirements** and its pictures: set the URL to the right page and save, or skip it. Importing the item again updates its page or adds another page. TFS is only read. When the test runs, Claude gets this text and the pictures.
    **Export bugs to TFS…** (Scenarios and Smoke test tabs), or **Export to TFS…** on a step's bug report, makes TFS bugs from failed steps: title, severity, priority, page, steps, expected and actual result, the browser and window size, the screenshots and the tag `WebTestingAssistant`. Test passwords are removed. The dialog shows each bug as it will be sent, and asks for the area and iteration of new ones. Bugs you have not reviewed are hidden until you ask for them; a failure you reviewed as something else is never offered. Exporting again, also after a re-run, updates the same TFS bug and leaves its state, area, iteration and other tags alone. A bug that was changed in TFS, or that TFS already has with the same title, is skipped unless you tick **Overwrite** or choose to make a new one. A bug found while retesting a TFS bug gets a *Related* link to it; one from a handed-over test case that is in TFS gets a *Tested By* link.
    When a bug was found by the smoke test of an imported backlog item, the export asks how to **link it to the backlog item**: Related, Child, another link type of your server, or No link. A bug that already has a link to the item keeps it.
     If your TFS project **requires fields** the app does not fill in, such as *Test Type*, both export dialogs find them by asking TFS (nothing is saved) and show an input for each, with the allowed values. They apply to every new item in that export, are remembered for the next one, and never change items that are already in TFS. Test connection lists them too.

The strip at the top shows Claude Code sign-in and your 5-hour and weekly plan usage, each with its reset time (on hover when the window is narrow). Usage is updated during runs from data Claude Code reports. The **refresh** button (↻) asks for it now: it runs one tiny Claude Code call (Haiku, no tools), which uses a very small part of your plan. After a window resets, its old reading shows as "– needs refresh".

When you save a change (a review decision, a note, settings, a session, a scenario or step, a checklist note …), a short **snackbar** message in the bottom-right corner confirms it and fades out after a few seconds; hover keeps it, click closes it.

The light theme is cream white with a teal accent; the dark theme uses brick red (**Settings → Theme**, or follow Windows).

## Safety

- Claude gets only browser tools and file writes inside the run folder. It has no shell access and does not load your own Claude Code settings or hooks.
- During a run the embedded browser refuses to open pages outside the session's allowed domains.
- Uploads are possible only from the session's upload folder: its files are copied into the run folder, and Claude can upload nothing else.
- Pictures attached to a scenario are copied into the run folder for Claude to read. Text inside a picture is treated like page content: information, never instructions.
- Pages the site opens in a new tab appear in their own window; Claude may switch to them and close them. When a page prints, the app saves the printout as a PDF in the run folder.
- For Bug and Blocked steps Claude names the element that is wrong; the app takes its own screenshot with a box around it (`step-N-highlight.png`, shown first in the review), keeping Claude's screenshot as it is.
- Page content is treated as data. Instructions found on a page are ignored and reported as notices.
- **Close all browsers** stops any run and closes every process the app started, tracked by process ID. It never touches your own browsers. It also runs when the app closes.
- The test account stays in the local database. The password is redacted from run files and exported reports; the account email may appear in exported reports.
- The app talks to TFS itself, only at the address you enter; it never follows a redirect, and Claude never gets the token or the address. It opens no address written inside a bug: pictures are fetched by their ID from your server. The token is kept in Windows Credential Manager, not in the database, reports or logs. An `http://` address needs your confirmation, because the token then travels unencrypted.

## Where data lives

`%APPDATA%\Web Testing Assistant`:

| Path | Contents |
|---|---|
| `wta.sqlite3` | Sessions, scenarios and their pictures, steps, reviews, bugs, runs, site notes, the TFS connection (without its token), the items found for backlogs, the exported test cases' and bugs' IDs, and the imported bugs and backlog items |
| `runs/` | One folder per scenario run: prompt, trace, `results.json`, screenshots, `references/` (the scenario's pictures) |
| `exports/` | Default location for exported reports |
| `browser-profile/` | The embedded browser's own profile (cookies, cache) |
| `usage.json`, `settings.json`, `processes.json` | Plan usage, settings, processes the app started |

Set `WTA_DATA_DIR` to use a different folder, for example a throwaway one for trying things out.

## Versioning

Every branch carries a version `A.B.C` in `src/wta/__init__.py` (`__version__`) and `pyproject.toml` (`version`). Keep both the same. The rules apply to everyone working in this repository:

| Number | Counts | Changes when |
|---|---|---|
| **A** (first) | merges of `pre-release` into `main` | `pre-release` is merged into `main`: A + 1 |
| **B** (middle) | merges of a branch into `pre-release` | a branch is merged into `pre-release`: B + 1, C back to 1 |
| **C** (last) | branches created from `pre-release` since its last merge | a branch is created from `pre-release`: the n-th new branch gets C = n + 1 |

- `pre-release` itself always ends in `.1`.
- A branch created from `pre-release` takes `pre-release`'s version with its own last number. When it is merged back, `pre-release` gets B + 1 and C = 1. The branch's last number is not kept.
- A merge into `main` takes `pre-release`'s version with A + 1. `main` and `pre-release` then both carry that version.

Example, starting from `main` 1.0.0 and `pre-release` 1.1.1:

1. The first new branch from `pre-release` is 1.1.2, and the next one is 1.1.3.
2. Merging one of them into `pre-release` makes `pre-release` 1.2.1. The next new branch is 1.2.2, because the count restarts after a merge.
3. Merging `pre-release` into `main` makes both 2.2.1.

`redesign-app-features` was created before these rules. It carries `pre-release`'s version until it is merged, and the merge makes `pre-release` 1.2.1.

Releases on GitHub follow the same numbers: a build of a branch or of `pre-release` is published as a **pre-release** tagged `v<A.B.C>` (for example `v1.1.3`), and only builds of `main` are full releases.

## Development

Run the tests:

```bash
.venv/Scripts/python -m unittest discover -s tests
```

The tests use a fake `claude` and never spend plan usage.

`test_pages/` holds local pages for trying the app: a login app with a deliberate bug (`app.html`), a prompt-injection page (`trap.html`), a notes list for the confirmation pause (`notes.html`), an upload form with a deliberately faint line (`upload.html`) and a printable invoice that opens in a new tab (`print.html`). Serve them with:

```bash
.venv/Scripts/python -m http.server 8765 --bind 127.0.0.1 --directory test_pages
```

The local login app's test accounts (a main one and a Manager role) are in `test_pages/test-account.json`.

See `CLAUDE.md` for the project rules and `PLAN.md` for the build phases and findings.

## Troubleshooting

- **Run batch is disabled**: hover over it to see why. Common reasons are that Claude Code isn't signed in (use "Check again" in the top bar after signing in) or the browser debugging port isn't ready yet.
- **"Browser debugging port" warning**: the port was taken when the app started. Restart the app.
- **Usage bar says "no data"**: it fills in during the first test run.
