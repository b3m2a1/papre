# Paper Patch Review Editor: agent guide

Read `README.md` before changing the app or preparing manuscript patches. This
project (`papre`) is a local, human-reviewed LaTeX and code patch interface, served by Python 3.11+
with Git and an optional local TeX installation. Manuscripts stay on the user's
computer; the app does not call an LLM service.

## Working on the app

- Keep changes inside this app unless the user explicitly authorizes another
  location. Do not edit a manuscript repository when the request only concerns
  this application.
- Preserve the minimal white interface: original source on the left, update on
  the right, red removals, and green additions. Only updates are editable.
- Reuse the custom components in `papre/static/components.js` and their shared
  styles in `style.css`. Extend a shared component rather than copying it into
  another part of the interface. Native controls belong in those components.
- Keep the Python runtime dependency-free and the frontend ready to run without
  a build. CodeMirror is bundled locally; Node/npm are optional maintainer tools
  in `frontend/`. Ship the pinned bundle and dependency licenses. A free CDN
  component is allowed if needed, but prefer the existing custom components and
  avoid adding a framework for routine changes.
- Offer Hide Original / Show Original per file in the split review. Collapse the
  original labels, context, changes, and inline editor column together so Update
  uses the full width. Toggle visibility without rebuilding CodeMirror or changing
  review decisions, unsaved text, selection, or undo history. Retain visibility
  through review/context rerenders in the attached window; keep a restore control.
- Enable Apply/Undo by default in the chooser, launch options, and new windows.
  Honor an explicitly unchecked option or --read-only independently per window;
  source still changes only after the user explicitly clicks Apply or Undo.
- Preserve explicit Accept, Reject, Edit, Skip, Archive, Apply, and Undo actions.
  Review decisions do not directly modify manuscript source.
- Keep Git staging, commits, pulls, pushes, and Overleaf sync under user control.
  Do not publish this app or push a repository unless asked.

## Preparing a manuscript patch

When asked to suggest manuscript changes, produce a patch for review rather than
editing manuscript source directly. Only write to a manuscript repository's
queue when that location and action are authorized by the user's request.

1. Read the relevant current working-tree files, including uncommitted edits.
   Use that text as the baseline, not an assumed version of `HEAD`.
2. Preserve scientific meaning, numerical values, equations, citations, labels,
   and LaTeX commands unless the requested change requires otherwise. Do not
   invent results or references; explain uncertainty outside the patch.
3. Produce a Git-style unified diff with `--- a/path`, `+++ b/path`, and valid
   `@@` hunks and context. Exact-match JSON with `edits` containing `path`,
   `search`, and `replace` is also supported; escape LaTeX backslashes in JSON.
4. Both modes can modify, create, or delete nonhidden UTF-8/LF text files,
   including LaTeX, code, JSON/data, configuration, documentation, and extensionless
   files. Mode controls compilation, not file eligibility. Do not execute them.
   Use standard unified diffs with `/dev/null` on the absent side for creation/deletion.
   Both modes also review binary files as complete-file decisions: render known
   image/PDF formats and offer a download for other types.
   Include full `git diff --binary` payloads; a binary-difference notice has no data.
   Renames, changes to existing modes, hidden paths,
   symlinks, and changes inside `review_queue` are unsupported patch operations.
5. Save an authorized suggestion as a uniquely named `.patch`, `.diff`, or `.json`
   file directly inside the manuscript's `review_queue/`, or return it for the
   user to paste into **Import LLM patch**. Keep explanations outside a diff;
   JSON may include `title` and `rationale`.
6. Leave review decisions and application to the user. Do not overwrite queued
   patches or move them to `processed` or `superseded` yourself.

## Workflow invariants

- Default to automatic mode selection when attaching a repository or using
  `--repo`: use LaTeX only if the root has a nonhidden regular `.tex` file,
  otherwise Code. Do not recurse or count symlinks/directories. Keep explicit
  LaTeX/Code overrides, remember the preference independently in each window,
  and recheck automatic detection on attachment rather than during a review.
  Do not probe TeX before automatic selection resolves to LaTeX.
