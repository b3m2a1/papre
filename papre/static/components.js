import './editor.js';
// Shared custom components. All instances use these controls and this diff renderer.
export const $ = (selector, parent = document) => parent.querySelector(selector);
export const $$ = (selector, parent = document) => [...parent.querySelectorAll(selector)];
export function node(tag, className = '', text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}
export function button(label, onClick, variant = 'default') {
  const element = node('ui-button'); element.label = label; element.setAttribute('variant', variant);
  if (onClick) element.addEventListener('click', onClick);
  return element;
}
const iconPaths = {
  expand: 'M6 2H2V6M2 2L6 6M10 2H14V6M14 2L10 6M14 10V14H10M14 14L10 10M6 14H2V10M2 14L6 10',
  restore: 'M2 6H6V2M2 2L6 6M10 2V6H14M14 2L10 6M14 10H10V14M14 14L10 10M6 14V10H2M2 14L6 10',
};
function buttonIcon(name) {
  if (name === 'menu') return node('span', 'button-icon menu-icon');
  if (!iconPaths[name]) return null;
  const glyph = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  for (const [key, value] of Object.entries({viewBox: '0 0 16 16', class: 'button-icon', fill: 'none',
    stroke: 'currentColor', 'stroke-width': '1.5', 'stroke-linecap': 'round', 'stroke-linejoin': 'round'})) glyph.setAttribute(key, value);
  const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
  path.setAttribute('d', iconPaths[name]); glyph.append(path); return glyph;
}
class UIButton extends HTMLElement {
  static observedAttributes = ['label', 'disabled', 'variant', 'pressed', 'detail', 'expanded', 'controls', 'icon'];
  connectedCallback() { this.render(); }
  attributeChangedCallback() { if (this.isConnected) this.render(); }
  get disabled() { return this.hasAttribute('disabled'); }
  set disabled(value) { this.toggleAttribute('disabled', Boolean(value)); }
  get label() { return this.getAttribute('label') || ''; }
  set label(value) { this.setAttribute('label', value); }
  render() {
    if (!this.control) {
      this.control = node('button', 'ui-button'); this.control.type = 'button'; this.replaceChildren(this.control);
    }
    this.control.className = 'ui-button ' + (this.getAttribute('variant') || 'default');
    this.control.disabled = this.disabled;
    this.control.replaceChildren(node('span', 'button-label', this.label));
    const glyph = buttonIcon(this.getAttribute('icon'));
    if (glyph) {
      this.control.firstChild.classList.add('visually-hidden');
      glyph.setAttribute('aria-hidden', 'true');
      this.control.append(glyph); this.control.title = this.label;
    } else this.control.removeAttribute('title');
    const detail = this.getAttribute('detail');
    if (detail) this.control.append(node('small', 'button-detail', detail));
    if (this.hasAttribute('pressed')) this.control.setAttribute('aria-pressed', this.getAttribute('pressed'));
    else this.control.removeAttribute('aria-pressed');
    for (const name of ['expanded', 'controls']) {
      if (this.hasAttribute(name)) this.control.setAttribute('aria-' + name, this.getAttribute(name));
      else this.control.removeAttribute('aria-' + name);
    }
  }
}
class UISplitter extends HTMLElement {
  connectedCallback() {
    if (this.mounted) return;
    this.mounted = true; this.tabIndex = 0;
    this.setAttribute('role', 'separator'); this.setAttribute('aria-orientation', 'vertical');
    this.setAttribute('aria-label', this.getAttribute('label') || 'Resize panels');
    this.title = 'Drag to resize, or use the Left and Right arrow keys';
    this.addEventListener('pointerdown', event => {
      if (event.button !== 0) return;
      event.preventDefault(); this.focus(); this.setPointerCapture(event.pointerId);
      this.pointer = event.pointerId; this.lastX = event.clientX;
      this.classList.add('dragging'); this.emit('start');
    });
    this.addEventListener('pointermove', event => {
      if (event.pointerId !== this.pointer) return;
      const delta = event.clientX - this.lastX; this.lastX = event.clientX;
      this.emit('resize', {delta});
    });
    const finish = () => {
      if (this.pointer === undefined) return;
      this.pointer = undefined; this.classList.remove('dragging'); this.emit('end');
    };
    for (const event of ['pointerup', 'pointercancel', 'lostpointercapture']) this.addEventListener(event, finish);
    this.addEventListener('keydown', event => {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      this.emit('resize', {delta: (event.key === 'ArrowLeft' ? -1 : 1) * (event.shiftKey ? 40 : 10),
        edge: event.key === 'Home' ? 'min' : event.key === 'End' ? 'max' : null});
      this.emit('end');
    });
  }
  emit(phase, extra = {}) {
    this.dispatchEvent(new CustomEvent('splitter-change', {bubbles: true, detail: {phase, ...extra}}));
  }
  set range({min, max, value}) {
    this.value = value;
    this.setAttribute('aria-valuemin', Math.round(min)); this.setAttribute('aria-valuemax', Math.round(max));
    this.setAttribute('aria-valuenow', Math.round(value)); this.setAttribute('aria-valuetext', `${Math.round(value)} pixels`);
  }
}
class UIField extends HTMLElement {
  connectedCallback() {
    if (this.mounted) return;
    const label = node(this.querySelector('label') ? 'div' : 'label', 'ui-field');
    if (this.hasAttribute('label')) label.append(node('span', 'field-label', this.getAttribute('label')));
    label.append(...this.childNodes); this.replaceChildren(label); this.mounted = true;
  }
}
class UIDialog extends HTMLElement {
  connectedCallback() {
    if (this.control) return;
    this.control = node('dialog', 'ui-dialog');
    const header = node('div', 'dialog-header');
    header.append(node('h2', '', this.getAttribute('label') || ''), button('Close', () => this.close()));
    this.control.append(header, ...this.childNodes); this.replaceChildren(this.control);
  }
  showModal() { this.control.showModal(); }
  close() { this.control.close(); }
  get open() { return Boolean(this.control?.open); }
}
class UIDrawer extends HTMLElement {
  connectedCallback() {
    if (!this.panel) {
      const content = [...this.childNodes];
      this.panel = node('section', 'ui-drawer-panel'); this.panel.tabIndex = -1;
      this.panel.setAttribute('role', 'dialog');
      this.panel.setAttribute('aria-label', this.getAttribute('label') || 'Settings');
      const header = node('div', 'drawer-header');
      header.append(node('h2', '', this.getAttribute('label') || 'Settings'), button('Close', () => this.close()));
      const backdrop = button('Close settings', () => this.close(), 'backdrop');
      backdrop.className = 'drawer-backdrop'; backdrop.setAttribute('aria-hidden', 'true');
      this.panel.append(header, ...content); this.replaceChildren(backdrop, this.panel); this.hidden = true;
      backdrop.control.tabIndex = -1;
      // Native PDF plugins can intercept clicks beneath ordinary DOM overlays.
      // Use the browser's top layer when available, retaining the in-page fallback.
      if (typeof this.showPopover === 'function') this.setAttribute('popover', 'manual');
    }
    this.outside = event => {
      if (!this.open || this.panel.contains(event.target) || this.opener?.contains(event.target)) return;
      this.close(this.contains(event.target));
    };
    this.escape = event => {
      if (this.open && event.key === 'Escape' && !event.defaultPrevented) {
        event.preventDefault(); this.close();
      }
    };
    document.addEventListener('pointerdown', this.outside);
    document.addEventListener('keydown', this.escape);
    this.reposition = () => this.position();
    this.observer = new ResizeObserver(this.reposition); this.observer.observe(this.parentElement);
    window.addEventListener('scroll', this.reposition, true);
  }
  disconnectedCallback() {
    document.removeEventListener('pointerdown', this.outside);
    document.removeEventListener('keydown', this.escape);
    this.observer?.disconnect(); window.removeEventListener('scroll', this.reposition, true);
  }
  show(opener) {
    if (this.open) return;
    this.opener = opener || document.activeElement; this.hidden = false;
    this.position();
    if (this.hasAttribute('popover')) this.showPopover();
    this.panel.focus({preventScroll: true}); this.emit();
  }
  close(restoreFocus = true) {
    if (!this.open) return;
    if (this.hasAttribute('popover')) this.hidePopover();
    this.hidden = true;
    if (restoreFocus && this.opener?.isConnected) this.opener.focus({preventScroll: true});
    this.emit();
  }
  get open() { return !this.hidden; }
  position() {
    if (!this.open || !this.hasAttribute('popover')) return;
    const box = this.parentElement.getBoundingClientRect();
    Object.assign(this.style, {left: `${box.left}px`, top: `${box.top}px`, width: `${box.width}px`, height: `${box.height}px`});
  }
  emit() { this.dispatchEvent(new CustomEvent('drawer-toggle', {bubbles: true, detail: {open: this.open}})); }
}
customElements.define('ui-button', UIButton);
customElements.define('ui-field', UIField);
customElements.define('ui-dialog', UIDialog);
customElements.define('ui-drawer', UIDrawer);
customElements.define('ui-splitter', UISplitter);
export function splitLines(text) {
  if (!text) return [];
  const lines = text.split('\n'); if (lines.at(-1) === '') lines.pop(); return lines;
}
function code(text, mode = 'latex') {
  const element = node('span', 'code');
  if (mode === 'code') { element.textContent = text || ' '; return element; }
  for (const token of text.split(/(\\[a-zA-Z@]+\*?|%.*$)/g)) {
    element.append(node('span', token.startsWith('%') ? 'syntax-comment' : token.startsWith('\\') ? 'syntax-command' : '', token));
  }
  if (!text) element.append(document.createTextNode(' '));
  return element;
}
function cell(text, number, mark = '', kind = '', mode = 'latex') {
  const element = node('div', 'diff-cell ' + kind);
  element.append(node('span', 'line-number', number ?? ''), node('span', 'line-mark', mark));
  element.append(text === null ? node('span', 'code', ' ') : code(text, mode));
  return element;
}
function editableLine(element, path, line) {
  element.classList.add('editable-source'); element.dataset.sourceLine = String(line);
  element.title = 'Double-click or press Enter to edit surrounding source'; element.tabIndex = 0;
  element.setAttribute('role', 'button'); element.setAttribute('aria-label', `Edit source around line ${line} in ${path}`);
  const edit = () => element.dispatchEvent(new CustomEvent('edit-source', {bubbles: true, detail: {path, line}}));
  element.addEventListener('dblclick', edit);
  element.addEventListener('keydown', event => {
    if (event.key === 'Enter' || event.key === 'F2') { event.preventDefault(); edit(); }
  });
}
class AssetViewer extends HTMLElement {
  set model({path, mime, url, kind = 'media', size, absent = false, label = path}) {
    const wrapper = node('div', 'asset-view');
    if (absent) wrapper.append(node('p', 'muted asset-absent', 'File absent'));
    else if (kind === 'binary') {
      wrapper.append(node('p', 'muted', `Binary file${size == null ? '' : ' · ' + size.toLocaleString() + ' bytes'}`));
      const link = node('a', 'asset-open', 'Download file');
      link.href = url; link.download = path.split('/').at(-1); wrapper.append(link);
    } else {
      const content = node(mime === 'application/pdf' ? 'iframe' : 'img', 'asset-content');
      if (mime === 'application/pdf') content.title = label;
      else { content.alt = label; content.loading = 'lazy'; }
      content.src = url;
      const link = node('a', 'asset-open', mime === 'application/pdf' ? 'Open PDF' : 'Open image');
      link.href = url; link.target = '_blank'; link.rel = 'noopener';
      wrapper.append(content, link);
    }
    this.replaceChildren(wrapper);
  }
}
customElements.define('asset-viewer', AssetViewer);

