"""Verify per-file reconciliation of mixed patches with native asset viewers."""
from pathlib import Path
import base64
import sys
import tempfile
import threading
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from playwright.sync_api import sync_playwright, expect
from papre.core import Repository, ReviewStore, git_patch, media_content, run_git
from papre.server import ReviewHTTPServer
from test_media import png, pdf


def main():
    parent = ROOT / '.runtime/tests'; parent.mkdir(parents=True, exist_ok=True)
    qa = ROOT / '.runtime/qa'; qa.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent) as folder:
        base = Path(folder); repo = base / 'repo'; repo.mkdir()
        source = 'one\ntwo\nthree\n'
        (repo / 'main.py').write_text(source)
        (repo / 'existing.png').write_bytes(png())
        (repo / 'other.py').write_text('different\n')
        run_git(repo, 'init'); run_git(repo, 'add', '.')
        index = run_git(repo, 'ls-files', '-s').stdout
        store = ReviewStore(Repository(repo, 'code'), base / 'state', False)
        server = ReviewHTTPServer(('127.0.0.1', 0), store, state_base=base / 'states', mode='code')
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True, channel='chromium')
                context = browser.new_context(viewport={'width': 1600, 'height': 1100})
                page = context.new_page(); errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.goto(f'http://127.0.0.1:{server.server_port}')
                def open_reconcile(title, changes, binary_paths=None):
                    patch = git_patch({'main.py': (source, source.replace('two', 'TWO')), **changes}, binary_paths=binary_paths)
                    page.get_by_role('button', name='Import LLM patch', exact=True).click()
                    page.locator('#import-title').fill(title); page.locator('#patch-input').fill(patch)
                    page.get_by_role('button', name='Add to queue', exact=True).click()
                    expect(page.locator('#warning-dialog dialog')).to_be_visible()
                    page.locator('#warning-reconcile button').click()
                    expect(page.locator('#reconcile-dialog dialog')).to_be_visible()
                    return patch
                def section(path):
                    return page.locator('.reconcile-file').filter(has=page.get_by_role('heading', name=path, exact=True))
                def save():
                    page.locator('#reconcile-save button').click()
                    expect(page.locator('#reconcile-dialog dialog')).not_to_be_visible()
                    assert (repo / 'main.py').read_text() == source
                    assert (repo / 'existing.png').read_bytes() == png()
                    assert run_git(repo, 'ls-files', '-s').stdout == index
                incoming = png((0, 200, 0))
                picture = (None, media_content('existing.png', incoming))
                original = open_reconcile('Keep one file', {'existing.png': picture,
                    'new.pdf': (None, media_content('new.pdf', pdf())),
                    'new.bin': (None, base64.b64encode(b'opaque\0content').decode())}, {'new.bin'})
                image = section('existing.png')
                expect(image.locator('asset-viewer img')).to_have_count(2)
                for img in image.locator('asset-viewer img').all():
                    img.evaluate('image => image.decode()')
                    assert img.evaluate('image => image.naturalWidth') == 160
                    assert 'session=' in img.get_attribute('src')
                expect(section('new.pdf').locator('asset-viewer iframe')).to_have_count(1)
                expect(section('new.bin').get_by_role('link', name='Download file', exact=True)).to_be_visible()
                expect(page.locator('#reconcile-save button')).to_be_disabled()
                image.get_by_role('button', name='Keep current file', exact=True).click()
                expect(image.get_by_role('button', name='Keep current file', exact=True)).to_have_attribute('aria-pressed', 'true')
                expect(page.locator('#reconcile-save button')).to_be_enabled()
                # Toggling an omitted text file preserves the live editor and draft.
                text = section('main.py'); editor = text.locator('reconcile-editor')
                editor.evaluate("element => {window.reconcileView = element.merge.b; element.merge.b.dispatch({changes:{from:0,to:3,insert:'ONE'}})}")
                text.get_by_role('button', name='Keep current file', exact=True).click()
                expect(text.locator('.reconcile-contents')).to_have_attribute('inert', '')
                text.get_by_role('button', name='Use resolved update', exact=True).click()
                assert editor.evaluate('element => element.merge.b === window.reconcileView')
                assert editor.evaluate('element => element.value').startswith('ONE\n')
                page.screenshot(path=str(qa / 'reconcile-mixed-files.png'), full_page=True)
                save()
                expect(page.locator('#review-counts')).to_contain_text('3 pending')
                expect(page.locator('review-diff').filter(has=page.get_by_text('existing.png', exact=True))).to_have_count(0)
                assert original in [p.read_text() for p in (repo / 'review_queue/superseded').glob('*.patch')]

                open_reconcile('Replace image', {'existing.png': picture})
                image = section('existing.png')
                image.get_by_role('button', name='Use incoming file', exact=True).click()
                expect(page.locator('#reconcile-save button')).to_be_enabled(); save()
                expect(page.locator('#review-counts')).to_contain_text('2 pending')
                image_review = page.locator('review-diff').filter(has=page.get_by_text('existing.png', exact=True))
                expect(image_review.locator('img')).to_have_count(2)

                open_reconcile('Keep choice across target confirmation', {'existing.png': picture, 'other.py': ('stale\n', 'incoming\n')})
                section('existing.png').get_by_role('button', name='Keep current file', exact=True).click()
                other = section('other.py')
                other.get_by_role('button', name='Confirm target lines', exact=True).click()
                expect(page.locator('#reconcile-files')).not_to_have_attribute('inert', '')
                expect(section('existing.png').get_by_role('button', name='Keep current file', exact=True)).to_have_attribute('aria-pressed', 'true')
                section('other.py').get_by_role('button', name='Use patch', exact=True).click()
                expect(page.locator('#reconcile-save button')).to_be_enabled(); save()
                expect(page.locator('#review-counts')).to_contain_text('2 pending')
                assert not errors, errors
                browser.close()
            print('PASS: per-file choices, native asset viewers, preserved editor drafts and choices, pending saves, source/index untouched.')
        finally:
            server.shutdown(); server.server_close()


if __name__ == '__main__': main()