- Code mode (`--mode code` or the repository dialog) must not detect TeX tools,
  construct preview workers, queue compilation, show PDF/SyncTeX controls, or
  execute project code. Refuse preview API requests in code sessions. Share the
  existing review components, display code as plain text, and use bounded line
  context with More context rather than TeX section detection.
- Give every browser document an independent server session. Reloads and
  duplicated tabs fork their remembered selection. Scope all API, export, PDF,
  and image URLs to that session; no shared browser cookie may select a repository.
  Keep repository/mode identity and mutation tokens separate. Apply permission
  belongs to the requesting window, including direct proposal Apply/Undo routes.
  Selecting a repository must not replace another window's store or cancel a
  different repository's worker. Share per-repository locks and durable history
  across windows/modes; do not create competing queue databases for one repository.
- Disable review actions while saving so rapid clicks cannot be silently dropped.
- Offer Next unresolved beside the review counts and in the sticky bottom action
  bar, using the shared button component and one navigation handler. Jump through
  pending changes in displayed group/file order, skip decided changes, wrap, reveal
  collapsed whole-file content, and focus its change bar. Follow the current reading
  position when the prior destination is offscreen. Disable during saves and when
  no pending changes remain. Reuse section focusing; do not rerender editors, lose
  drafts/undo, mutate review decisions, compile, or leave the current queued patch.
- Import only enqueues a file. Opening a patch validates it against current source.
- Skip retains the queued file and saved decisions for later.
- A patch that cannot apply offers a warning with Archive; Archive moves it to
  `review_queue/superseded/`.
- Saving an edited patch preserves its previous version in `superseded`. The
  user must be able to reject the edited update afterward.
- Use the shared CodeMirror editors for editable source and reconciliation results.
  Command/Control + / uses CodeMirror's language-aware comment command, supports
  selections and undo, and never modifies the original/current column. Do not
  invent comment syntax for JSON or unknown languages. Serve editor assets locally.
- Offer optional Reconcile before Skip/Archive for inapplicable patches and when
  viewing Superseded. Match unique exact context at new offsets; require explicit
  target ranges for ambiguous/missing anchors. Use Git merge-file with a known
  saved baseline for three-way merges. Let users keep current, use the patch, or
  edit conflicts, and reject unresolved markers. Guard patch hashes, source digests,
  repository/mode identity, and review revisions through save. Saving creates new
  pending decisions and preserves the previous queue version; archive revival must
  create a new queue entry while retaining the archive. Never write source/index
  during preparation or reconciliation. Disable edits while saving.
  Reconcile mixed patches per file. Offer Keep current file to omit just that file,
  retaining the others and preserving unsaved text when toggled back. Keep range
  confirmation and conflict checks for included text files. Offer Keep current file /
  Use incoming file for complete binary/media choices; render through asset-viewer,
  never CodeMirror. Reconstruct incoming bytes with Git in isolated state, serve them
  through session-scoped, patch/source-guarded URLs, and keep blobs out of plan JSON.
  Require explicit choices for existing creation targets or changed deletions; omit
  already-matching assets. Unreconstructable files can be kept unchanged so other
  changes remain reviewable. Validate all source digests, even omitted files, on save;
  an all-omitted plan must not replace the queue entry.
- Double-clicking unchanged update/context lines or full-file source opens the
  shared inline source-region editor. Keep its original column read-only. Bound
  paragraph/section edits at existing hunks, derive new pending hunks against the
  exact source baseline, and retain previous IDs and decisions. Source edits may
  add another existing file to the current review, or create a queued review if
  none is editable. Cancel discards unsaved text. Saving must preserve the previous
  queue file and prepare a preview; it must never write manuscript source or Git's
  index. Guard the source digest, review revision, paths, and external queue edits.
- Once every change is accepted or rejected, the final accepted patch moves to
  `review_queue/processed/` with its review receipt. All-rejected patches are empty.
- Apply changes only accepted source text, leaves Git's index unchanged, and
  refuses a stale baseline. Undo refuses to overwrite subsequent edits.
