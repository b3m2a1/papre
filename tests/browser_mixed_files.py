"""Mixed-file groups and complete-file sections in reviews and failed-patch inspection."""
import base64
from pathlib import Path
import sys
import tempfile
import threading

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from playwright.sync_api import sync_playwright, expect
from papre.core import Repository, ReviewStore, git_patch, run_git
from papre.server import ReviewHTTPServer


def main():
    parent = ROOT / '.runtime/tests'; parent.mkdir(parents=True, exist_ok=True)
    qa = ROOT / '.runtime/qa'; qa.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent) as folder:
        base = Path(folder); repo = base / 'repo'; repo.mkdir()
        tex = '\\documentclass{article}\n\\begin{document}\nOriginal prose.\n\\end{document}\n'
        (repo / 'SI.tex').write_text(tex); (repo / 'old.md').write_text('Old complete file.\n')
        run_git(repo, 'init'); run_git(repo, 'add', '.')
        index = run_git(repo, 'ls-files', '-s').stdout
        store = ReviewStore(Repository(repo), base / 'state', True)
        server = ReviewHTTPServer(('127.0.0.1', 0), store, 'SI.tex', mode='latex', state_base=base / 'states')
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        raw = b'\0binary content\xff'
        encoded = base64.b64encode(raw).decode()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True, channel='chromium')
                context = browser.new_context(viewport={'width': 1600, 'height': 1050})
                page = context.new_page(); errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.goto(f'http://127.0.0.1:{server.server_port}')
                def imported(title, patch):
                    page.get_by_role('button', name='Import LLM patch', exact=True).click()
                    page.locator('#import-title').fill(title); page.locator('#patch-input').fill(patch)
                    page.get_by_role('button', name='Add to queue', exact=True).click()
                    expect(page.locator('#proposal-title')).to_have_text(title)
                patch = git_patch({'SI.tex': (tex, tex.replace('Original', 'Updated')),
                                   'data/new.json': (None, '{"value": 1}\n'),
                                   'old.md': ('Old complete file.\n', None),
                                   'data/new.bin': (None, encoded)}, binary_paths={'data/new.bin'})
                imported('Paper and data', patch)
                expect(page.locator('#warning-dialog dialog')).not_to_be_visible()
                expect(page.locator('#review-mode')).to_have_text('LaTeX review')
                groups = page.locator('#changes > .review-group')
                expect(groups).to_have_count(2)
                expect(groups.nth(0).locator('h2')).to_have_text('Text changes')
                expect(groups.nth(0).locator('review-diff')).to_have_count(1)
                expect(groups.nth(1).locator('h2')).to_have_text('File changes')
                expect(groups.nth(1).locator('review-diff')).to_have_count(3)
                sections = groups.nth(1).locator('details.changed-file')
                expect(sections).to_have_count(3)
                for item in sections.all(): expect(item).not_to_have_attribute('open', '')
                expect(page.locator('article.hunk')).to_have_count(4)
                expect(page.locator('#changes')).to_contain_text('Updated prose.')
                page.screenshot(path=str(qa / 'mixed-files-collapsed.png'))
                data = groups.nth(1).locator('review-diff').nth(0)
                data.locator('details > summary').click()
                expect(data.locator('.added')).to_contain_text('{"value": 1}')
                data.get_by_role('button', name='Edit', exact=True).click()
                editor = data.locator('source-editor'); expect(editor).to_be_visible()
                editor.get_by_role('textbox').fill('{"value": 2, "reviewed": true}\n')
                editor.evaluate('element => {window.liveCreatedEditor = element.view}')
                data.locator('details > summary').click()
                expect(editor).not_to_be_visible()
                data.locator('details > summary').click()
                expect(editor).to_be_visible()
                assert editor.evaluate('element => element.view === window.liveCreatedEditor')
                assert editor.evaluate('element => element.value') == '{"value": 2, "reviewed": true}\n'
                data.get_by_role('button', name='Save edit', exact=True).click()
                expect(data.locator('source-editor')).to_have_count(0)
                expect(data.locator('details.changed-file')).to_have_attribute('open', '')
                expect(data.locator('.added')).to_contain_text('"reviewed": true')
                binary = groups.nth(1).locator('review-diff').nth(2)
                binary.locator('details > summary').click()
                expect(binary.get_by_role('link', name='Download file', exact=True)).to_be_visible()
                expect(binary.locator('img,iframe')).to_have_count(0)
                response = context.request.get(binary.get_by_role('link', name='Download file').evaluate('link => link.href'))
                assert response.body() == raw and 'attachment;' in response.headers['content-disposition']
                groups.nth(0).get_by_role('button', name='Accept', exact=True).click()
                expect(page.locator('#review-counts')).to_contain_text('1 accepted')
                data.get_by_role('button', name='Accept', exact=True).click()
                expect(page.locator('#review-counts')).to_contain_text('2 accepted')
                groups.nth(1).locator('review-diff').nth(1).get_by_role('button', name='Reject', exact=True).click()
                expect(page.locator('#review-counts')).to_contain_text('1 rejected')
                binary.get_by_role('button', name='Reject', exact=True).click()
                expect(page.locator('#review-counts')).to_contain_text('2 rejected')
                page.get_by_role('button', name='Apply accepted changes', exact=True).click()
                expect(page.locator('#apply-summary')).to_have_text('Accepted changes applied')
                assert (repo / 'data/new.json').read_text() == '{"value": 2, "reviewed": true}\n'
                assert not (repo / 'data/new.bin').exists()
                assert (repo / 'old.md').read_text() == 'Old complete file.\n'
                assert run_git(repo, 'ls-files', '-s').stdout == index
                page.get_by_role('button', name='Undo apply', exact=True).click()
                expect(page.locator('#apply-summary')).to_have_text('Apply undone')
                invalid = git_patch({'SI.tex': (tex.replace('Original', 'Stale'), tex.replace('Original', 'New')),
                                     'data/new2.json': (None, '{"from_patch": true}\n'),
                                     'already-gone.csv': ('x,y\n1,2\n', None)})
                imported('Stale paper and added data', invalid)
                expect(page.locator('#warning-dialog dialog')).to_be_visible()
                page.locator('#warning-open').get_by_role('button').click()
                expect(page.locator('#patch-inspector dialog')).to_be_visible()
                inspector = page.locator('#inspector-files')
                expect(inspector.locator('.review-group > h2')).to_have_text(['Text changes', 'File changes'])
                added = inspector.locator('details[data-path="data/new2.json"]')
                added.locator('summary').click()
                expect(added.locator('source-viewer')).to_contain_text('{"from_patch": true}')
                expect(added.locator('source-editor')).to_have_count(0)
                deleted = inspector.locator('details[data-path="already-gone.csv"]')
                deleted.locator('summary').click()
                expect(deleted.locator('source-viewer')).to_contain_text('x,y')
                expect(deleted.locator('source-viewer')).to_contain_text('1,2')
                assert not (repo / 'data/new2.json').exists() and not (repo / 'already-gone.csv').exists()
                assert (repo / 'SI.tex').read_text() == tex
                page.screenshot(path=str(qa / 'mixed-files-inspector.png'))
                assert not errors, errors
                browser.close()
                print('Mixed-file grouping, lazy complete-file sections, JSON editing, binary download, selective Apply/Undo, and stale-patch added/deleted content inspection passed.')
        finally:
            server.shutdown(); server.server_close(); thread.join(2)


if __name__ == '__main__': main()
