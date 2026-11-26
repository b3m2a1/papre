import {EditorState, EditorSelection, EditorView, keymap, lineNumbers, drawSelection,
  defaultKeymap, history, historyKeymap, toggleComment, indentWithTab, StreamLanguage,
  MergeView, stex, python, javascript, typescript, json, c, cpp, java, csharp, kotlin,
  scala, shell, ruby, sql, css, xml, yaml, toml} from './vendor/codemirror.js';

const theme = EditorView.theme({
  '&': {fontSize: '12px', backgroundColor: '#fff'},
  '.cm-content': {fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace', padding: '8px 0'},
  '.cm-line': {padding: '0 8px'},
  '.cm-scroller': {overflow: 'auto', maxHeight: '65vh'},
  '.cm-gutters': {backgroundColor: '#f6f8fa', color: '#57606a', borderColor: '#d0d7de'},
  '&.cm-focused': {outline: '2px solid #0969da', outlineOffset: '-2px'},
});
function language(path) {
  const suffix = path.toLowerCase().split('.').pop();
  const parser = {tex: stex, sty: stex, cls: stex, bib: stex, bst: stex,
    py: python, pyw: python, js: javascript, jsx: javascript, mjs: javascript, cjs: javascript,
    ts: typescript, tsx: typescript, json, jsonc: json, c, h: c, cc: cpp, cpp, hpp: cpp,
    java, cs: csharp, kt: kotlin, scala, sh: shell, bash: shell, zsh: shell, rb: ruby, sql,
    css, html: xml, htm: xml, xml, svg: xml, yaml, yml: yaml, toml}[suffix];
  if (parser) return StreamLanguage.define(parser);
  const name = path.toLowerCase().split('/').pop();
  const commentTokens = name === 'makefile' || name === 'cmakelists.txt' || suffix === 'cmake' ? {line: '#'} :
    suffix === 'md' || suffix === 'markdown' ? {block: {open: '<!--', close: '-->'}} : null;
  return commentTokens ? EditorState.languageData.of(() => [{commentTokens}]) : [];
}
export function extensions(path, {readonly = false, label = 'Edit update', change} = {}) {
  return [theme, language(path), lineNumbers(), EditorView.lineWrapping, drawSelection(), history(),
    EditorView.cspNonce.of(document.querySelector('meta[name="papre-style-nonce"]')?.content || ''),
    keymap.of([{key: 'Mod-/', run: toggleComment}, {key: 'Ctrl-/', run: toggleComment}, ...defaultKeymap, ...historyKeymap, indentWithTab]),
    EditorState.readOnly.of(readonly), EditorView.editable.of(!readonly),
    EditorView.contentAttributes.of({'aria-label': label, 'aria-multiline': 'true', spellcheck: 'false'}),
    EditorView.updateListener.of(update => { if (update.docChanged) change?.(update.state.doc.toString()); })];
}

class SourceEditor extends HTMLElement {
  set model(value) {
    this.data = value;
    if (this.isConnected) this.mount();
  }
  connectedCallback() { if (this.data && !this.view) this.mount(); }
  mount() {
    const {text = '', path = '', disabled = false, label = 'Edit update'} = this.data;
    this.view?.destroy(); this.replaceChildren();
    this.view = new EditorView({parent: this, doc: text,
      extensions: extensions(path, {readonly: disabled, label,
        change: () => this.dispatchEvent(new Event('input', {bubbles: true}))})});
  }
  get value() { return this.view?.state.doc.toString() ?? this.data?.text ?? ''; }
  set value(text) {
    this.view.dispatch({changes: {from: 0, to: this.view.state.doc.length, insert: text}});
  }
  focus(options) { this.view?.focus(); }
  setSelectionRange(from, to) { this.view.dispatch({selection: EditorSelection.range(from, to)}); }
  disconnectedCallback() {
    if (this.view) { this.data.text = this.value; this.view.destroy(); this.view = null; }
  }
}
customElements.define('source-editor', SourceEditor);

const conflictPattern = /^<<<<<<< Working tree[^\n]*\n([\s\S]*?)^\|{7} Patch base[^\n]*\n([\s\S]*?)^=======\n([\s\S]*?)^>>>>>>> Patch update[^\n]*(?:\n|$)/gm;
export function conflicts(text) {
  return [...text.matchAll(conflictPattern)].map(match => ({from: match.index, to: match.index + match[0].length,
    current: match[1], base: match[2], incoming: match[3]}));
}
export class ReconcileEditor extends HTMLElement {
  set model(file) {
    this.file = file; this.merge?.destroy(); this.replaceChildren();
    const headings = document.createElement('div'); headings.className = 'diff-headings';
    for (const label of ['Current file · read-only', 'Resolved update · editable']) {
      const span = document.createElement('span'); span.textContent = label; headings.append(span);
    }
    this.choices = document.createElement('div'); this.choices.className = 'merge-choices';
    const host = document.createElement('div'); this.append(headings, this.choices, host);
    this.merge = new MergeView({parent: host,
      a: {doc: file.current, extensions: extensions(file.path, {readonly: true, label: `Current ${file.path}`})},
      b: {doc: file.result, extensions: extensions(file.path, {label: `Resolve ${file.path}`, change: text => {
        file.result = text;
        if (text && file.operation && file.operation !== 'modify') file.result_exists = true;
        this.renderChoices(); this.dispatchEvent(new Event('input', {bubbles: true}));
      }})}, highlightChanges: true, gutter: true, revertControls: 'a-to-b'});
    this.renderChoices();
  }
  renderChoices() {
    this.choices.replaceChildren();
    const items = conflicts(this.file.result);
    items.forEach((item, index) => {
      const row = document.createElement('div'); row.className = 'merge-choice';
      const label = document.createElement('span'); label.textContent = `Conflict ${index + 1}`; row.append(label);
      for (const [label, text] of [['Keep current', item.current], ['Use patch', item.incoming]]) {
        const button = document.createElement('ui-button'); button.setAttribute('label', label);
        button.addEventListener('click', () => {
          if (this.file.operation && this.file.operation !== 'modify') this.file.result_exists = label === 'Keep current' ? this.file.current_exists : this.file.operation !== 'delete';
          this.merge.b.dispatch({changes: {from: item.from, to: item.to, insert: text}});
        });
        row.append(button);
      }
      this.choices.append(row);
    });
  }
  get value() { return this.merge.b.state.doc.toString(); }
  disconnectedCallback() { this.merge?.destroy(); }
}
customElements.define('reconcile-editor', ReconcileEditor);