- Group modified text under Text changes and complete-file operations under File
  changes. Created/deleted files have a collapsed Open To See Changed File section
  with decisions available outside it. Reuse the existing reviewer/viewer for text,
  known media, and binary-download fallback; load content lazily and preserve drafts,
  selection, undo, and open state when collapsing or rerendering.
- Review each file creation/deletion as one complete-file change. Rejecting a
  creation leaves it absent; rejecting a deletion keeps the entire file. Creation
  content is editable, including empty files; deletion content is not partially
  editable. Preserve missing-versus-empty state in export, Apply/Undo, interrupted
  operation recovery, reconciliation, and preview snapshots. A created target must
  still be absent before Apply. Never overwrite recreated/deleted/edited paths on
  Undo. Keep regular executable bits on newly created or restored deleted files;
  continue rejecting symlinks, submodules, and changes to existing file modes.
- Permit Open patch inspection for inapplicable entries, with raw text rendered
  as text and safe links to existing targets, for all regular file types. Reconstruct complete added/deleted contents from their
  individual diff in isolation, even when other hunks are stale or targets are
  absent. Expose it in the same Open To See Changed File section, read-only, with
  queue-hash and repository guards. Never apply other hunks during inspection.
  Preserve missing-modified-target explanations and all path guards.
- Render supported image/PDF changes with the shared asset viewer in both modes;
  use the same component to offer safe downloads for other binary formats.
  Review each as one whole-file decision; never open encoded bytes in a text editor.
  Keep durable binary baselines, selective export, Apply/Undo, and interrupted
  recovery. Decode binary diffs using Git only in isolated workspaces; preserve
  terminating blank lines and refuse silently ignored diff sections. Include
  selected asset bytes in LaTeX snapshots without prose annotations. Do not send
  base64 blobs to the browser or Copy LLM context. Serve SVG under a restrictive
  policy and as an image; keep PDF browser viewing. Line merges are text-only.
- PDF compilation uses a separate snapshot. Exclude queue artifacts from previews;
  retain disabled shell escape and compiler timeouts. A new PDF from an errored
  build is allowed as an explicitly marked error preview, never as a clean success.
  Reject incomplete outputs and never reuse a manuscript PDF as a failed build's output.
- Keep all new compilation state under the repository's `review_queue/build`,
  with a local ignore file. Exclude the queue/cache from source snapshots. Keep
  stable per-settings latexmk workspaces and immutable completed build artifacts.
  Preserve unchanged input mtimes, remove deleted inputs, and retain successful
  auxiliary/bibliography state. Restore failed/cancelled workspaces from the last
  successful build. Validate content and recorded external dependencies before
  reusing a PDF, including across review IDs/restarts; invalidate changed tools,
  settings, TeX search environment, and date-sensitive output. Serialize shared
  cache writes across processes. Never expose an old PDF after a failed build.
- Publish completed PDFs before optional mapping/raster work. Rasterize only on
  request; viewer switches must not compile. Cancel optional work for newer builds
  without invalidating an already published PDF. Metadata updates must preserve
  the native iframe and page fragment. Keep cache path/symlink guards.
- Compile from the selected main document's parent directory inside the snapshot,
  passing its filename to latexmk. Use that same directory for unmarked retries
  and SyncTeX queries. Resolve relative SyncTeX inputs from the build's recorded
  directory, retain snapshot containment checks, and expose repository-relative
  source paths. Keep compiler outputs in the separate build output directory.
- Prepare previews when a patch opens or saved review content changes. Keep one
  compiler/rendering worker per repository; newer requests preempt older process
  groups and discard intermediate queued builds. Reuse rendered content only with matching settings and repository inputs;
  retain the requesting review revision and current navigation metadata. A cancelled build must never publish
  output or replace the current preview. Stop workers before closing their stores.
- Display the latest completed preview automatically and reveal the first ready PDF
  by default. Respect an explicitly hidden preview pane; completed builds must still
  update its contents. Preserve generation guards so stale builds cannot replace it.
