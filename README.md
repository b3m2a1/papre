# Paper Patch Review Editor

**Paper Patch Review Editor** (`papre`) is a local browser interface for reviewing LaTeX or code patches from an existing LLM chat before they change a Git repository. The white split viewer shows original source on the left, updates on the right, removals in red, and additions in green. Shared custom components keep controls and viewers consistent. Update and reconciliation editors use locally bundled [CodeMirror 6](https://github.com/codemirror/dev). Running the app requires no frontend build step, CDN connection, or LLM provider connection.

Python 3.11+ serves the UI and API using only its standard library. Git is required. LaTeX mode offers optional PDF compilation using a TeX installation. Code mode disables all compilation and PDF tools. For LLM assistance, point the agent to [AGENTS.md](AGENTS.md); it covers app conventions, patch preparation, and review safeguards.

## Install from GitHub

Use Python 3.11 or newer and install Git. The commands below assume `python` refers to your chosen Python interpreter. Create and activate a virtual environment if you do not already have one:

```bash
python -m venv .venv
```

Activate it with `source .venv/bin/activate` on macOS/Linux, or `.venv\Scripts\Activate.ps1` in Windows PowerShell. Then install from the GitHub repository:

```bash
python -m pip install "git+https://github.com/OWNER/REPOSITORY.git"
```

Replace `OWNER/REPOSITORY` with the repository containing this project's `pyproject.toml`. To select a particular release or commit, append `@REF` to the Git URL. If this project is inside a larger repository, append `#subdirectory=path/to/papre`. These are standard [pip Git installation formats](https://pip.pypa.io/en/stable/topics/vcs-support/).

The distribution name, import package, and command are all `papre`. Installing the Python package includes the browser UI, logo assets, and demo manuscript; it does not install Git, a TeX distribution, or browser test tools.

`papre/assets/` contains the toolbar logo (`papre-logo.svg`), a simplified favicon (`favicon.svg`), and ICO/PNG fallbacks at 16, 32, 48, and 64 pixels. The favicon uses a separate drawing designed for small sizes. The app serves these bundled assets locally; no external image service or frontend build is needed.

```bash
papre --check
papre
```

Open <http://127.0.0.1:8765/>. `python -m papre` accepts the same options if the console command is not on PATH. `papre --help` lists the options.

Open the HTTP address printed by the running app, rather than opening `papre/static/index.html` as a file. The styles, JavaScript modules, and repository API are served by the Python process. A `file://` page cannot load them correctly and may report missing resources or CORS errors. Keep the app process running while using the interface.

## Choose a repository

Click **Choose repository**, then **Browse…** to open your operating system's folder picker. Select the root of your Git repository and click **Attach repository**. **Review mode → Automatic** is the default: it selects **LaTeX / PDF** when the repository root contains a nonhidden regular `.tex` file, otherwise **Code**. The picker shows the detected mode before attachment. Only top-level files count, so choose **LaTeX / PDF** manually for a manuscript whose `.tex` files are all in subfolders. Symlinks and directories named with a `.tex` extension do not count. Explicit **LaTeX / PDF** and **Code** selections override detection.

You can also enter a path (including `~` for your home directory) and click **Go** or press Enter. **Browse folders in this page** provides a fallback with folder navigation and an **Up** button. The current mode appears in the toolbar. To change it, reopen **Choose repository** and attach the same folder with another mode. Automatic detection runs again on each attachment; refreshing a review does not change its mode unexpectedly.

The picker starts at the attached repository or the app's launch directory. It can navigate to other local directories by default. Use `--browse-root /path/to/folder` only when you want to restrict repository selection to that folder and its descendants; the restriction applies to both pickers. Choosing a folder does not attach it or create queue folders until you click **Attach repository**.

The native dialog uses macOS's folder chooser or Windows's folder dialog. On Linux it uses Zenity, KDialog, or Python's optional Tk support, when available. If a desktop picker is unavailable (for example, on a server without a graphical desktop), enter the path or use the in-page browser. No extra Python dependency is required for patch review.

Attaching creates `review_queue`, `review_queue/processed`, and `review_queue/superseded` if needed. Check **Enable Apply and Undo** when you want those buttons to change manuscript source. Importing, editing, and reviewing write queue artifacts and review state; manuscript source changes only when you explicitly click **Apply accepted changes** or **Undo apply**. The app does not stage, commit, pull, push, or edit `.gitignore`.

Attach a repository at launch:

```bash
papre --repo /path/to/manuscript --main main.tex --allow-write --port 8765
```

Omit `--allow-write` to disable manuscript Apply/Undo. With `--repo`, folder selection starts at that repository. The example path is a placeholder; use an appropriate path for your operating system.

For a demonstration:

```bash
papre --demo
```

This creates a Git repository containing synthetic scientific examples and queues three manuscript edits.

The [example patch](papre/demo/example.patch) targets the bundled [demo manuscript](papre/demo/main.tex). It clarifies three passages without changing its numerical values or equations. In the demo, the patch is already queued: review each change, or choose **Accept pending**, then **Apply accepted changes**. For another repository, generate a patch against that repository's current source instead.

## Code review and multiple windows

Repository attachment and `--repo` use automatic mode selection by default:

```bash
papre --repo /path/to/repository
```

Use `--mode auto` explicitly if desired, or force code mode with:

```bash
papre --mode code --repo /path/to/code --allow-write
```

Omit `--repo` to choose a repository in the browser. Use `--mode latex` or the picker's **LaTeX / PDF** option to force LaTeX mode, including for documents in subfolders. Code mode reviews existing UTF-8/LF text files up to 2 MB, including Python, JavaScript, C/C++, configuration files, documentation, and extensionless files such as `Makefile`. Binary, non-UTF-8, oversized, and CRLF files are omitted from the Files list. The same queue, original/update viewer, Accept/Reject/Edit, Skip/Archive, export, Apply/Undo, and stale-source safeguards apply. Double-click surrounding source to create pending edits; **More context** expands the editor. Code is displayed as plain text without LaTeX highlighting. No code is executed, tested, built, or deployed by the app. Code mode does not detect TeX tools, start compilation workers, or show PDF controls; preview API requests are refused.

Try `papre --mode code --demo` for the bundled [Python example](papre/demo/example.py) and [code patch](papre/demo/code-example.patch). TeX is not needed for this demo. Plain `papre --demo` retains the LaTeX demo. `papre --mode code --check` checks Git without probing TeX; `papre --repo /path/to/repository --check` uses automatic detection to choose the appropriate tool checks. Without a repository, `papre --check` lists all tools.

Open the same HTTP address in multiple tabs, windows, or browsers and choose a different repository in each. One server and port serve all of them, including a mix of code and LaTeX windows. Repository selection, mode, request token, and Apply/Undo permission belong to each window. During the server run, reloading or duplicating a tab inherits its last repository and mode, then creates a separate session so later selections cannot change another tab. Restarting the server starts new sessions from the launch options or picker.

Windows attached to the same repository share queue files and durable review history. Revision checks reject stale decisions instead of overwriting a newer review. Apply/Undo permission is separate in each window; `--allow-write` supplies its initial value, and the repository dialog can change it independently. Both modes use the same repository history, and existing LaTeX history remains compatible. Preview workers belong to repositories: compiling or changing repositories in one window does not cancel another repository's build. Same-repository LaTeX windows share the latest-request worker.

Runtime files are stored in a user data directory, independently of the installed package:

| Operating system | Default state directory |
| --- | --- |
| Linux/Unix | `$XDG_STATE_HOME/papre`, or `~/.local/state/papre` |
| macOS | `~/Library/Application Support/papre` |
| Windows | `%LOCALAPPDATA%\papre`, or `~\AppData\Local\papre` |

`--state-dir /path/to/state` overrides the parent directory for all runtime data. Repository reviews live in `repositories/<repository-key>/`; the demo lives in `demo-repo/`. Keep the state directory outside manuscript repositories and retain it to resume review decisions. Starting without `--repo` opens the picker again; reattaching the same repository restores its history. No writable files are stored in the package installation directory.

## PDF preview setup

Run `papre --check` to report the detected Git executable, `latexmk`, each supported LaTeX engine, and the PDF renderer. The app detects executables on PATH at startup, when refreshing the session, and before compiling. Available engines are enabled in the preview selector; unavailable engines are disabled. The compilation settings menu displays detection results and links to setup instructions if tools are missing. Patch review works without a TeX installation.

PDF compilation requires **latexmk** and at least one of **pdflatex**, **xelatex**, or **lualatex**. Install the distribution and document packages you need:

| Operating system | Installation |
| --- | --- |
| macOS | Download and run the [MacTeX installer](https://tug.org/mactex/mactex-download.html), including TeX Live. |
| Linux/Unix | Use your system's TeX Live packages or follow the [TeX Live installation instructions](https://tug.org/texlive/quickinstall.html); include `latexmk` and the selected engine. |
| Windows | Download and run the [TeX Live Windows installer](https://tug.org/texlive/windows.html), including `latexmk` and an engine, and let it add its binaries to PATH. |

For Debian/Ubuntu, an installation supporting the demo and the three engine choices is:

```bash
sudo apt update
sudo apt install latexmk texlive-latex-extra texlive-fonts-recommended texlive-science texlive-xetex texlive-luatex poppler-utils
```

The distribution packages provide [latexmk](https://packages.debian.org/stable/latexmk), [additional LaTeX packages](https://packages.debian.org/stable/texlive-latex-extra), and [scientific packages](https://packages.debian.org/stable/texlive-science). Other manuscripts may require additional TeX packages, fonts, or bibliography tools. After installing tools or changing PATH, open a new terminal, rerun `papre --check`, and restart the app. The app detects tools but does not install system software automatically.

Select the main document using its path within the repository. Compilation runs from that document's directory in the disposable snapshot. For example, selecting `Teaching/MentoringOnly.tex` makes `Teaching/` the working directory, so `\input{MentoringSection}`, local styles, images, and bibliography files resolve relative to it. Compiler outputs stay in the separate build directory. Patch paths and PDF source navigation continue to use paths relative to the repository root.

The **Viewer** selector in the hamburger menu defaults to **Browser PDF**, embedding the original PDF in an iframe with the browser's own zoom, search, and print controls. This keeps PDF text sharp when zooming. Choose **Rendered pages** for image previews; **Page size** controls their zoom. The viewer preference is remembered in this browser, and switching viewers uses the same compiled PDF. **Open PDF** opens the original in a separate tab. If a browser does not display embedded PDFs, use that link or the rendered-page view.

Poppler's `pdftoppm` or Ghostscript is optional for rendered pages in the preview pane. If neither is detected, that view falls back to the browser's PDF viewer. Windows Ghostscript console executables (`gswin64c`/`gswin32c`) are also detected.

In **Proposed changes**, pending prose edits are colored green in the PDF itself, including the native browser viewer and the Open PDF link. Prose inside either text branch of `\ifthenelse{test}{true text}{false text}` (or the three-argument `\ifthen` form) is supported, including nested conditionals. The condition and unselected branch retain their original behavior. Accepted text uses the manuscript's normal colors; rejected text is excluded and the original is unmarked. Coloring only changes the disposable compilation snapshot. It never enters exported patches, applied source, or Git. Preamble edits, structural commands, incomplete changed groups/math, unknown open macro arguments, verbatim content, and non-TeX files are left uncolored to preserve compilation behavior. If a marked build errors, the app retries unmarked source within the same compilation time budget and reports that coloring was disabled in the settings menu.

When `synctex` is available, a completed review preview adds **PDF p. N · source ¶ N** to each change bar and the preview toolbar. The paragraph number refers to blank-line-separated paragraphs in the selected source file; it is not a count of visually formatted PDF paragraphs. SyncTeX locations are approximate, and deleted text points to surviving context. **Scroll to Section** scrolls rendered pages directly, or requests a native PDF page jump using `#page=N`. Browser support for PDF fragments varies; the page and source paragraph remain visible as a fallback. Chromium's implementation documents its [PDF fragment parameters](https://chromium.googlesource.com/chromium/src/+/HEAD/chrome/browser/resources/pdf/open_pdf_params_parser.ts). Mapping uses the [SyncTeX command-line tool](https://github.com/jlaurens/synctex/blob/master/man1/synctex.1), included with typical TeX distributions; `papre --check` reports whether it is available.

Double-click text in **Rendered pages** to return to its review section, or open an editor for surrounding source when it is outside the patch. The app maps the click through the build's SyncTeX file, reconciles preview line offsets with original source, and refuses an outdated preview or review revision. Native browser PDF viewers own their mouse events and expose no portable double-click callback to the parent app; their viewer, text selection, zoom, and print behavior remain intact. Source editing is also available directly in the split diff and full-file view with either PDF viewer.

## Queue workflow

The selected repository contains:

```text
review_queue/
  suggested-edit.patch          # awaiting or undergoing review
  processed/
    suggested-edit.patch        # accepted changes after every decision is resolved
    suggested-edit.patch.review.json
  superseded/
    suggested-edit.<version>.patch
```

1. Paste a unified diff or JSON response into **Import LLM patch**, or choose a patch file, then click **Add to queue**. Import writes a file into `review_queue` and opens it for review. You can also place `.patch`, `.diff`, or `.json` files there using another tool; the interface discovers them automatically. Enqueuing by itself does not apply or validate a patch.
2. Opening a patch checks it against the current working-tree text, including uncommitted changes. If it cannot apply, a warning offers **Archive**, which moves it to `superseded`, or **Skip**, which leaves it queued for later. Skipped patches are listed separately and retain saved decisions.
3. Click **Accept**, **Reject**, or **Edit** for each change. Only the update is editable. **Cancel edit** discards an unsaved edit. **Save edit** writes the revised patch and preserves the previous file in `superseded`; a changed edit returns to pending for another Accept/Reject decision. **Restore suggestion** is available after a saved edit. You can still reject your own update. **Accept pending** and **Reject pending** resolve all remaining changes.
4. Review context defaults to ten lines around each change. Choose three, thirty, or **Full file**, or expand a hidden unchanged region. Double-click an unchanged line in the **Update** column to temporarily edit its surrounding paragraph. **Edit section** includes more context, stopping at existing changes and limiting very long sections to 400 lines. The original stays visible and read-only beside the text editor. **Save as patch** compares the edited block with the original source and adds its differences as new pending changes, retaining every existing change's ID and Accept/Reject decision. The previous patch goes to `superseded`; the new changes can be accepted, rejected, or edited again. **Cancel edit** discards the unsaved block. **Open full file** and the sidebar file list offer the same editor, including for source files outside the current patch. Double-click a line already belonging to a change to edit that change instead. With no editable review open, saving creates a new queued patch. Enter or F2 on a focused source line also opens the editor. Stale source, overlapping changes, and stale review revisions are refused; refresh before editing again. The manuscript and Git index stay unchanged until Apply.
5. When every change is decided, the patch moves into `processed`. It contains only accepted changes; its adjacent `.review.json` receipt retains the decisions and rejected suggestions. An all-rejected patch is empty and has a receipt. Before applying, you can reopen a processed review and change decisions; saving an edit that needs review returns the patch to the queue. Earlier versions are retained in `superseded`.
6. In LaTeX mode, opening a valid patch, accepting/rejecting a change, or saving an edit prepares a PDF in the background, even with the preview panel hidden. It uses the selected main document, engine, strict-error setting, and **Proposed changes** (accepted and pending, excluding rejected), **Accepted changes**, or **Working tree** version. Changing a compilation setting also prepares a preview. A newer request cancels the previous compiler and page renderer; intermediate queued requests are discarded. The latest completed preview displays automatically; the first ready PDF opens the preview pane. If you explicitly hide the pane with **PDF preview**, builds continue updating it without reopening it. **Compile preview** in the hamburger menu is optional: it checks for changed repository inputs and reuses the matching finished build or waits for the latest running build. While preparing a replacement, an existing displayed PDF stays visible with its status marked. Repository input changes invalidate cached builds. Compilation uses a separate snapshot with bibliography processing and does not modify the manuscript. Errors are available in the compilation log.

   **Hide sidebar** frees more space, and dragging either vertical divider adjusts the sidebar or PDF width. Focus a divider and use Left/Right arrows for keyboard resizing (Shift for larger steps). Widths and sidebar visibility are remembered in this browser. The main-document chooser is the preview title. **Open PDF**, the expand/restore icon, and the hamburger share its toolbar, and the PDF fills the remaining area without outer padding. The hamburger opens **Compilation settings** as a sliding overlay, closed by default, with **Viewer**, rendered-page zoom, version, engine, strict-error options, **Compile preview**, and **Show log**. Opening it keeps the PDF at the same size. Close it with **Close**, the hamburger, a click outside, or Escape. **Compile preview** closes the overlay while displaying the build. The outward-arrows icon (**Expand PDF** tooltip) fills the workspace; the inward-arrows icon (**Restore split view** tooltip) or Escape restores your previous layout. Both icons retain accessible button labels. Escape closes an open settings overlay first. **Viewer** switches between the original browser PDF and rendered pages; **Page size → Fit width** fits rendered pages to the available width.
7. **Apply accepted changes** checks the baseline again, then modifies only accepted manuscript text in the working tree. **Export accepted patch** works with Apply disabled. Review the Git diff, commit, and use your existing Overleaf Git sync workflow. **Undo apply** restores the baseline only if the files still match the applied result; it refuses to overwrite later edits and leaves the index unchanged.

The queue is polled while the page is open. Editing a queued file externally preserves its previously known version and starts a fresh review. Changing manuscript source externally invalidates the old baseline; archive the stale patch and provide a replacement against the current source. Queue files can appear as untracked files in Git status unless you choose to ignore them in your repository.

**Copy LLM context** copies a prompt and selected current source files for use in your existing chat. The app does not contact an LLM provider. **Git status and history** shows repository status and saved review activity.

## Patch formats

Git-style unified diff, optionally inside a Markdown code fence:

```diff
--- a/main.tex
+++ b/main.tex
@@ -1,2 +1,2 @@
 \section{Results}
-This is due to the fact that the force lowers the barrier.
+The force lowers the activation barrier.
```

The importer uses Git in an isolated copy and recounts hunk lengths, tolerating incorrect line counts when the source context is valid. It does not silently fuzzy-match text. Generated patches can be applied with `git apply reviewed.patch`.

An exact-match JSON alternative:

```json
{
  "title": "Clarify the result",
  "rationale": "Remove unnecessary wording while retaining scientific meaning.",
  "edits": [
    {
      "path": "main.tex",
      "search": "This is due to the fact that the force lowers the barrier.",
      "replace": "The force lowers the activation barrier."
    }
  ]
}
```

Each search must match exactly once. Include surrounding text when needed for uniqueness. Escape LaTeX backslashes in JSON (`\\section`, for example). Multiple edits to one file run in order. After an imported JSON patch is revised, it is saved as a unified `.patch`; the prior JSON remains in `superseded`.

## Editing comments and reconciling outdated patches

Update editors, source-region editors, and editable reconciliation results share CodeMirror. **Command + /** on macOS or **Control + /** toggles comments on the selected lines; with no selection it toggles the current line. Standard undo restores the change. TeX uses `%`, Python uses `#`, and supported languages use their own line or block syntax. Formats without defined comment syntax, including JSON, do not receive invented comments. The original/current side stays read-only. Saving still updates the review patch, and Reject remains available.

When a loaded patch cannot apply, its warning offers **Reconcile** alongside **Skip** and **Archive**. An archived patch also offers **Reconcile** when opened from **Superseded**. This step is optional. It shows the current file on the left and an editable proposed resolution on the right, using CodeMirror's merge viewer.

The normal importer already accepts many line-number offsets when unchanged context matches. Reconciliation searches exact patch context at its current position, including moved start/end context. When a saved review baseline exists, Git performs a three-way merge of the baseline, current source, and patch update, preserving unrelated current edits. A standalone unified diff supplies only hunk context, so ambiguous or absent anchors require confirmation of **Start line** and **Lines to replace**. The displayed context and matching line numbers help locate the intended region. Confirming a different range rebuilds that file's candidate; changing the range after editing asks before discarding its resolution edits.

For conflicts, choose **Keep current**, **Use patch**, or edit the resolved update. All target ranges and conflict markers must be resolved before saving. **Save reconciled patch** creates fresh pending changes against the current source; prior Accept/Reject decisions are reset for the new review. The queued patch's previous version goes to `superseded`. Reviving an archived patch creates a new queue entry and retains the original archive. Cancel leaves the patch and source untouched. Nothing changes repository source or Git's index until the user explicitly applies accepted changes. A changed source, patch file, or review revision blocks saving and requires reopening reconciliation.

## Extension points and limits

- `papre/reconcile.py`: context relocation and Git three-way merge preparation, with explicit target confirmation for ambiguous matches.
- `papre/static/editor.js`: shared CodeMirror update and merge editors. `frontend/` contains the pinned development dependencies and bundle entry point; users receive the ready-made local bundle.
- `papre/core.py`: repository validation, isolated import, review decisions, patch generation, Apply/Undo, baseline checks, and SQLite history.
- `papre/queue.py`: directory discovery, enqueue, skip, archive, version preservation, processing, and review receipts.
- `papre/preview.py`: snapshots, the latest-request background worker, process cancellation, preview reuse, timeouts, logs, PDFs, and rendered pages.
- `papre/server.py`: directory browser, repository attachment, loopback HTTP API, request protection, and launcher configuration.
- `papre/picker.py`: native desktop folder dialogs with cancellation and an in-page fallback.
- `papre/static/components.js`: shared custom controls, settings drawers, resizable dividers, and split/source viewers. `app.js` coordinates the workflow; `layout.js` manages panel widths and expanded PDF viewing; `style.css` defines their appearance.

LaTeX mode changes existing UTF-8/LF `.tex`, `.bib`, `.sty`, `.cls`, and `.bst` files up to 2 MB. Code mode accepts any existing nonhidden UTF-8/LF text file within the same limit. It excludes file creation/deletion, renames, permission changes, binary patches, hidden paths, symlinks, Git's quoted path syntax, and changes inside `review_queue`. Ordinary filenames containing spaces and existing dirty worktrees are supported. Queued patches are limited to 16 MB.

Previews copy tracked and nonignored regular files, including images. Queue artifacts, ignored assets, external symlinks, and hidden files are omitted. Snapshots are limited to 64 MB per file and 256 MB total. Compilation stops after 120 seconds. Rendering stops after 45 seconds and displays up to 50 pages; the original PDF includes all pages. Builds and logs remain in review state; old `builds/` folders can be removed while the server is stopped.

Compilation continues through recoverable LaTeX errors by default. If the engine produces a new PDF, the app displays it as **Preview with errors**, with a warning and the compilation log. Check **Stop on first error** to request the stricter compiler behavior. Error previews may omit content or have incorrect formatting. Missing required packages or fatal errors can prevent any PDF from being generated; these builds show the error and produce no new preview. Package and class lookup uses the selected TeX installation on PATH. `papre --check` prints the detected tool paths; use an up-to-date TeX distribution containing the manuscript's packages. A PDF stored in the manuscript repository is never reused as output from a failed build.

The compiler disables shell escape and automatic `latexmkrc` execution and restricts TeX input/output paths. It is intended for trusted local manuscripts and is not an operating-system sandbox. Packages such as `minted` or custom `.latexmkrc` rules require an extension to the compiler adapter. Local TeX versions and packages may render differently from Overleaf. A preview produced despite errors is explicitly distinguished from a successful compilation; incomplete PDF files are not served.

The server binds only to loopback and guards mutations with a request token and repository identity. Each window has its own repository selection, mode, token, and Apply/Undo permission. Session-scoped API and download URLs keep requests attached to that selection. Saved decisions use revisions to prevent competing edits from silently overwriting each other. If an Apply/Undo operation is interrupted, startup compares recovery snapshots with source and locks ambiguous results instead of overwriting files.

## Development and verification

From a source checkout, install the app in editable mode:

```bash
python -m pip install -e .
python -m unittest discover -s tests -v
```

The tests use disposable repositories inside ignored `.runtime/tests/`. They cover review decisions, selective Apply/Undo, index preservation, stale source, path guards, queue discovery and versioning, skipped/processed/superseded states, recovery, repository selection, request protection, tool detection, and snapshot compilation. Compilation checks skip when the required tools are unavailable.

For optional browser verification and distribution builds:

```bash
python -m pip install -e ".[dev]"
python -m playwright install chromium
python tests/browser_smoke.py
python tests/browser_code_smoke.py
python -m build
```

The browser workflow checks the directory picker, white split viewer, context expansion, update-only editing and rejection, version backups, persistence, processing, PDF preview, sidebar visibility, draggable and keyboard-resizable widths, expanded PDF viewing, compact preview controls, settings overlay dismissal and focus, edge-to-edge iframe sizing, export, Apply/Undo, Skip/Archive, and external queue changes. It needs `latexmk`, `pdflatex`, and Poppler or Ghostscript. Screenshots go to `.runtime/qa/`. Playwright and the build frontend are development tools, not app runtime dependencies.

`run-local.sh` is a convenience launcher for a source checkout on macOS/Linux. It uses `python3` by default; set `PAPRE_PYTHON` to choose another interpreter. Installed users can use the `papre` command from any working directory.

`pyproject.toml` defines the build backend, package metadata, console command, and optional development dependencies. `MANIFEST.in` includes source assets and development documentation in source distributions. The root `.gitignore` excludes runtime data, environments, credentials, caches, and generated artifacts while retaining demo sources and patch fixtures.

The code browser workflow verifies code editing, review/export/Apply/Undo, source-region edits, hidden PDF controls, independent windows on one port, reload/duplicate isolation, and a simultaneous LaTeX session. Its final PDF check uses the same TeX tools as the LaTeX workflow. Backend code-mode tests assert that TeX discovery is never called.

To refresh the bundled editor during development, use Node.js and npm only for this step:

```bash
cd frontend
npm ci --ignore-scripts
npm run build
```

The lockfile pins editor dependencies. Commit the updated `papre/static/vendor/codemirror.js` and `LICENSES.txt` together with the frontend sources and lockfile. The Python installation and local server do not invoke npm. `python tests/browser_editor_reconcile.py` checks comments, undo, conflict resolution, archive revival, and local-only editor assets.
