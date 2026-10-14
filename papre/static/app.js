import {$, $$, node, button} from './components.js';
import {revealPreview, setReviewMode} from './layout.js';
import {conflicts} from './editor.js';
let session, entry = null, proposal = null, sourcePath = null, busy = false, lastBuild = null, directory = null;
let importFilename = null, warningEntry = null, toastTimer, polling = false, opening = 0, buildGeneration = 0, queueGeneration = 0;
const drafts = new Map(), editing = new Set(), expanded = new Set();
let previewRun = null, previewRequests = Promise.resolve(), waitingForPreview = false;
let focusedChange = null, pdfTarget = '';
let contextEdit = null, sourceText = '', sourceDigest = null, contextGeneration = 0;
let browserSession = null;
let reconciliation = null, archivedPath = null, reconcileGeneration = 0;
const sessionUrl = path => {
  const url = new URL(path, location.origin);
  if (browserSession) url.searchParams.set('session', browserSession);
  return url.pathname + url.search + url.hash;
};
async function initializeSession() {
  let resume = null;
  try { resume = sessionStorage.getItem('papre.session'); } catch { /* Optional persistence. */ }
  session = await api('/api/session');
  session = await api('/api/sessions', {resume});
  browserSession = session.id;
  try { sessionStorage.setItem('papre.session', browserSession); } catch { /* Review still works. */ }
}
const unsavedEdits = () => drafts.size || contextEdit && (contextEdit.draft ?? contextEdit.before) !== contextEdit.before;
function toast(message, error = false) {
  $('#toast').textContent = message; $('#toast').classList.toggle('error', error); $('#toast').hidden = false;
  clearTimeout(toastTimer); toastTimer = setTimeout(() => { $('#toast').hidden = true; }, error ? 10000 : 4000);
}
async function api(path, data) {
  const options = data === undefined ? {} : {method: 'POST', headers: {'Content-Type': 'application/json',
    'X-Review-Token': session.token, ...(session.repo_key ? {'X-Repository-Key': session.repo_key} : {})}, body: JSON.stringify(data)};
  const response = await fetch(sessionUrl(path), options), result = await response.json();
  if (!response.ok) { const error = new Error(result.error || `Request failed (${response.status})`); error.status = response.status; throw error; }
  return result;
}
function safeNavigate(allowBusy = false) {
  if (busy && !allowBusy) return false;
  if (unsavedEdits() && !confirm('Discard the unsaved update edit?')) return false;
  contextGeneration++; contextEdit = null;
  drafts.clear(); editing.clear(); expanded.clear(); return true;
}
const hunks = () => proposal ? proposal.files.flatMap(file => file.hunks) : [];
const activeEntries = () => session.queue.entries.filter(item => !item.path.includes('/') && item.status !== 'skipped');
function previewStale() { if (lastBuild && !previewRun) $('#build-badge').textContent = 'Recompile to update'; }
async function refreshSession() {
  const next = await api('/api/session');
  const changedRepo = session && (session.repo_key !== next.repo_key || session.mode !== next.mode);
  session = next;
  if (changedRepo) { invalidatePreview(); waitingForPreview = false; entry = proposal = sourcePath = null; contextEdit = null; contextGeneration++; drafts.clear(); editing.clear(); expanded.clear(); lastBuild = null; clearPreview(); }
  $('#repo-path').textContent = session.repo?.root || 'No repository selected';
  $('#branch').textContent = session.repo?.branch || '';
  $('#repo-state').textContent = session.repo ? (session.repo.dirty ? 'Modified' : 'Clean') : '';
  $('#review-mode').textContent = session.mode === 'code' ? 'Code review' : 'LaTeX review';
  setReviewMode(session.mode);
  $('#patch-input').placeholder = session.mode === 'code' ? '--- a/src/main.py\n+++ b/src/main.py\n@@ -1 +1 @@\n-return 0\n+return 1' :
    '--- a/main.tex\n+++ b/main.tex\n@@ -1 +1 @@\n-Original text\n+Updated text';
  for (const id of ['import-open', 'context-open', 'git-open']) $('#' + id).disabled = !session.repo;
  $('#demo-patch').hidden = !session.demo;
  const selected = $('#main-file').value; $('#main-file').replaceChildren();
  if (session.mode === 'latex') {
    for (const file of session.files.filter(path => path.endsWith('.tex'))) {
      const option = node('option', '', file); option.value = file; $('#main-file').append(option);
    }
    $('#main-file').value = session.files.includes(selected) ? selected : session.main;
    for (const option of $$('#engine option')) option.disabled = !session.compiler.engines.includes(option.value);
    if (!session.compiler.engines.includes($('#engine').value)) $('#engine').value = session.compiler.engines[0] || 'pdflatex';
    $('#compiler-status').textContent = 'Detected engines: ' + (session.compiler.engines.join(', ') || 'none') +
      '. latexmk: ' + (session.compiler.latexmk ? 'available' : 'not found') + '.';
    $('#latex-install').href = session.compiler.installation.url;
    $('#latex-install').textContent = session.compiler.can_compile ? 'LaTeX setup help' : session.compiler.installation.title;
    $('#latex-install').title = session.compiler.installation.text;
  }
  renderNav(); previewHint();
}
function renderNav() {
  const pending = activeEntries(), skipped = session.queue.entries.filter(item => item.status === 'skipped');
  const processed = session.queue.entries.filter(item => item.path.startsWith('processed/'));
  for (const [list, items, count] of [['queue-list', pending, 'queue-count'], ['skipped-list', skipped, 'skipped-count'], ['processed-list', processed, 'processed-count']]) {
    $('#' + count).textContent = items.length; $('#' + list).replaceChildren();
    for (const item of items) {
      const control = button(item.title, () => { if (safeNavigate()) openEntry(item.id).catch(error => toast(error.message, true)); }, 'nav');
      control.setAttribute('pressed', String(entry?.id === item.id && !sourcePath));
      const state = item.error ? 'Cannot apply' : item.proposal_status === 'applied' ? 'Applied' : item.status === 'processed' ? 'Reviewed' :
        item.counts ? `${item.counts.pending} pending` : item.status;
      control.setAttribute('detail', `${item.path} · ${state}`); $('#' + list).append(control);
    }
    if (!items.length) $('#' + list).append(node('div', 'sidebar-empty', list === 'queue-list' ? 'No pending patches.' : 'None'));
  }
  $('#archive-count').textContent = session.queue.archives.length; $('#archive-list').replaceChildren();
  for (const archive of session.queue.archives) {
    const control = button(archive.name, async () => {
      try { archivedPath = archive.path; $('#archived-text').textContent = (await api('/api/queue/text?path=' + encodeURIComponent(archive.path))).text;
        $('#archive-dialog').showModal(); } catch (error) { toast(error.message, true); }
    }, 'nav'); $('#archive-list').append(control);
  }
  $('#file-list').replaceChildren();
  for (const file of session.files) {
    const control = button(file, () => { if (safeNavigate()) showSource(file).catch(error => toast(error.message, true)); }, 'nav');
    control.setAttribute('pressed', String(sourcePath === file)); $('#file-list').append(control);
  }
}
async function openEntry(id) {
  contextGeneration++; contextEdit = null;
  invalidatePreview();
  const generation = ++queueGeneration; opening++;
  try {
    const result = await api(`/api/queue/${id}/open`, {});
    if (generation !== queueGeneration) return;
    entry = result.entry; proposal = result.proposal; sourcePath = null;
    sessionStorage.setItem('review-entry:' + session.repo_key, id);
    $('#preview-selection').value = proposal?.status === 'reviewing' ? 'proposed' : 'working';
    await refreshSession();
    if (generation !== queueGeneration) return;
    renderReview(); warmPreview();
    if (result.warning) showWarning(id, result.warning);
  } catch (error) { cancelBackgroundPreview(); throw error; }
  finally { opening--; }
}
function showWarning(id, message) {
  warningEntry = id; $('#warning-text').textContent = message;
  const item = session.queue.entries.find(item => item.id === id);
  $('#warning-skip').disabled = Boolean(item?.path.includes('/'));
  if (!$('#warning-dialog').open) $('#warning-dialog').showModal();
}
function renderReview() {
  $('#review-view').hidden = false; $('#source-view').hidden = true;
  const valid = proposal && entry?.status !== 'invalid';
  const active = valid && proposal.status === 'reviewing';
  $('#proposal-title').textContent = entry?.title || (session.repo ? 'Review queue' : 'Choose a repository to review patches');
  $('#proposal-info').textContent = entry ? `${entry.path} · ${entry.status}` : session.repo ? session.queue.root : 'Patches are read from review_queue in the selected repository.';
  $('#proposal-rationale').textContent = proposal?.rationale || ''; $('#proposal-rationale').hidden = !proposal?.rationale;
  $('#skip').hidden = !entry || entry.path.includes('/'); $('#skip').disabled = busy;
  $('#next').hidden = !session.repo; $('#next').disabled = !activeEntries().some(item => item.id !== entry?.id);
  $('#review-toolbar').hidden = !proposal; $('#apply-bar').hidden = !proposal;
  $('#changes').replaceChildren();
  if (!proposal) {
    const empty = node('p', 'empty-state', entry?.error || 'Add a patch to review_queue or choose one from the list.');
    $('#changes').append(empty);
    if (entry?.error) {
      $('#changes').append(button('Reconcile', () => startReconciliation({entry: entry.id})), button('Archive', () => archiveEntry(entry.id)));
    }
    return;
  }
  const counts = proposal.counts;
  $('#review-counts').textContent = `${counts.pending} pending · ${counts.accepted} accepted · ${counts.rejected} rejected`;
  $('#accept-all').disabled = !active || !counts.pending || busy || Boolean(contextEdit);
  $('#reject-all').disabled = !active || !counts.pending || busy || Boolean(contextEdit);
  if (!valid) {
    const warning = node('div', 'form-error', entry.error || 'This patch cannot apply to the current repository.');
    warning.append(button('Reconcile', () => startReconciliation({entry: entry.id})), button('Archive', () => archiveEntry(entry.id))); $('#changes').append(warning);
  }
  for (const file of proposal.files) {
    const diff = node('review-diff'); $('#changes').append(diff);
    diff.model = {file, context: $('#context-size').value, active, busy: busy || Boolean(contextEdit), savingSource: busy,
      drafts, editing, expanded, contextEdit, mode: session.mode, locations: previewLocations()};
  }
  $('#apply').hidden = proposal.status !== 'reviewing'; $('#undo').hidden = proposal.status !== 'applied';
  $('#apply').disabled = !active || busy || !session.allow_write || counts.pending > 0 || counts.accepted === 0 || drafts.size > 0 || Boolean(contextEdit);
  $('#undo').disabled = busy || !session.allow_write || Boolean(contextEdit);
  $('#export-patch').href = sessionUrl(`/api/proposals/${proposal.id}/patch?selection=accepted`);
  $('#apply-summary').textContent = proposal.status === 'applied' ? 'Accepted changes applied' : proposal.status === 'undone' ? 'Apply undone' :
    counts.pending ? `${counts.pending} changes remain` : counts.accepted ? `${counts.accepted} accepted changes · moved to processed` : 'All changes rejected · moved to processed';
  $('#apply-note').textContent = drafts.size || contextEdit ? 'Save or cancel your update edit.' : !session.allow_write ? 'Apply is disabled. Enable it when attaching the repository.' :
    proposal.status === 'reviewing' ? 'Review decisions are saved. Repository source changes only when you click Apply.' : 'Review history is retained.';
  previewHint();
  updatePdfLocations();
}
$('#changes').addEventListener('open-source', event => {
  if (safeNavigate()) showSource(event.detail).catch(error => toast(error.message, true));
});
$('#changes').addEventListener('draft-change', () => { $('#apply').disabled = true; $('#apply-note').textContent = 'Save or cancel your update edit.'; });
$('#changes').addEventListener('review-action', event => {
  if (busy) return;
  const {action, id, decision, new: update} = event.detail;
  const hunk = hunks().find(h => h.id === id);
  if (action === 'preview-section') scrollToPdf(id);
  else if (action === 'edit') { if (contextEdit) return; editing.add(id); renderReview(); $(`article[data-hunk="${id}"] source-editor`)?.focus(); }
  else if (action === 'cancel') { editing.delete(id); drafts.delete(id); renderReview(); }
  else if (action === 'save') updateDecisions([{id, new: update, decision: update === hunk.new ? hunk.decision : 'pending'}]);
  else if (action === 'decision') updateDecisions([{id, decision, ...(drafts.has(id) ? {new: drafts.get(id)} : {})}]);
});
async function updateDecisions(decisions) {
  if (busy || contextEdit) return; busy = true; queueGeneration++;
  invalidatePreview();
  renderReview();
  try {
    const result = await api(`/api/queue/${entry.id}/review`, {revision: proposal.revision, decisions});
    entry = result.entry; proposal = result.proposal;
    for (const decision of decisions) { drafts.delete(decision.id); editing.delete(decision.id); }
    await refreshSession(); warmPreview();
  } catch (error) {
    cancelBackgroundPreview();
    toast(error.message, true);
    if (/changed since import|could not be applied|does not apply/.test(error.message)) showWarning(entry.id, error.message);
  } finally { busy = false; renderReview(); }
}
for (const [id, decision] of [['accept-all', 'accepted'], ['reject-all', 'rejected']]) {
  $('#' + id).addEventListener('click', () => updateDecisions(hunks().filter(h => h.decision === 'pending').map(h =>
    ({id: h.id, decision, ...(drafts.has(h.id) ? {new: drafts.get(h.id)} : {})}))));
}
for (const action of ['apply', 'undo']) $('#' + action).addEventListener('click', async () => {
  if (busy || contextEdit) return; busy = true; queueGeneration++; renderReview();
  try {
    const result = await api(`/api/queue/${entry.id}/${action}`, {revision: proposal.revision});
    entry = result.entry; proposal = result.proposal; await refreshSession();
    $('#preview-selection').value = 'working'; warmPreview(); toast(action === 'apply' ? 'Accepted changes applied.' : 'Apply undone.');
  } catch (error) { toast(error.message, true); if (action === 'apply' && /changed since import|does not apply/.test(error.message)) showWarning(entry.id, error.message); }
  finally { busy = false; renderReview(); }
});
async function nextEntry(exclude = entry?.id) {
  invalidatePreview();
  const next = activeEntries().find(item => item.id !== exclude);
  entry = proposal = null; sourcePath = null;
  if (next) await openEntry(next.id);
  else { sessionStorage.removeItem('review-entry:' + session.repo_key); renderReview(); cancelBackgroundPreview(); }
}
async function skipEntry(id) {
  if (busy || !safeNavigate()) return;
  busy = true; queueGeneration++;
  try {
    await api(`/api/queue/${id}/skip`, {}); $('#warning-dialog').close(); warningEntry = null;
    await refreshSession(); await nextEntry(id); toast('Skipped. The patch remains in review_queue.');
  } finally { busy = false; renderReview(); }
}
async function archiveEntry(id) {
  if (busy || !safeNavigate()) return;
  busy = true; queueGeneration++;
  try {
    await api(`/api/queue/${id}/archive`, {}); $('#warning-dialog').close(); warningEntry = null;
    await refreshSession(); await nextEntry(id); toast('Patch moved to superseded.');
  } catch (error) { toast(error.message, true); }
  finally { busy = false; renderReview(); }
}
$('#skip').addEventListener('click', () => skipEntry(entry.id).catch(error => toast(error.message, true)));
$('#next').addEventListener('click', () => { if (safeNavigate()) nextEntry().catch(error => toast(error.message, true)); });
$('#warning-skip').addEventListener('click', () => skipEntry(warningEntry).catch(error => toast(error.message, true)));
$('#warning-archive').addEventListener('click', () => archiveEntry(warningEntry));
$('#warning-reconcile').addEventListener('click', () => startReconciliation({entry: warningEntry}));
$('#archive-reconcile').addEventListener('click', () => startReconciliation({path: archivedPath}));
async function startReconciliation(source) {
  if (busy || !safeNavigate()) return;
  const generation = ++reconcileGeneration, repo = session.repo_key;
  busy = true; renderReview();
  try {
    const plan = await api('/api/reconcile', source);
    if (generation !== reconcileGeneration || repo !== session.repo_key) return;
    reconciliation = {...plan, source, repo};
    $('#warning-dialog').close(); $('#archive-dialog').close();
    $('#reconcile-error').hidden = true; renderReconciliation(); $('#reconcile-dialog').showModal();
  } catch (error) { toast(error.message, true); }
  finally { busy = false; renderReview(); reconciliationStatus(); }
}
function reconciliationStatus() {
  if (!reconciliation) return;
  const targets = reconciliation.files.reduce((count, file) => count + file.hunks.filter(hunk => !hunk.confirmed).length, 0);
  const remaining = reconciliation.files.reduce((count, file) => count + conflicts(file.result).length, 0);
  const changed = reconciliation.files.some(file => file.result !== file.current);
  $('#reconcile-status').textContent = targets ? `${targets} target ranges need confirmation.` : remaining ?
    `${remaining} conflicts remain. Choose a side or edit the resolved update.` : changed ?
      'Ready to save as pending changes for review.' : 'No changes remain relative to current source.';
  $('#reconcile-save').disabled = busy || Boolean(targets || remaining) || !changed;
}
function renderReconciliation() {
  $('#reconcile-files').replaceChildren();
  for (const file of reconciliation.files) {
    const section = node('section', 'reconcile-file'); section.append(node('h3', '', file.path), node('p', 'muted', file.method));
    for (const hunk of file.hunks) {
      const region = node('details', 'reconcile-target'); region.open = !hunk.confirmed;
      region.append(node('summary', '', hunk.confirmed ?
        `${hunk.exact ? 'Patch context matched' : 'Target confirmed'} at line ${hunk.start + 1} (originally ${hunk.original_line})` :
        `Confirm target for change ${Number(hunk.id.slice(1)) + 1}: ${hunk.candidates.length ? 'multiple matching locations' : 'context differs'}`));
      region.append(node('pre', 'reconcile-context', hunk.old));
      const controls = node('div', 'control-row');
      const start = node('input'), length = node('input'); start.type = length.type = 'number';
      start.min = '1'; start.value = hunk.start + 1; length.min = '0'; length.value = hunk.end - hunk.start;
      for (const [label, input] of [['Start line', start], ['Lines to replace', length]]) {
        const field = node('ui-field'); field.setAttribute('label', label); field.append(input); controls.append(field);
      }
      const locate = button('Confirm target lines', async () => {
        if (busy || !reconciliation) return;
        const next = {start: Number(start.value) - 1, end: Number(start.value) - 1 + Number(length.value)};
        const edited = file.result !== file.initial;
        if (edited && !confirm('Changing target lines rebuilds this file’s update. Discard its resolution edits?')) return;
        const previous = reconciliation, generation = ++reconcileGeneration;
        busy = true; $('#reconcile-files').inert = true; locate.disabled = true; reconciliationStatus(); $('#reconcile-error').hidden = true;
        try {
          const placements = {...previous.placements, [hunk.id]: next};
          const plan = await api('/api/reconcile', {...previous.source, placements});
          if (generation !== reconcileGeneration || previous.repo !== session.repo_key) return;
          if (JSON.stringify(plan.reference) !== JSON.stringify(previous.reference) || plan.files.some(item =>
            previous.files.find(old => old.path === item.path)?.base_digest !== item.base_digest)) {
            throw new Error('Source or patch changed. Cancel and reopen reconciliation.');
          }
          for (const item of plan.files) {
            if (item.path !== file.path) item.result = previous.files.find(old => old.path === item.path).result;
          }
          reconciliation = {...plan, source: previous.source, repo: previous.repo}; renderReconciliation();
        } catch (error) { $('#reconcile-error').textContent = error.message; $('#reconcile-error').hidden = false; }
        finally { busy = false; $('#reconcile-files').inert = false; locate.disabled = false; reconciliationStatus(); }
      });
      controls.append(locate); region.append(controls);
      if (hunk.candidates.length > 1) region.append(node('p', 'muted', 'Matching start lines: ' + hunk.candidates.join(', ')));
      section.append(region);
    }
    file.initial = file.result;
    const editor = node('reconcile-editor'); section.append(editor); editor.model = file;
    editor.addEventListener('input', reconciliationStatus); $('#reconcile-files').append(section);
  }
  reconciliationStatus();
}
$('#reconcile-cancel').addEventListener('click', () => { if (!busy) $('#reconcile-dialog').close(); });
$('#reconcile-dialog').control.addEventListener('close', () => {
  reconciliation = null; reconcileGeneration++; $('#reconcile-files').replaceChildren();
});
$('#reconcile-save').addEventListener('click', async () => {
  if (busy || !reconciliation || reconciliation.repo !== session.repo_key) return;
  const plan = reconciliation; busy = true; $('#reconcile-files').inert = true; reconciliationStatus(); $('#reconcile-error').hidden = true;
  try {
    const result = await api('/api/reconcile/save', {reference: plan.reference, placements: plan.placements,
      bases: Object.fromEntries(plan.files.map(file => [file.path, file.base_digest])),
      results: Object.fromEntries(plan.files.map(file => [file.path, file.result]))});
    entry = result.entry; proposal = result.proposal; sourcePath = null;
    $('#reconcile-dialog').close(); queueGeneration++; invalidatePreview();
    sessionStorage.setItem('review-entry:' + session.repo_key, entry.id);
    $('#preview-selection').value = 'proposed'; await refreshSession(); renderReview(); warmPreview();
    toast('Reconciled patch saved. All changes are pending for review.');
  } catch (error) { $('#reconcile-error').textContent = error.message; $('#reconcile-error').hidden = false; }
  finally { busy = false; $('#reconcile-files').inert = false; renderReview(); reconciliationStatus(); }
});
$('#context-size').addEventListener('change', renderReview);
async function showSource(path) {
  const generation = ++contextGeneration, repo = session.repo_key;
  const result = await api('/api/file?path=' + encodeURIComponent(path));
  if (generation !== contextGeneration || session.repo_key !== repo) return;
  sourcePath = path; sourceText = result.text; sourceDigest = result.base_digest; contextEdit = null;
  $('#review-view').hidden = true; $('#source-view').hidden = false;
  $('#source-title').textContent = path; renderSource(); renderNav();
}
function renderSource() {
  $('#source-text').model = {text: sourceText, path: sourcePath, editable: Boolean(session.repo), contextEdit, busy, mode: session.mode};
}
function renderEditorView() { if (sourcePath) renderSource(); else renderReview(); }
function focusSourceEditor() {
  const input = $('source-region-editor source-editor');
  if (!input || !contextEdit) return;
  input.closest('source-region-editor').scrollIntoView({block: 'center'}); input.focus({preventScroll: true});
  const position = contextEdit.before.split('\n').slice(0, contextEdit.line - contextEdit.start - 1).join('\n').length;
  input.setSelectionRange(position ? position + 1 : 0, position ? position + 1 : 0);
}
async function beginSourceEdit(path, line, scope = 'paragraph', expectedDigest = null) {
  if (busy || opening || !session.repo) return;
  if (scope !== 'section' && !safeNavigate()) return;
  const generation = ++contextGeneration, repo = session.repo_key;
  const current = proposal?.status === 'reviewing' && entry?.status !== 'invalid' ? proposal : null;
  busy = true; renderEditorView();
  try {
    const region = await api('/api/source-region', {path, line, scope, proposal: current?.id ?? null, revision: current?.revision ?? null,
      base_digest: expectedDigest ?? (sourcePath === path ? sourceDigest : null)});
    if (generation !== contextGeneration || repo !== session.repo_key) return;
    busy = false;
    if (region.hunk) {
      contextEdit = null; sourcePath = null; editing.add(region.hunk); renderReview(); renderNav(); focusReviewSection(region.hunk);
      $(`article[data-hunk="${region.hunk}"] source-editor`)?.focus(); return;
    }
    contextEdit = {...region, entry: current ? entry.id : null};
    renderEditorView(); focusSourceEditor();
  } catch (error) { toast(error.message, true); }
  finally { if (busy) { busy = false; renderEditorView(); } }
}
async function saveSourceEdit() {
  if (busy || !contextEdit) return;
  const region = contextEdit, update = region.draft ?? region.before;
  if (update === region.before) { contextEdit = null; renderEditorView(); return; }
  busy = true; queueGeneration++; contextGeneration++; renderEditorView(); invalidatePreview();
  const previousIds = new Set(hunks().map(hunk => hunk.id));
  let firstId = null;
  try {
    const result = await api('/api/source-edit', {...region, new: update});
    entry = result.entry; proposal = result.proposal; sourcePath = null; contextEdit = null;
    sessionStorage.setItem('review-entry:' + session.repo_key, entry.id);
    $('#preview-selection').value = 'proposed';
    await refreshSession(); warmPreview();
    const first = hunks().find(hunk => !previousIds.has(hunk.id));
    firstId = first?.id;
    toast('Saved as pending changes. Accept or reject them in the review.');
  } catch (error) { cancelBackgroundPreview(); toast(error.message, true); }
  finally { busy = false; renderEditorView(); if (firstId) focusReviewSection(firstId); }
}
for (const host of [$('#changes'), $('#source-text')]) {
  host.addEventListener('edit-source', event => beginSourceEdit(event.detail.path, event.detail.line));
  host.addEventListener('source-editor-action', event => {
    if (!contextEdit || busy) return;
    const action = event.detail.action;
    if (action === 'cancel') { contextEdit = null; contextGeneration++; renderEditorView(); }
    else if (action === 'save') saveSourceEdit();
    else if (action === 'section') beginSourceEdit(contextEdit.path, contextEdit.line, 'section');
  });
}
$('#back-review').addEventListener('click', () => { if (safeNavigate()) { sourcePath = null; renderReview(); renderNav(); } });