- Keep the PDF viewport free of outer padding. The main document, Open PDF link,
  expand/restore icon, and settings hamburger belong in its compact toolbar. Icons
  need tooltips and accessible labels. Viewer selection, rendered-page zoom, settings,
  and the log use the shared overlay drawer, closed by default; opening it must not
  resize the PDF. Support outside-click and Escape dismissal with keyboard focus.
- Preserve the browser PDF iframe and rendered-page alternative. Switching viewers
  should reuse the displayed PDF, without changing review state or recompiling it.
  Preserve rendered-page scroll as a page/fraction and horizontal fraction, keyed
  by repository and main document independently of patch/build IDs. Capture the
  latest position when replacing a build; restore after earlier/target image sizes
  settle. Reserve known image dimensions, clamp shortened documents, and let user
  gestures cancel delayed restoration. Stale image loads must not move a new build.
  Keep native page fragments across recompiles and leave the iframe unchanged for
  metadata-only updates; never claim access to the plugin's private manual scrolling.
  Preserve the native default and document the exact-restoration alternative.
- Color only pending safe prose in disposable proposed-preview snapshots. Never add
  annotation markup to manuscript source or exported patches; accepted/rejected edits
  have no review color. Retry unmarked compilation if markup causes an error, within
  the original timeout. Leave unsafe TeX constructs unmarked and explain the limitation.
  Permit locally grouped color inside the true/false text arguments of ifthenelse
  and three-argument ifthen, including nested branches. Do not color condition-test
  arguments or allow arbitrary open macro groups; keep branch selection and source
  line numbers intact. Verify with compiled conditional examples.
- Preserve the native PDF plugin. Use optional SyncTeX for change locations and page
  fragments for native page jumps; do not overlay it or claim to capture its mouse events.
  Double-click source navigation belongs in Rendered pages. Guard coordinates, source
  paths, repository identity and review revisions. Strip SYNCTEX_EDITOR/SYNCTEX_VIEWER
  before queries so mapping never launches a configured external command.
  Map unchanged preview lines back through insertion/deletion offsets before editing
  source outside a hunk, and refuse source changes since the preview was compiled.
- Preserve path and symlink guards, loopback binding, request-token and origin
  checks, repository identity checks, durable decisions, and revision guards.
- Render source and patch content as text, never as trusted HTML.

## Code map and verification

- `papre/core.py`: source validation, patch import, decisions, Apply/Undo, history.
- `papre/queue.py`: discovery, enqueue, version backups, processing, and receipts.
- `papre/preview.py`: compilation snapshots, logs, PDFs, and page rendering.
- `papre/annotations.py`: preview-only coloring, source paragraph ranges, SyncTeX records.
- `papre/server.py`: HTTP API, repository picker, and launch configuration.
- `papre/picker.py`: native operating-system folder selection; keep HTTP token checks,
  explicit `--browse-root` restrictions, cancellation, and the in-page fallback.
- `papre/static/`: shared UI components and browser workflow.
- `papre/assets/`: self-contained toolbar logo and favicon assets. Keep the favicon's
  simplified small-size drawing and include assets in wheels and source distributions.
- `tests/`: disposable-repository tests and optional browser verification.

Use Python 3.11+ from the chosen development environment. From the project root:

```bash
python -m pip install -e .
python -m unittest discover -s tests -v
```

The distribution, import package, and installed command are named `papre`.
`papre --check` reports available Git, LaTeX engines, and PDF tools. Keep review
state in the user data directory or an explicit `--state-dir`, and build state
in the selected repository's `review_queue/build`; never write it
beside installed package files. Include static files, logo assets, and demo fixtures when
changing distribution configuration, and verify an installed build works from
an unrelated working directory.

Run relevant tests for behavior changes. For UI changes, use the existing optional
Playwright workflow in `tests/browser_smoke.py` and inspect its screenshots in
`.runtime/qa/`. Keep test manuscripts, embedded Git repositories, review databases,
source snapshots, builds, and screenshots inside ignored `.runtime/` directories.
Documentation-only changes need a content check, not a full browser/test run.

Before committing, inspect the staged files. Include app source, demo fixtures,
tests, and documentation; exclude local environments, credentials, manuscript
repositories, queue data, review history, and generated preview artifacts.
