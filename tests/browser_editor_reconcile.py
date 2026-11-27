"""Verify local CodeMirror comments, reconciliation, and archives in a browser."""
from pathlib import Path
import sys
import tempfile
import threading
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from playwright.sync_api import sync_playwright, expect
from papre.core import Repository, ReviewStore, git_patch, run_git
from papre.server import ReviewHTTPServer


def main():
    parent = ROOT / '.runtime/tests'
    parent.mkdir(parents=True, exist_ok=True)
    qa = ROOT / '.runtime/qa'
    qa.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent) as folder:
        base = Path(folder)
        repo = base / 'repo'
        repo.mkdir()
        source = 'one\ntwo\nthree\nfour\nfive\nsix\nseven\neight\nnine\nten\n'
        (repo / 'main.py').write_text(source)
        (repo / 'main.tex').write_text('\\documentclass{article}\n\\begin{document}\nOriginal text.\n\\end{document}\n')
        run_git(repo, 'init')
        run_git(repo, 'add', '.')
        index = run_git(repo, 'ls-files', '-s').stdout
        store = ReviewStore(Repository(repo, 'code'), base / 'state', False)
        server = ReviewHTTPServer(('127.0.0.1', 0), store, state_base=base / 'states', mode='code')
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True, channel='chromium')
                context = browser.new_context(viewport={'width': 1600, 'height': 1000})
                page = context.new_page()
                errors, remote, previews = [], [], []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.on('console', lambda message: errors.append(message.text) if message.type == 'error' else None)
                def request(request):
                    url = urlsplit(request.url)
                    if url.hostname not in {'127.0.0.1', 'localhost'}:
                        remote.append(request.url)
                    if url.path.startswith('/api/previews'):
                        previews.append(request.url)
                page.on('request', request)
                page.goto(f'http://127.0.0.1:{server.server_port}')

                def import_patch(title, patch):
                    page.get_by_role('button', name='Import LLM patch', exact=True).click()
                    page.locator('#import-title').fill(title)
                    page.locator('#patch-input').fill(patch)
                    page.get_by_role('button', name='Add to queue', exact=True).click()
                    expect(page.locator('#proposal-title')).to_have_text(title)

                import_patch('Editor comments', git_patch({'main.py': (source, source.replace('two\n', 'changed line\nsecond line\n'))}))
                change = page.locator('article.hunk').first
                change.get_by_role('button', name='Edit', exact=True).click()
                editor = change.locator('source-editor')
                assert editor.locator('.cm-gutters').bounding_box()['x'] < editor.locator('.cm-content').bounding_box()['x']
                editor.evaluate('element => {element.focus(); element.setSelectionRange(0, element.value.length)}')
                page.keyboard.press('Meta+/')
                assert editor.evaluate('element => element.value') == '# changed line\n# second line\n'
                page.keyboard.press('Meta+/')
                assert editor.evaluate('element => element.value') == 'changed line\nsecond line\n'
                page.keyboard.press('Control+/')
                assert editor.evaluate('element => element.value').startswith('# changed')
                page.keyboard.press('Meta+z')
                assert editor.evaluate('element => element.value') == 'changed line\nsecond line\n'
                # Toggling the original resizes the live editor, retaining text,
                # selection, and undo; no source or review decision is changed.
                diff = page.locator('review-diff').first
                split_width = editor.bounding_box()['width']
                editor.evaluate('element => {element.focus(); element.setSelectionRange(0, element.value.length)}')
                page.keyboard.press('Meta+/')
                draft = editor.evaluate('element => element.value')
                selection = editor.evaluate('element => element.view.state.selection.toJSON()')
                editor.evaluate('element => {window.retainedEditor = element.view}')
                diff.get_by_role('button', name='Hide Original', exact=True).click()
                expect(diff).to_have_class('original-hidden')
                expect(diff.get_by_role('button', name='Show Original', exact=True)).to_have_attribute('aria-pressed', 'true')
                expect(change.locator('.editor-original')).not_to_be_visible()
                expect(diff.locator('.diff-labels span').first).not_to_be_visible()
                assert editor.bounding_box()['width'] > split_width * 1.8
                assert editor.evaluate('element => element.view === window.retainedEditor')
                assert editor.evaluate('element => element.value') == draft
                assert editor.evaluate('element => element.view.state.selection.toJSON()') == selection
                assert (repo / 'main.py').read_text() == source
                assert run_git(repo, 'ls-files', '-s').stdout == index
                page.screenshot(path=str(qa / 'update-only-editor.png'))
                diff.get_by_role('button', name='Show Original', exact=True).press('Enter')
                expect(change.locator('.editor-original')).to_be_visible()
                assert editor.evaluate('element => element.view === window.retainedEditor')
                editor.evaluate('element => element.focus()')
                page.keyboard.press('Meta+z')
                assert editor.evaluate('element => element.value') == 'changed line\nsecond line\n'
                diff.get_by_role('button', name='Hide Original', exact=True).click()
                page.screenshot(path=str(qa / 'codemirror-update-editor.png'))
                change.get_by_role('button', name='Save edit', exact=True).click()
                expect(change.locator('source-editor')).to_have_count(0)
                expect(diff.get_by_role('button', name='Show Original', exact=True)).to_be_visible()
                expect(change.locator('.diff-row > .diff-cell').first).not_to_be_visible()
                page.locator('#context-size').select_option('all')
                expect(diff).to_have_class('original-hidden')
                expect(diff.locator('.diff-row').first.locator('.diff-cell').first).not_to_be_visible()
                diff.get_by_role('button', name='Show Original', exact=True).click()
                expect(diff.locator('.diff-labels span').first).to_be_visible()
                expect(diff.locator('.diff-row').first.locator('.diff-cell').first).to_be_visible()


                # The saved baseline supports a true three-way conflict.
                current = source.replace('two\n', 'Current local edit\n')
                (repo / 'main.py').write_text(current)
                if not page.locator('#warning-dialog dialog').is_visible():
                    page.get_by_role('button', name='Refresh', exact=True).click()
                expect(page.locator('#warning-dialog dialog')).to_be_visible()
                page.locator('#warning-reconcile').get_by_role('button').click()
                expect(page.locator('#reconcile-dialog dialog')).to_be_visible()
                expect(page.locator('#reconcile-save button')).to_be_disabled()
                current_editor = page.get_by_role('textbox', name='Current main.py', exact=True)
                expect(current_editor).to_have_attribute('contenteditable', 'false')
                right = page.get_by_role('textbox', name='Resolve main.py', exact=True)
                assert current_editor.bounding_box()['x'] + current_editor.bounding_box()['width'] < right.bounding_box()['x'] + 2
                page.screenshot(path=str(qa / 'reconcile-three-way.png'))
                page.get_by_role('button', name='Use patch', exact=True).click()
                expect(page.locator('#reconcile-save button')).to_be_enabled()
                page.get_by_role('button', name='Save reconciled patch', exact=True).click()
                expect(page.locator('#reconcile-dialog dialog')).not_to_be_visible()
                expect(page.locator('#review-counts')).to_contain_text('1 pending')
                assert (repo / 'main.py').read_text() == current
                page.locator('article.hunk').first.get_by_role('button', name='Reject', exact=True).click()
                expect(page.locator('#review-counts')).to_contain_text('1 rejected')

                # Archived patches can be revived as new reviews without removing the archive.
                page.locator('#archive-list').locator('xpath=..').locator('summary').click()
                page.locator('#archive-list').get_by_role('button').first.click()
                expect(page.locator('#archive-dialog dialog')).to_be_visible()
                archived = (repo / 'review_queue/superseded').glob('*.patch')
                archived_bytes = {path.name: path.read_bytes() for path in archived}
                page.locator('#archive-reconcile').get_by_role('button').click()
                expect(page.locator('#reconcile-dialog dialog')).to_be_visible()
                for confirm in page.get_by_role('button', name='Confirm target lines', exact=True).all():
                    if confirm.is_visible():
                        confirm.click()
                        expect(page.locator('#reconcile-files')).not_to_have_attribute('inert', '')
                if page.get_by_role('button', name='Use patch', exact=True).count():
                    page.get_by_role('button', name='Use patch', exact=True).first.click()
                expect(page.locator('#reconcile-save button')).to_be_enabled()
                page.get_by_role('button', name='Save reconciled patch', exact=True).click()
                expect(page.locator('#reconcile-dialog dialog')).not_to_be_visible()
                assert all((repo / 'review_queue/superseded' / name).read_bytes() == data for name, data in archived_bytes.items())
                assert (repo / 'main.py').read_text() == current
                assert run_git(repo, 'ls-files', '-s').stdout == index
                assert not remote and not previews, (remote, previews)

                # Jump among the remaining changes without leaving this queued patch.
                nav_source = ''.join(f'line {i} = {i}\n' for i in range(240))
                (repo / 'nav.py').write_text(nav_source)
                (repo / 'z-nav.py').write_text('original\n')
                nav_update = nav_source
                for number in (20, 80, 140, 200): nav_update = nav_update.replace(f'line {number} = {number}\n', f'changed {number}\n')
                import_patch('Navigate unresolved changes', git_patch({'nav.py': (nav_source, nav_update),
                    'z-nav.py': ('original\n', 'updated\n'), 'a-created.txt': (None, 'Created file content.\n')}))
                expect(page.locator('article.hunk')).to_have_count(6)
                ids = page.locator('article.hunk').evaluate_all('sections => sections.map(section => section.dataset.hunk)')
                def change(identifier): return page.locator(f'article[data-hunk="{identifier}"]')
                change(ids[0]).get_by_role('button', name='Accept', exact=True).click()
                expect(page.locator('#review-counts')).to_contain_text('5 pending')
                change(ids[2]).get_by_role('button', name='Reject', exact=True).click()
                expect(page.locator('#review-counts')).to_contain_text('4 pending')
                writes = []
                page.on('request', lambda request: writes.append(request.url) if request.method == 'POST' else None)
                def jump(identifier, toolbar=False):
                    control = '#next-unresolved' if toolbar else '#next-unresolved-footer'
                    page.locator(control + ' button').click()
                    page.wait_for_function('id => document.activeElement?.dataset.hunk === id', arg=identifier)
                    page.wait_for_function('id => {const top=document.querySelector(`[data-hunk="${id}"] .hunk-toolbar`).getBoundingClientRect().top; return top>=0 && top<innerHeight-80}', arg=identifier)
                page.evaluate('window.scrollTo(0,0)')
                jump(ids[1], toolbar=True)
                for identifier in (ids[3], ids[4], ids[5], ids[1]): jump(identifier)
                assert change(ids[5]).locator('details.changed-file').evaluate('details => details.open')
                # Navigating is reversible even with an unsaved live CodeMirror draft.
                change(ids[1]).get_by_role('button', name='Edit', exact=True).click()
                nav_editor = change(ids[1]).locator('source-editor')
                nav_editor.evaluate("element => {window.navigationEditor=element.view; element.view.dispatch({changes:{from:0,to:0,insert:'draft '}})}")
                draft = nav_editor.evaluate('element => element.value')
                for identifier in (ids[3], ids[4], ids[5], ids[1]): jump(identifier)
                assert nav_editor.evaluate('element => element.view === window.navigationEditor')
                assert nav_editor.evaluate('element => element.value') == draft
                expect(page.locator('#review-counts')).to_contain_text('4 pending')
                assert not writes, writes
                page.screenshot(path=str(qa / 'next-unresolved-change.png'))
                change(ids[1]).get_by_role('button', name='Cancel edit', exact=True).click()
                page.get_by_role('button', name='Accept pending', exact=True).click()
                expect(page.locator('#review-counts')).to_contain_text('0 pending')
                expect(page.locator('#next-unresolved button')).to_be_disabled()
                expect(page.locator('#next-unresolved-footer button')).to_be_disabled()
                assert (repo / 'nav.py').read_text() == nav_source
                assert (repo / 'z-nav.py').read_text() == 'original\n'
                assert not (repo / 'a-created.txt').exists()
                assert run_git(repo, 'ls-files', '-s').stdout == index

                # TeX's shortcut uses percent comments in the shared editor too.
                page.get_by_role('button', name='Choose repository', exact=True).click()
                page.locator('#repo-mode').select_option('latex')
                page.get_by_role('button', name='Attach repository', exact=True).click()
                original = (repo / 'main.tex').read_text()
                import_patch('TeX comments', git_patch({'main.tex': (original, original.replace('Original text.', 'First line.\nSecond line.'))}))
                page.locator('article.hunk').first.get_by_role('button', name='Edit', exact=True).click()
                editor = page.locator('article.hunk source-editor').first
                editor.evaluate('element => {element.focus(); element.setSelectionRange(0, element.value.length)}')
                page.keyboard.press('Meta+/')
                assert editor.evaluate('element => element.value') == '% First line.\n% Second line.\n'
                page.keyboard.press('Meta+/')
                assert editor.evaluate('element => element.value') == 'First line.\nSecond line.\n'
                page.locator('#next-unresolved-footer button').click()
                assert editor.evaluate('element => element.value') == 'First line.\nSecond line.\n'
                expect(page.locator('article.hunk')).to_be_focused()
                assert not errors, errors
                browser.close()
                print('CodeMirror comments/undo, reconciliation, archive revival, unresolved-change navigation/wrap, live drafts, read-only source, and local-only assets passed.')
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == '__main__':
    main()