let directoryGeneration = 0;
function renderDirectory(listing) {
  directory = listing;
  $('#repo-error').hidden = true;
  $('#directory-path').value = directory.path; $('#directory-up').disabled = !directory.parent;
  $('#attach-repo').disabled = !directory.is_repo;
  $('#directory-status').textContent = directory.is_repo ? 'This directory is a Git repository. Attaching creates review_queue, processed, and superseded if needed.' : 'Open a directory containing a Git repository.';
  $('#repo-mode option[value="auto"]').textContent = directory.is_repo ?
    `Automatic — ${directory.detected_mode === 'latex' ? 'LaTeX / PDF' : 'Code'}` : 'Automatic';
  $('#repo-mode-note').textContent = directory.is_repo ?
    (directory.detected_mode === 'latex' ? 'Automatic uses LaTeX / PDF: this repository has a top-level .tex file.' :
      'Automatic uses Code: no top-level .tex files. Select LaTeX / PDF manually for a document in a subfolder.') :
    'Automatic uses LaTeX / PDF when the repository root contains .tex files, otherwise Code.';
  $('#directory-list').replaceChildren();
  for (const folder of directory.directories) {
    const control = button(folder.name, () => browseDirectory(folder.path).catch(error => repoError(error.message)), 'nav');
    if (folder.is_repo) control.setAttribute('detail', 'Git repository'); $('#directory-list').append(control);
  }
  if (!directory.directories.length) $('#directory-list').append(node('p', 'sidebar-empty', 'No subdirectories.'));
}
async function browseDirectory(path) {
  const generation = ++directoryGeneration;
  $('#attach-repo').disabled = true;
  const listing = await api('/api/directories' + (path ? '?path=' + encodeURIComponent(path) : ''));
  if (generation === directoryGeneration) renderDirectory(listing);
}
function repoError(message) { $('#repo-error').textContent = message; $('#repo-error').hidden = false; }
async function chooseRepo() {
  if (!safeNavigate()) return;
  $('#repo-error').hidden = true; $('#repo-write').checked = session.allow_write;
  $('#repo-mode').value = session.mode_preference || 'auto';
  $('#repo-dialog').showModal(); await browseDirectory(session.repo?.root || session.browse_start || session.browse_root);
}
$('#choose-repo').addEventListener('click', () => chooseRepo().catch(error => repoError(error.message)));
$('#directory-go').addEventListener('click', () => browseDirectory($('#directory-path').value).catch(error => repoError(error.message)));
$('#directory-picker').addEventListener('click', async () => {
  $('#directory-picker').disabled = true;
  $('#directory-picker').label = 'Picker open…'; $('#repo-error').hidden = true;
  try {
    const result = await api('/api/directory-picker', {path: directory?.path || session.browse_start});
    if (!result.cancelled) { directoryGeneration++; renderDirectory(result.directory); }
  } catch (error) {
    $('#directory-navigation').open = true; repoError(error.message);
  } finally { $('#directory-picker').disabled = false; $('#directory-picker').label = 'Browse…'; }
});
$('#directory-path').addEventListener('input', () => {
  directoryGeneration++;
  $('#attach-repo').disabled = !directory?.is_repo || $('#directory-path').value !== directory.path;
});
$('#directory-path').addEventListener('keydown', event => { if (event.key === 'Enter') $('#directory-go').click(); });
$('#directory-up').addEventListener('click', () => browseDirectory(directory.parent).catch(error => repoError(error.message)));
$('#attach-repo').addEventListener('click', async () => {
  if (!directory?.is_repo || $('#directory-path').value !== directory.path) return;
  queueGeneration++;
  $('#attach-repo').disabled = true; $('#repo-error').hidden = true;
  try {
    session = await api('/api/repository', {path: directory.path, allow_write: $('#repo-write').checked, mode: $('#repo-mode').value});
    entry = proposal = sourcePath = lastBuild = null; contextEdit = null; contextGeneration++; buildGeneration++; drafts.clear(); editing.clear(); expanded.clear();
    $('#pdf-pages').hidden = $('#pdf-frame').hidden = $('#open-pdf').hidden = $('#pdf-zoom-control').hidden = true;
    $('#build-warning').hidden = true;
    $('#pdf-empty').hidden = false; $('#build-badge').textContent = 'Not compiled'; $('#compile').label = 'Compile preview';
    $('#repo-dialog').close(); await refreshSession();
    const first = activeEntries()[0]; if (first) await openEntry(first.id); else renderReview();
  } catch (error) { repoError(error.message); $('#attach-repo').disabled = false; }
});
$('#import-open').addEventListener('click', () => { $('#import-error').hidden = true; $('#import-dialog').showModal(); $('#patch-input').focus(); });
$('#patch-file').addEventListener('change', async event => {
  const file = event.target.files[0]; if (!file) return;
  if (file.size > 16 * 1024 * 1024) { toast('Patch is larger than 16 MB.', true); return; }
  importFilename = file.name; $('#patch-input').value = await file.text();
});
$('#demo-patch').addEventListener('click', async () => {
    try { $('#patch-input').value = (await api('/api/demo-patch')).patch; $('#import-title').value = session.mode === 'code' ? 'Example code edits' : 'Example manuscript edits'; importFilename = null; }
  catch (error) { toast(error.message, true); }
});
$('#import-submit').addEventListener('click', async () => {
  busy = true; queueGeneration++; $('#import-submit').disabled = true; $('#import-error').hidden = true;
  try {
    const queued = await api('/api/import', {patch: $('#patch-input').value, title: $('#import-title').value,
      rationale: $('#import-reason').value, filename: importFilename});
    $('#import-dialog').close(); $('#patch-input').value = ''; importFilename = null;
    await refreshSession();
    if (safeNavigate(true)) await openEntry(queued.id);
    toast('Patch added to review_queue.');
  } catch (error) { $('#import-error').textContent = error.message; $('#import-error').hidden = false; }
  finally { busy = false; $('#import-submit').disabled = false; renderReview(); }
});
$('#context-open').addEventListener('click', () => {
  $('#context-files').replaceChildren(); $('#context-fallback').hidden = true;
  for (const file of session.files) {
    const label = node('label'), input = node('input'); input.type = 'checkbox'; input.value = file;
    input.checked = session.mode === 'code' ? file === sourcePath || proposal?.files.some(item => item.path === file) :
      file === $('#main-file').value || file.endsWith('.bib'); label.append(input, document.createTextNode(file)); $('#context-files').append(label);
  }
  $('#context-dialog').showModal();
});
$('#copy-context').addEventListener('click', async () => {
  try {
    const result = await api('/api/context', {files: $$('#context-files input:checked').map(input => input.value)});
    try { await navigator.clipboard.writeText(result.text); $('#context-dialog').close(); toast('Source and prompt copied.'); }
    catch { $('#context-fallback').value = result.text; $('#context-fallback').hidden = false; $('#context-fallback').focus(); $('#context-fallback').select(); }
  } catch (error) { toast(error.message, true); }
});
$('#git-open').addEventListener('click', async () => {
  try {
    await refreshSession(); $('#git-status').textContent = session.repo.changes || 'Working tree is clean.';
    $('#git-remotes').textContent = 'Remotes: ' + (session.repo.remotes.join(', ') || 'none');
    const events = await api('/api/events'); $('#history').replaceChildren();
    for (const event of events) {
      const row = node('div', 'history-row'); row.append(node('span', '', event.action + (event.detail ? ' · ' + event.detail : '')),
        node('small', '', new Date(event.time).toLocaleString())); $('#history').append(row);
    } $('#git-dialog').showModal();
  } catch (error) { toast(error.message, true); }
});
$('#refresh').addEventListener('click', async () => {
  if (!safeNavigate()) return;
  try { await refreshSession(); if (entry) await openEntry(entry.id); else await nextEntry(null); }
  catch (error) { toast(error.message, true); }
});
function previewHint() {
  if (!session) return;
  if (session.mode === 'code') { $('#compile').disabled = true; return; }
  const selection = $('#preview-selection').value, requires = selection !== 'working';
  $('#compile').disabled = !session.repo || !session.compiler.latexmk || !session.compiler.engines.length || !$('#main-file').value ||
    waitingForPreview || (requires && (!proposal || proposal.status !== 'reviewing' || entry?.status === 'invalid'));
  $('#preview-note').textContent = !session.compiler.can_compile ? 'Install latexmk and a LaTeX engine, then restart papre. Review works without PDF compilation.' : selection === 'working' ? 'Current repository files.' :
    selection === 'accepted' ? 'Only accepted changes.' : 'Accepted and pending changes; rejected changes are excluded.';
  if (lastBuild && (lastBuild.selection !== selection || lastBuild.main !== $('#main-file').value || lastBuild.engine !== $('#engine').value)) previewStale();
}
for (const id of ['main-file', 'preview-selection', 'engine', 'compile-strict']) $('#' + id).addEventListener('change', () => { previewHint(); updatePdfLocations(); warmPreview(); });
$('#toggle-log').addEventListener('click', () => { $('#build-log').hidden = !$('#build-log').hidden; $('#toggle-log').label = $('#build-log').hidden ? 'Show log' : 'Hide log'; });
$('#pdf-zoom').addEventListener('change', () => {
  $('#pdf-pages').classList.remove('zoom-125', 'zoom-150', 'zoom-200');
  if ($('#pdf-zoom').value !== 'fit') $('#pdf-pages').classList.add('zoom-' + $('#pdf-zoom').value);
});
function previewOptions() {
  if (!session?.repo || session.mode === 'code' || !session.compiler.can_compile || !$('#main-file').value) return null;
  const selection = $('#preview-selection').value;
  if (selection !== 'working' && (!proposal || proposal.status !== 'reviewing' || entry?.status === 'invalid')) return null;
  return {main: $('#main-file').value, engine: $('#engine').value, selection,
    proposal: selection === 'working' ? null : proposal?.id,
    revision: selection === 'working' ? null : proposal?.revision, strict: $('#compile-strict').checked};
}
function invalidatePreview() {
  buildGeneration++; previewRun = null; previewStale();
}
function cancelBackgroundPreview() {
  invalidatePreview(); waitingForPreview = false; $('#compile').label = 'Compile preview'; previewHint();
  const repository = session?.repo_key;
  if (repository && session.mode === 'latex') previewRequests = previewRequests.catch(() => {}).then(() => {
    if (session.repo_key === repository && session.mode === 'latex' && !previewRun) return api('/api/previews/cancel', {});
  }).catch(() => {});
}
function warmPreview() {
  if (!proposal || entry?.status === 'invalid' || !previewOptions()) { cancelBackgroundPreview(); return; }
  requestPreview();
}
function waitingLabel() {
  waitingForPreview = true; $('#compile').label = 'Compiling…'; $('#compile').disabled = true;
  $('#build-badge').textContent = 'Waiting for latest preview';
}
function requestPreview(show = false) {
  const options = previewOptions(); if (!options) return Promise.resolve();
  const repository = session.repo_key, key = JSON.stringify({repository, ...options});
  if (previewRun?.key === key && !previewRun.done) {
    if (show) { previewRun.show = true; waitingLabel(); }
    return previewRun.promise;
  }
  const run = {key, generation: ++buildGeneration, show: show || waitingForPreview, job: null, done: false};
  previewRun = run; previewStale();
  if (run.show) waitingLabel(); else $('#build-badge').textContent = 'Compiling in background';
  // Serialize submissions so a slow earlier HTTP request cannot preempt a newer selection.
  const submitted = previewRequests.catch(() => {}).then(() => {
    if (run.generation !== buildGeneration || session.repo_key !== repository) return null;
    return api('/api/previews', options);
  });
  previewRequests = submitted;
  run.promise = submitted.then(job => {
    if (job && run.generation === buildGeneration) { run.job = job; return pollBuild(run); }
  }).catch(error => {
    if (run.generation !== buildGeneration) return;
    $('#build-badge').textContent = run.show ? 'Build failed' : 'Background preview unavailable';
    if (run.show) { clearPreview(); $('#build-log').textContent = error.message; $('#build-log').hidden = false; toast(error.message, true); }
  }).finally(() => {
    run.done = true;
    if (run.generation !== buildGeneration) return;
    waitingForPreview = false; $('#compile').label = 'Compile preview'; previewHint();
  });
  return run.promise;
}
$('#compile').addEventListener('click', () => {
  if (unsavedEdits()) { toast('Save or cancel the update edit before compiling.', true); return; }
  $('#preview-settings').close(false);
  $('#toggle-preview-settings').control.focus();
  requestPreview(true);
});
async function pollBuild(run) {
  while (run.generation === buildGeneration) {
    const job = await api('/api/previews/' + run.job.id);
    if (run.generation !== buildGeneration) return;
    run.job = job;
    if (run.show) $('#build-log').textContent = job.log;
    if (job.status === 'running') { await new Promise(resolve => setTimeout(resolve, 300)); continue; }
    if (job.status === 'cancelled') { $('#build-badge').textContent = 'Preview cancelled'; return; }
    if (run.show || ['succeeded', 'with_errors'].includes(job.status)) displayBuild(job);
    else {
      $('#build-badge').textContent = 'Background build failed';
      $('#build-log').textContent = job.log;
    }
    return;
  }
}
function clearPreview() {
  $('#pdf-pages').hidden = $('#pdf-frame').hidden = $('#open-pdf').hidden = $('#pdf-zoom-control').hidden = true;
  $('#pdf-empty').hidden = false; $('#pdf-frame').removeAttribute('src');
  pdfTarget = ''; $('#pdf-location').hidden = true;
}
function displayBuild(job) {
  lastBuild = job; pdfTarget = ''; $('#build-warning').hidden = true; $('#build-log').textContent = job.log;
  const uncolored = (job.changes || []).filter(change => change.decision === 'pending' && change.note).length;
  $('#annotation-note').textContent = 'Pending prose edits are green in Proposed changes; accepted and rejected edits have no review color. ' +
    (uncolored ? `${uncolored} source change(s) could not be colored safely. ` : '') +
    'Double-click text in Rendered pages to review its change or edit surrounding source. Browser PDF uses page fragments; browser support varies. ' +
    (job.warnings || []).filter(warning => /coloring|SyncTeX|locations/.test(warning)).join(' ');
  if (job.status === 'succeeded' || job.status === 'with_errors') {
    $('#build-badge').textContent = job.status === 'with_errors' ? 'Preview with errors' : `${job.seconds}s · Ready`;
    if (job.status === 'with_errors') {
      $('#build-warning').textContent = (job.error ? job.error + ' ' : '') + 'LaTeX reported errors. This preview may be incomplete; check the log.';
      $('#build-warning').hidden = false; $('#build-log').hidden = false; $('#toggle-log').label = 'Hide log';
    }
    $('#pdf-pages').replaceChildren();
    (job.pages || []).forEach((url, index) => { const figure = node('figure', 'pdf-page'), image = node('img');
      image.src = url; image.alt = `PDF page ${index + 1}`; image.loading = index === 0 ? 'eager' : 'lazy';
      image.dataset.page = String(index + 1);
      if (job.synctex_path) {
        image.dataset.sourceNavigation = 'true';
        image.title = 'Double-click text to review its change or edit surrounding source';
      }
      figure.append(image, node('figcaption', '', `Page ${index + 1} of ${job.pages.length}`)); $('#pdf-pages').append(figure); });
    $('#pdf-empty').hidden = true; $('#open-pdf').href = job.pdf; $('#open-pdf').hidden = false; selectPdfViewer();
    revealPreview();
    updatePdfLocations();
    if (job.selection !== 'working' && (proposal?.id !== job.proposal || proposal?.revision !== job.revision)) previewStale();
  } else {
    clearPreview();
    $('#build-badge').textContent = 'Build failed'; $('#build-log').hidden = false; $('#toggle-log').label = 'Hide log';
    $('#build-warning').textContent = job.error || 'LaTeX produced no new PDF. Check the compilation log.';
    $('#build-warning').hidden = false; toast('Compilation failed. See the log.', true);
  }
}
try { $('#pdf-viewer').value = localStorage.getItem('papre.pdf-viewer') === 'pages' ? 'pages' : 'browser'; } catch { /* Optional preference. */ }
function selectPdfViewer() {
  if (!lastBuild || !['succeeded', 'with_errors'].includes(lastBuild.status)) return;
  const pages = $('#pdf-viewer').value === 'pages' && lastBuild.pages?.length;
  $('#pdf-pages').hidden = $('#pdf-zoom-control').hidden = !pages;
  $('#pdf-frame').hidden = Boolean(pages);
  const url = lastBuild.pdf + pdfTarget;
  if (!pages && $('#pdf-frame').getAttribute('src') !== url) $('#pdf-frame').src = url;
}
function previewLocations() {
  if (session?.mode === 'code') return {};
  const current = lastBuild && lastBuild.pdf && lastBuild.proposal === proposal?.id && lastBuild.revision === proposal?.revision &&
    lastBuild.main === $('#main-file').value && lastBuild.selection === $('#preview-selection').value &&
    lastBuild.engine === $('#engine').value && lastBuild.strict === $('#compile-strict').checked;
  return current ? Object.fromEntries((lastBuild.changes || []).map(change => [change.id, change])) : {};
}
function updatePdfLocations() {
  const locations = previewLocations();
  for (const diff of $$('#changes review-diff')) diff.locations = locations;
  const selected = locations[focusedChange] || Object.values(locations).find(change => change.page && change.decision === 'pending') ||
    Object.values(locations).find(change => change.page);
  $('#pdf-location').hidden = !selected?.page;
  if (selected?.page) {
    $('#pdf-location').textContent = `PDF p. ${selected.page} · source ¶ ${selected.paragraph}`;
    $('#pdf-location').title = `${selected.path}:${selected.line}; source paragraphs are separated by blank lines. This is the selected change's location, not the viewer's current page.`;
  }
}
function scrollToPdf(id) {
  const location = previewLocations()[id];
  if (!location?.page) { toast('Compile a matching preview to locate this change.'); return; }
  focusedChange = id; updatePdfLocations();
  if ($('#preview-pane').hidden) $('#toggle-preview').click();
  if (!$('#pdf-pages').hidden) {
    const image = $(`#pdf-pages img[data-page="${location.page}"]`);
    if (!image) { toast(`This change is on PDF page ${location.page}. Use Open PDF for pages beyond the rendered preview.`); return; }
    const position = () => {
      const ratio = location.y / (image.naturalHeight * 72 / 120);
      $('#pdf-pages').scrollTop = image.offsetTop + ratio * image.clientHeight - 50;
    };
    if (image.complete) position(); else image.addEventListener('load', position, {once: true});
  } else {
    // Native PDF plugins expose no portable scrolling API; retain their own viewer.
    pdfTarget = '#page=' + location.page;
    $('#pdf-frame').src = lastBuild.pdf + pdfTarget;
    $('#open-pdf').href = lastBuild.pdf + pdfTarget;
  }
}
function focusReviewSection(id) {
  const section = $$('article[data-hunk]').find(item => item.dataset.hunk === id);
  if (!section) return;
  sourcePath = null; $('#source-view').hidden = true; $('#review-view').hidden = false;
  // Restore the review column when PDF is expanded, without hiding the PDF.
  if ($('.app-layout').classList.contains('pdf-expanded')) $('#expand-preview').click();
  focusedChange = id; updatePdfLocations();
  section.scrollIntoView({block: 'center', behavior: 'smooth'});
  section.classList.add('pdf-linked'); section.tabIndex = -1; section.focus({preventScroll: true});
  setTimeout(() => section.classList.remove('pdf-linked'), 2500);
  history.replaceState(null, '', '#change-' + id);
}
$('#pdf-pages').addEventListener('dblclick', async event => {
  const image = event.target.closest('img[data-source-navigation]');
  const build = lastBuild;
  if (!image || !build || busy) return;
  const bounds = image.getBoundingClientRect();
  try {
    const result = await api(`/api/previews/${build.id}/source`, {page: Number(image.dataset.page),
      x: (event.clientX - bounds.left) / bounds.width, y: (event.clientY - bounds.top) / bounds.height});
    if (lastBuild?.id !== build.id || build.proposal !== result.proposal || build.revision !== result.revision || !safeNavigate()) return;
    if (result.hunk && proposal?.id === result.proposal && proposal?.revision === result.revision) {
      sourcePath = null; renderReview(); focusReviewSection(result.hunk);
    } else {
      if ($('.app-layout').classList.contains('pdf-expanded')) $('#expand-preview').click();
      if (proposal?.status === 'reviewing' && proposal.files.some(file => file.path === result.path)) {
        sourcePath = null; renderReview();
      } else await showSource(result.path);
      await beginSourceEdit(result.path, result.line, 'paragraph', result.base_digest);
    }
  } catch (error) { toast(error.message); }
});
window.addEventListener('hashchange', () => {
  const id = location.hash.startsWith('#change-') ? location.hash.slice(8) : null;
  if (id && hunks().some(hunk => hunk.id === id)) focusReviewSection(id);
});
$('#pdf-viewer').addEventListener('change', () => {
  try { localStorage.setItem('papre.pdf-viewer', $('#pdf-viewer').value); } catch { /* Optional preference. */ }
  selectPdfViewer();
});
window.addEventListener('beforeunload', event => { if (unsavedEdits()) { event.preventDefault(); event.returnValue = ''; } });
setInterval(async () => {
  if (!session?.repo || polling || busy || opening) return;
  polling = true; const generation = queueGeneration;
  try {
    const queue = await api('/api/queue');
    if (generation !== queueGeneration || busy || opening) return;
    session.queue = queue; renderNav();
    const current = entry && session.queue.entries.find(item => item.id === entry.id);
    if (current && !sourcePath && !drafts.size && !contextEdit && (current.proposal !== (proposal?.id || null) ||
      (current.revision && current.revision !== proposal?.revision))) {
      await openEntry(entry.id);
    } else if (entry && !current && !drafts.size && !contextEdit) {
      entry = proposal = null; cancelBackgroundPreview(); if (!sourcePath) renderReview();
    }
  } catch { /* A manual refresh reports connection errors without interrupting editing. */ }
  finally { polling = false; }
}, 2500);
(async () => {
  try { await initializeSession(); await refreshSession(); const saved = sessionStorage.getItem('review-entry:' + session.repo_key);
    const first = session.queue.entries.find(item => item.id === saved && item.status !== 'superseded') || activeEntries()[0];
    if (first) await openEntry(first.id); else renderReview();
    if (!session.repo) await chooseRepo();
  } catch (error) { toast(error.message, true); }
})();
