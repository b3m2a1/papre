"""Review full new/deleted files, preserve rejected operations, and Apply/Undo."""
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
    parent = ROOT / '.runtime/tests'
    parent.mkdir(parents=True, exist_ok=True)
    qa = ROOT / '.runtime/qa'
    qa.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent) as folder:
        base = Path(folder)
        repo = base / 'repo'
        repo.mkdir()
        old = 'def old_value():\n    return 1\n'
        (repo / 'old.py').write_text(old)
        run_git(repo, 'init')
        run_git(repo, 'add', '.')
        index = run_git(repo, 'ls-files', '-s').stdout
        store = ReviewStore(Repository(repo, 'code'), base / 'state', True)
        server = ReviewHTTPServer(('127.0.0.1', 0), store, mode='code', state_base=base / 'states')
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True, channel='chromium')
                page = browser.new_page(viewport={'width': 1500, 'height': 1100})
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.goto(f'http://127.0.0.1:{server.server_port}/')
                def imported(title, changes):
                    page.get_by_role('button', name='Import LLM patch', exact=True).click()
                    page.locator('#import-title').fill(title)
                    page.locator('#patch-input').fill(git_patch(changes))
                    page.get_by_role('button', name='Add to queue', exact=True).click()
                    expect(page.locator('#proposal-title')).to_have_text(title)
                    expect(page.locator('#warning-dialog dialog')).not_to_be_visible()
                    for section in page.locator('review-diff details.changed-file').all():
                        if not section.evaluate('element => element.open'):
                            section.locator('summary').click()
                imported('Create and remove files', {'new/tool.py': (None, 'def new_value():\n    return 2\n'), 'old.py': (old, None), 'empty.py': (None, '')})
                diffs = page.locator('.file-diff')
                expect(diffs).to_have_count(3)
                expect(diffs.nth(0)).to_contain_text('New file')
                expect(diffs.nth(0).locator('.added')).to_contain_text(['def new_value():', '    return 2'])
                expect(diffs.nth(1)).to_contain_text('File deletion')
                expect(diffs.nth(1).locator('.removed')).to_contain_text(['def old_value():', '    return 1'])
                expect(diffs.nth(1).get_by_role('button', name='Edit', exact=True)).to_be_disabled()
                expect(diffs.nth(2)).to_contain_text('(empty file)')
                assert not (repo / 'new/tool.py').exists()
                assert (repo / 'old.py').read_text() == old
                page.screenshot(path=str(qa / 'file-creation-deletion-review.png'), full_page=True)
                diffs.nth(0).get_by_role('button', name='Edit', exact=True).click()
                diffs.nth(0).get_by_role('textbox').fill('def reviewed_value():\n    return 3\n')
                diffs.nth(0).get_by_role('button', name='Save edit', exact=True).click()
                expect(diffs.nth(0).locator('source-editor')).to_have_count(0)
                diffs.nth(0).get_by_role('button', name='Accept', exact=True).click()
                expect(diffs.nth(0).locator('.decision')).to_have_text('accepted')
                diffs.nth(1).get_by_role('button', name='Reject', exact=True).click()
                expect(diffs.nth(1).locator('.decision')).to_have_text('rejected')
                diffs.nth(2).get_by_role('button', name='Accept', exact=True).click()
                expect(page.get_by_role('button', name='Apply accepted changes', exact=True)).to_be_enabled()
                page.get_by_role('button', name='Apply accepted changes', exact=True).click()
                expect(page.locator('#apply-summary')).to_have_text('Accepted changes applied')
                assert (repo / 'new/tool.py').read_text() == 'def reviewed_value():\n    return 3\n'
                assert (repo / 'empty.py').is_file() and (repo / 'old.py').read_text() == old
                page.get_by_role('button', name='Undo apply', exact=True).click()
                expect(page.locator('#apply-summary')).to_have_text('Apply undone')
                assert not (repo / 'new/tool.py').exists() and not (repo / 'empty.py').exists()
                imported('Approve deletion', {'old.py': (old, None)})
                page.get_by_role('button', name='Accept', exact=True).click()
                expect(page.get_by_role('button', name='Apply accepted changes', exact=True)).to_be_enabled()
                page.get_by_role('button', name='Apply accepted changes', exact=True).click()
                expect(page.locator('#apply-summary')).to_have_text('Accepted changes applied')
                assert not (repo / 'old.py').exists()
                page.reload()
                expect(page.locator('#apply-summary')).to_have_text('Accepted changes applied')
                page.get_by_role('button', name='Undo apply', exact=True).click()
                expect(page.locator('#apply-summary')).to_have_text('Apply undone')
                assert (repo / 'old.py').read_text() == old
                assert run_git(repo, 'ls-files', '-s').stdout == index
                page.get_by_role('button', name='Choose repository', exact=True).click()
                page.locator('#repo-mode').select_option('latex')
                page.get_by_role('button', name='Attach repository', exact=True).click()
                expect(page.locator('#repo-dialog dialog')).not_to_be_visible()
                new_main = '\\documentclass{article}\n\\begin{document}\nNew main preview.\n\\end{document}\n'
                imported('Preview a new main', {'new-main.tex': (None, new_main)})
                expect(page.locator('#main-file')).to_have_value('new-main.tex')
                expect(page.locator('#build-badge')).to_contain_text('Ready', timeout=45000)
                expect(page.locator('#pdf-frame')).to_be_visible()
                assert not (repo / 'new-main.tex').exists()
                page.screenshot(path=str(qa / 'file-creation-pdf-preview.png'))
                assert not errors, errors
                browser.close()
                print('Create/edit/reject/delete, empty files, review persistence, Apply/Undo, and unchanged Git index passed.')
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=2)


if __name__ == '__main__':
    main()
