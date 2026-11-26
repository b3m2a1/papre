"""Image/PDF review and failed-patch inspection through the browser UI."""
from pathlib import Path
import sys
import tempfile
import threading
import time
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
        (repo / 'main.py').write_text('Current source.\n')
        run_git(repo, 'init'); run_git(repo, 'add', '.')
        index = run_git(repo, 'ls-files', '-s').stdout
        store = ReviewStore(Repository(repo, 'code'), base / 'state', True)
        server = ReviewHTTPServer(('127.0.0.1', 0), store, mode='code', state_base=base / 'states')
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True, channel='chromium')
                context = browser.new_context(viewport={'width': 1500, 'height': 1000})
                page = context.new_page(); errors, previews = [], []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.on('request', lambda request: previews.append(request.url) if urlsplit(request.url).path.startswith('/api/previews') else None)
                page.goto(f'http://127.0.0.1:{server.server_port}')
                def imported(title, patch):
                    page.get_by_role('button', name='Import LLM patch', exact=True).click()
                    page.locator('#import-title').fill(title); page.locator('#patch-input').fill(patch)
                    page.get_by_role('button', name='Add to queue', exact=True).click()
                    expect(page.locator('#proposal-title')).to_have_text(title)
                svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="160" height="100"><style>.green{fill:green}</style><rect width="160" height="100" class="green"/></svg>'
                patch = git_patch({'figures/new.png': (None, media_content('figures/new.png', png())),
                                   'report.pdf': (None, media_content('report.pdf', pdf())),
                                   'diagram.svg': (None, media_content('diagram.svg', svg))})
                imported('Illustrations and PDF', patch)
                expect(page.locator('#warning-dialog dialog')).not_to_be_visible()
                diffs = page.locator('review-diff'); expect(diffs).to_have_count(3)
                for item in diffs.all():
                    expect(item.locator('details.changed-file')).not_to_have_attribute('open', '')
                    item.locator('details.changed-file > summary').click()
                image = diffs.nth(0).locator('.added img'); expect(image).to_be_visible()
                image.evaluate('image => image.decode()'); assert image.evaluate('image => image.naturalWidth') == 160
                expect(diffs.nth(0).get_by_role('button', name='Edit', exact=True)).to_be_disabled()
                frame = diffs.nth(1).locator('.added iframe'); expect(frame).to_be_visible()
                assert context.request.get(frame.evaluate('frame => frame.src')).body().startswith(b'%PDF')
                frame.scroll_into_view_if_needed()
                deadline, plugin = time.monotonic() + 15, None
                while time.monotonic() < deadline:
                    for child in page.frames:
                        if child.url == frame.evaluate('element => element.src') and child.locator('embed').count():
                            plugin = child.locator('embed'); break
                    if plugin is not None: break
                    page.wait_for_timeout(100)
                assert plugin is not None, 'The browser PDF plugin did not initialize'
                expect(plugin).to_be_visible()
                page.screenshot(path=str(qa / 'native-asset-pdf.png'))
                svg_image = diffs.nth(2).locator('.added img'); svg_image.scroll_into_view_if_needed(); svg_image.evaluate('image => image.decode()')
                diffs.nth(0).get_by_role('button', name='Hide Original', exact=True).click()
                expect(diffs.nth(0).locator('.removed')).not_to_be_visible()
                page.screenshot(path=str(qa / 'media-patch-review.png'), full_page=True)
                assert not (repo / 'figures/new.png').exists() and not (repo / 'report.pdf').exists()
                diffs.nth(0).get_by_role('button', name='Accept', exact=True).click()
                expect(page.locator('#review-counts')).to_contain_text('1 accepted')
                diffs.nth(1).get_by_role('button', name='Accept', exact=True).click()
                expect(page.locator('#review-counts')).to_contain_text('2 accepted')
                diffs.nth(2).get_by_role('button', name='Reject', exact=True).click()
                expect(page.locator('#review-counts')).to_contain_text('1 rejected')
                page.get_by_role('button', name='Apply accepted changes', exact=True).click()
                expect(page.locator('#apply-summary')).to_have_text('Accepted changes applied')
                assert (repo / 'figures/new.png').read_bytes() == png()
                assert (repo / 'report.pdf').read_bytes() == pdf()
                assert not (repo / 'diagram.svg').exists()
                page.locator('#file-list').get_by_role('button', name='figures/new.png', exact=True).click()
                expect(page.locator('#source-text img')).to_be_visible()
                page.get_by_role('button', name='Back to patch', exact=True).click()
                page.get_by_role('button', name='Undo apply', exact=True).click()
                expect(page.locator('#apply-summary')).to_have_text('Apply undone')
                assert not (repo / 'report.pdf').exists() and not (repo / 'figures/new.png').exists()
                assert run_git(repo, 'ls-files', '-s').stdout == index
                invalid = git_patch({'main.py': ('Old source.\n', 'Suggested source.\n')})
                imported('Cannot apply', invalid)
                expect(page.locator('#warning-dialog dialog')).to_be_visible()
                page.locator('#warning-open').get_by_role('button').click()
                expect(page.locator('#patch-inspector dialog')).to_be_visible()
                expect(page.locator('#inspector-text')).to_have_text(invalid)
                expect(page.locator('#inspector-files')).to_contain_text('main.py')
                page.screenshot(path=str(qa / 'failed-patch-inspector.png'))
                page.locator('#inspector-files').get_by_role('button', name='Open file', exact=True).click()
                expect(page.locator('#source-title')).to_have_text('main.py')
                expect(page.locator('#source-text')).to_contain_text('Current source.')
                page.get_by_role('button', name='Back to patch', exact=True).click()
                expect(page.locator('#changes').get_by_role('button', name='Open patch', exact=True)).to_be_visible()
                assert not errors and not previews, (errors, previews)
                browser.close()
                print('Media previews, SVG image isolation, whole-file decisions, Apply/Undo, failed-patch text and target inspection, and no TeX work in code mode passed.')
        finally:
            server.shutdown(); server.server_close(); thread.join(2)


if __name__ == '__main__': main()