class SourceRegionEditor extends HTMLElement {
  set model(value) {
    this.data = value;
    const {region, busy} = value, wrapper = node('section', 'source-region');
    const toolbar = node('div', 'hunk-toolbar'), actions = node('div', 'hunk-actions');
    toolbar.append(node('span', 'muted', `${region.path} · lines ${region.start + 1}–${Math.max(region.start + 1, region.end)} · new changes`));
    if (region.scope !== 'section') {
      const more = button(region.mode === 'code' ? 'More context' : 'Edit section', () => this.emit('section'));
      more.disabled = busy || (region.draft ?? region.before) !== region.before;
      more.title = 'Include more surrounding source, stopping at existing changes'; actions.append(more);
    }
    toolbar.append(actions); wrapper.append(toolbar);
    const row = node('div', 'diff-editor-row'), left = node('div', 'region-original'), right = node('div', 'editor-update');
    left.append(node('div', 'region-label', 'Original · read-only'));
    splitLines(region.before).forEach((text, i) => left.append(cell(text, region.start + i + 1, '', '', region.mode)));
    const field = node('ui-field'); field.setAttribute('label', 'Edit update');
    const input = node('source-editor', 'update-editor');
    input.model = {text: region.draft ?? region.before, path: region.path, disabled: busy, label: `New patch for ${region.path}`};
    input.addEventListener('input', () => {
      region.draft = input.value;
      if (actions.firstChild) actions.firstChild.disabled = input.value !== region.before;
      this.emit('input');
    }); field.append(input); right.append(field);
    right.append(node('p', 'muted', 'Save creates pending changes in the review queue. Repository source stays unchanged.'));
    const buttons = node('div', 'editor-actions');
    for (const [label, action] of [['Cancel edit', 'cancel'], ['Save as patch', 'save']]) {
      const control = button(label, () => this.emit(action), action === 'save' ? 'primary' : 'default');
      control.disabled = busy; buttons.append(control);
    }
    right.append(buttons); row.append(left, right); wrapper.append(row); this.replaceChildren(wrapper);
  }
  emit(action) { this.dispatchEvent(new CustomEvent('source-editor-action', {bubbles: true, detail: {action}})); }
}
customElements.define('source-region-editor', SourceRegionEditor);
class ReviewDiff extends HTMLElement {
  set model(value) { this.data = value; this.render(); }
  set originalHidden(hidden) {
    this.data.hideOriginal = Boolean(hidden);
    this.classList.toggle('original-hidden', this.data.hideOriginal);
    this.originalToggle.label = this.data.hideOriginal ? 'Show Original' : 'Hide Original';
    this.originalToggle.setAttribute('pressed', String(this.data.hideOriginal));
    // Resize the existing CodeMirror view; rebuilding would discard selection/undo.
    for (const editor of this.querySelectorAll('source-editor')) editor.view?.requestMeasure();
  }
  set locations(value) { this.data.locations = value; this.updateLocations(); }
  updateLocations() {
    if (['media', 'binary'].includes(this.data.file.kind)) return;
    for (const hunk of this.data.file.hunks) {
      const section = [...this.querySelectorAll('article[data-hunk]')].find(item => item.dataset.hunk === hunk.id);
      if (!section) continue;
      if (this.data.mode === 'code') continue;
      const location = this.data.locations?.[hunk.id];
      const label = section.querySelector('.change-location');
      label.textContent = location?.page ? `PDF p. ${location.page} · source ¶ ${location.paragraph}` : 'PDF location unavailable';
      label.title = location?.page ? `${location.path}:${location.line}. Paragraphs are numbered by blank lines in the selected source. ${location.deleted ? 'Deleted text: nearest surviving location.' : ''}` : 'Locations appear after a matching preview compiles. SyncTeX must be installed.';
      if (location?.note) label.title += ' ' + location.note;
      section.querySelector('.scroll-section').disabled = !location?.page;
    }
  }
  action(action, hunk, extra = {}) {
    this.dispatchEvent(new CustomEvent('review-action', {bubbles: true, detail: {action, id: hunk.id, ...extra}}));
  }
  render() {
    if (!this.data) return;
    const {file, context, active, busy, drafts, editing, expanded, contextEdit, mode} = this.data;
    const diffCell = (text, number, mark = '', kind = '') => cell(text, number, mark, kind, mode);
    const operation = file.operation || 'modify';
    const wrapper = node('section', 'file-diff'), header = node('div', 'file-header');
    const full = button('Open full file', () => {
      this.dispatchEvent(new CustomEvent('open-source', {bubbles: true, detail: file.path}));
    });
    full.disabled = operation === 'create';
    header.append(node('strong', '', file.path));
    if (operation !== 'modify') header.append(node('span', 'file-operation', operation === 'create' ? 'New file' : 'File deletion'));
    const fileActions = node('div', 'file-actions');
    this.originalToggle = button('Hide Original', () => {
      this.originalHidden = !this.data.hideOriginal;
      this.dispatchEvent(new CustomEvent('original-visibility', {bubbles: true,
        detail: {path: file.path, hidden: this.data.hideOriginal}}));
    });
    fileActions.append(this.originalToggle, full); header.append(fileActions); wrapper.append(header);
    if (operation !== 'modify') wrapper.append(node('p', 'file-operation-note', operation === 'create' ?
      'Accept creates this file. Reject leaves it absent.' : 'Accept removes this entire file. Reject keeps it.'));
    const labels = node('div', 'diff-labels'); labels.append(node('span', '', 'Original'), node('span', '', 'Update')); if (operation === 'modify') wrapper.append(labels);
    const base = splitLines(file.before || '');
    let cursor = 0, offset = 0;
    const equal = (start, end, prefix, suffix) => {
      const count = end - start;
      if (!count) return;
      const region = contextEdit?.path === file.path && contextEdit.start >= start && contextEdit.end <= end ? contextEdit : null;
      const key = `${file.path}:${start}:${end}`, full = context === 'all' || expanded.has(key), n = Number(context);
      let ranges = full ? [[start, end]] : prefix ? [[Math.max(start, end - n), end]] : suffix ? [[start, Math.min(end, start + n)]] :
        count <= 2 * n ? [[start, end]] : [[start, start + n], [end - n, end]];
      if (region) {
        const visible = [...ranges, [region.start, region.end]].sort((a, b) => a[0] - b[0]); ranges = [];
        for (const range of visible) {
          const last = ranges.at(-1);
          if (last && last[1] >= range[0]) last[1] = Math.max(last[1], range[1]); else ranges.push(range);
        }
      }
      let pos = start;
      const gap = (a, b) => {
        if (b <= a) return;
        const row = node('div', 'context-gap');
        row.append(button(`Show ${b - a} unchanged lines`, () => { expanded.add(key); this.render(); }, 'context')); wrapper.append(row);
      };
      for (const [a, b] of ranges) {
        gap(pos, a);
        for (let i = a; i < b; i++) {
          if (region && i === region.start) {
            const editor = node('source-region-editor'); wrapper.append(editor); editor.model = {region, busy: this.data.savingSource};
            i = region.end - 1; continue;
          }
          const row = node('div', 'diff-row'), update = diffCell(base[i], i + offset + 1);
          if (active && !busy) editableLine(update, file.path, i + 1);
          row.append(diffCell(base[i], i + 1), update); wrapper.append(row);
        }
        pos = b;
      }
      gap(pos, end);
    };
    file.hunks.forEach((hunk, index) => {
      equal(cursor, hunk.start, index === 0, false);
      const section = node('article', 'hunk ' + hunk.decision); section.dataset.hunk = hunk.id;
      const toolbar = node('div', 'hunk-toolbar'), meta = node('div', 'hunk-meta'), actions = node('div', 'hunk-actions');
      meta.append(node('span', '', `Change ${index + 1}`), node('span', 'decision', hunk.decision));
      if (hunk.new !== hunk.suggested) meta.append(node('span', '', 'edited'));
      if (mode !== 'code' && !['media', 'binary'].includes(file.kind)) {
        meta.append(node('span', 'change-location'));
        const scroll = button('Scroll to Section', () => this.action('preview-section', hunk));
        scroll.classList.add('scroll-section'); actions.append(scroll);
      }
      for (const [name, decision] of [['Accept', 'accepted'], ['Reject', 'rejected'], ['Edit', null]]) {
        const control = button(name, () => this.action(decision ? 'decision' : 'edit', hunk, decision ? {decision} : {}), name.toLowerCase());
        control.disabled = !active || busy || (name === 'Edit' && (operation === 'delete' || ['media', 'binary'].includes(file.kind)));
        if (operation !== 'modify' && decision) control.title = decision === 'accepted' ?
          (operation === 'create' ? 'Create this file' : 'Remove this file') :
          (operation === 'create' ? 'Do not create this file' : 'Keep this file');
        control.setAttribute('pressed', String(decision ? hunk.decision === decision : editing.has(hunk.id)));
        actions.append(control);
      }
      toolbar.append(meta, actions); section.append(toolbar);
      const oldLines = splitLines(hunk.old), newLines = splitLines(hunk.new);
      let body = section;
      const populate = () => {
        if (['media', 'binary'].includes(file.kind)) {
          const row = node('div', 'diff-row asset-row');
          for (const side of ['before', 'after']) {
            const panel = node('div', 'diff-cell asset-side ' + (side === 'before' ? 'removed' : 'added'));
            const viewer = node('asset-viewer'); panel.append(viewer);
            viewer.model = {path: file.path, mime: file.mime, kind: file.kind,
              size: side === 'before' ? file.size_before : file.size_after, url: this.data.assetUrls[side],
              label: `${side === 'before' ? 'Original' : 'Update'} ${file.path}`,
              absent: side === 'before' ? operation === 'create' : operation === 'delete'};
            row.append(panel);
          }
          body.append(row);
        } else if (editing.has(hunk.id)) {
          const row = node('div', 'diff-editor-row'), left = node('div', 'editor-original'), right = node('div', 'editor-update');
          oldLines.forEach((text, i) => left.append(diffCell(text, hunk.start + i + 1, '-', 'removed')));
          if (!oldLines.length) left.append(diffCell(null, null));
          const field = node('ui-field'); field.setAttribute('label', 'Edit update');
          const input = node('source-editor', 'update-editor');
          input.model = {text: drafts.get(hunk.id) ?? hunk.new, path: file.path, disabled: busy, label: `Update for change ${index + 1} in ${file.path}`};
          input.addEventListener('input', () => {
            if (input.value === hunk.new) drafts.delete(hunk.id); else drafts.set(hunk.id, input.value);
            this.dispatchEvent(new CustomEvent('draft-change', {bubbles: true}));
          }); field.append(input); right.append(field);
          const buttons = node('div', 'editor-actions');
          buttons.append(button('Cancel edit', () => this.action('cancel', hunk)), button('Save edit', () => this.action('save', hunk, {new: input.value}), 'primary'));
          if (hunk.new !== hunk.suggested) buttons.prepend(button('Restore suggestion', () => this.action('save', hunk, {new: hunk.suggested})));
          for (const control of buttons.children) control.disabled = busy;
          right.append(buttons); row.append(left, right); body.append(row);
        } else {
          if (!oldLines.length && !newLines.length && operation !== 'modify') {
            const row = node('div', 'diff-row changed');
            row.append(diffCell(operation === 'delete' ? '(empty file)' : null, null, operation === 'delete' ? '-' : '', operation === 'delete' ? 'removed' : 'empty'),
              diffCell(operation === 'create' ? '(empty file)' : null, null, operation === 'create' ? '+' : '', operation === 'create' ? 'added' : 'empty'));
            body.append(row);
          }
          for (let i = 0; i < Math.max(oldLines.length, newLines.length); i++) {
            const row = node('div', 'diff-row changed');
            row.append(diffCell(oldLines[i] ?? null, i < oldLines.length ? hunk.start + i + 1 : null, i < oldLines.length ? '-' : '', i < oldLines.length ? 'removed' : 'empty'),
              diffCell(newLines[i] ?? null, i < newLines.length ? hunk.start + offset + i + 1 : null, i < newLines.length ? '+' : '', i < newLines.length ? 'added' : 'empty'));
            body.append(row);
          }
        }
      };
      if (operation !== 'modify') {
        const details = node('details', 'changed-file'); details.dataset.path = file.path;
        details.append(node('summary', '', 'Open To See Changed File'));
        body = node('div', 'changed-file-content'); details.append(body); section.append(details);
        let populated = false;
        const open = () => {
          if (details.open && !populated) {
            populated = true; body.append(labels); populate();
            for (const editor of body.querySelectorAll('source-editor')) editor.view?.requestMeasure();
          }
        };
        details.open = Boolean(this.data.fileOpen); open();
        details.addEventListener('toggle', () => {
          this.data.fileOpen = details.open; open();
          this.dispatchEvent(new CustomEvent('file-visibility', {bubbles: true,
            detail: {path: file.path, open: details.open}}));
        });
      } else populate();
      wrapper.append(section); offset += newLines.length - oldLines.length; cursor = hunk.end;
    });
    equal(cursor, base.length, false, true); this.replaceChildren(wrapper); this.updateLocations();
    this.originalHidden = this.data.hideOriginal;
  }
}
customElements.define('review-diff', ReviewDiff);
class SourceViewer extends HTMLElement {
  set text(value) { this.model = {text: value}; }
  set model(value) {
    this.data = value;
    const {text, path, editable, contextEdit, busy, mode} = value;
    if (['media', 'binary'].includes(value.kind)) {
      const viewer = node('asset-viewer'); this.replaceChildren(viewer); viewer.model = value; return;
    }
    const block = node('div', 'source-lines');
    const lines = splitLines(text);
    for (let index = 0; index < Math.max(1, lines.length); index++) {
      if (contextEdit && index === contextEdit.start) {
        const editor = node('source-region-editor'); block.append(editor); editor.model = {region: contextEdit, busy};
        if (contextEdit.end > index) { index = contextEdit.end - 1; continue; }
        if (!lines.length) break;
      }
      const row = node('div', 'source-row'); row.append(node('span', 'line-number', index + 1), code(lines[index] ?? '', mode));
      if (editable && !busy && !contextEdit) editableLine(row, path, index + 1);
      block.append(row);
    }
    this.replaceChildren(block);
  }
}
customElements.define('source-viewer', SourceViewer);
