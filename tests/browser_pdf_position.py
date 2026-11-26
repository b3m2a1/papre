"""Keep rendered PDF anchors and native page targets across background builds."""
from pathlib import Path
import sys
import tempfile
import threading
import time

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
        source = '\\documentclass{article}\n\\begin{document}\n' + '\\newpage\n'.join(
            f'\\section*{{Page {i}}}\nOriginal paragraph on page {i}.\\par\n' + '\n'.join(
                f'Paragraph {j}. Some further text for testing the position within page {i}.\\par' for j in range(25))
            for i in range(1, 9)) + '\n\\end{document}\n'
        (repo / 'main.tex').write_text(source)
        (repo / 'other.tex').write_text('\\documentclass{article}\\begin{document}Different document.\\end{document}')
        run_git(repo, 'init'); run_git(repo, 'add', '.')
        index = run_git(repo, 'ls-files', '-s').stdout
        store = ReviewStore(Repository(repo), base / 'state', False)
        server = ReviewHTTPServer(('127.0.0.1', 0), store, main='main.tex', state_base=base / 'states')
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True, channel='chromium')
                page = browser.new_page(viewport={'width': 1600, 'height': 1100}); errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.goto(f'http://127.0.0.1:{server.server_port}')
                def settings():
                    if not page.locator('#preview-settings').is_visible():
                        page.get_by_role('button', name='Compilation settings', exact=True).click()
                def close_settings():
                    if page.locator('#preview-settings').is_visible():
                        page.get_by_role('button', name='Compilation settings', exact=True).click()
                def ready():
                    expect(page.locator('#build-badge')).to_contain_text('Ready', timeout=45000)
                def wait_for(predicate):
                    deadline = time.monotonic() + 45
                    while not predicate() and time.monotonic() < deadline: page.wait_for_timeout(50)
                    assert predicate(), 'Timed out waiting for fixture requests'
                def set_anchor(number, offset=.35, horizontal=.3):
                    page.locator('#pdf-pages').evaluate('''(root, anchor) => {
                      const image = root.querySelector(`[data-page="${anchor.page}"]`), r = image.getBoundingClientRect();
                      root.scrollTop += r.top-root.getBoundingClientRect().top-root.clientTop + r.height*anchor.offset;
                      root.scrollLeft = anchor.horizontal * (root.scrollWidth-root.clientWidth);
                    }''', {'page': number, 'offset': offset, 'horizontal': horizontal})
                    page.wait_for_timeout(80)
                def anchor():
                    return page.locator('#pdf-pages').evaluate('''root => {
                      const top=root.getBoundingClientRect().top+root.clientTop;
                      const image=[...root.querySelectorAll('img')].find(image => image.getBoundingClientRect().bottom>top);
                      const r=image.getBoundingClientRect();return {page:Number(image.dataset.page), offset:(top-r.top)/r.height,
                        horizontal:root.scrollLeft/Math.max(1,root.scrollWidth-root.clientWidth)};
                    }''')
                def assert_anchor(wanted):
                    page.wait_for_timeout(150); actual = anchor()
                    assert actual['page'] == wanted['page'], (wanted, actual)
                    assert abs(actual['offset'] - wanted['offset']) < .015, (wanted, actual)
                    assert abs(actual['horizontal'] - wanted['horizontal']) < .02, (wanted, actual)
                target = source.replace('Original paragraph on page 2.', 'Proposed paragraph on page 2.').replace('Original paragraph on page 7.', 'Proposed paragraph on page 7.')
                page.get_by_role('button', name='Import LLM patch', exact=True).click()
                page.locator('#import-title').fill('Preserve PDF position'); page.locator('#patch-input').fill(git_patch({'main.tex': (source, target)}))
                page.get_by_role('button', name='Add to queue', exact=True).click(); ready()
                expect(page.locator('.hunk .change-location').last).to_contain_text('PDF p.', timeout=45000)
                page.locator('.hunk').last.get_by_role('button', name='Scroll to Section', exact=True).click()
                frame = page.locator('#pdf-frame'); first_url = frame.get_attribute('src'); fragment = first_url.split('#')[1]
                page.locator('.hunk').first.get_by_role('button', name='Accept', exact=True).click()
                page.wait_for_function("old => document.querySelector('#pdf-frame').getAttribute('src') !== old", arg=first_url)
                ready(); assert frame.get_attribute('src').endswith('#' + fragment)
                expect(page.locator('#open-pdf')).to_have_attribute('href', frame.get_attribute('src'))
                settings(); page.locator('#pdf-viewer').select_option('pages'); close_settings()
                expect(page.locator('#pdf-pages')).to_be_visible(timeout=45000)
                page.wait_for_function("() => [...document.querySelectorAll('#pdf-pages img')].length>=8 && [...document.querySelectorAll('#pdf-pages img')].every(image=>image.complete&&image.naturalHeight)", timeout=45000)
                settings(); page.locator('#pdf-zoom').select_option('200'); close_settings()
                set_anchor(4); initial=anchor()
                submissions = []
                def hold_submission(route):
                    if route.request.method == 'POST': submissions.append((route, route.fetch()))
                    else: route.continue_()
                page.route('**/api/previews?*', hold_submission)
                page.locator('.hunk').last.get_by_role('button', name='Reject', exact=True).click()
                wait_for(lambda: bool(submissions))
                # The user keeps reading while the compiler runs: capture this later place.
                set_anchor(6, .42, .55); wanted=anchor(); assert wanted != initial
                route, response = submissions.pop(); route.fulfill(response=response)
                ready()
                page.wait_for_function("() => !document.querySelector('#pdf-pages').hidden && document.querySelectorAll('#pdf-pages img').length>=8 && [...document.querySelectorAll('#pdf-pages img')].every(image=>image.complete&&image.naturalHeight)", timeout=45000)
                assert_anchor(wanted)
                page.screenshot(path=str(qa / 'pdf-scroll-preserved.png'))
                # Zoom and viewer toggles preserve the rendered anchor without recompilation.
                settings(); page.locator('#pdf-zoom').select_option('150'); close_settings(); assert_anchor(wanted)
                settings(); page.locator('#pdf-viewer').select_option('browser'); close_settings()
                assert frame.get_attribute('src').endswith('#page=6')
                settings(); page.locator('#pdf-viewer').select_option('pages'); close_settings(); assert_anchor(wanted)
                # A build may complete while the user has hidden the preview pane.
                page.unroute('**/api/previews?*', hold_submission)
                page.get_by_role('button', name='PDF preview', exact=True).click()
                page.locator('#compile-strict').evaluate("input => {input.checked = true; input.dispatchEvent(new Event('change', {bubbles:true}))}"); ready()
                page.wait_for_timeout(500)
                expect(page.locator('#preview-pane')).not_to_be_visible()
                page.get_by_role('button', name='PDF preview', exact=True).click()
                page.wait_for_function("() => document.querySelectorAll('#pdf-pages img').length>=8 && [...document.querySelectorAll('#pdf-pages img')].every(image=>image.complete&&image.naturalHeight)", timeout=45000)
                assert_anchor(wanted)
                print('Checking delayed images and user preemption', flush=True)
                # Hold replacement images to check late loads and user preemption.
                held_images = []; hold_assets = True
                def hold_image(route):
                    if hold_assets: held_images.append(route)
                    else: route.continue_()
                page.route('**/api/previews/*/pages/*', hold_image)
                settings(); page.locator('#compile-strict').uncheck(); close_settings(); ready()
                wait_for(lambda: bool(held_images))
                expect(page.locator('#pdf-pages')).to_be_visible()
                page.locator('#pdf-pages').dispatch_event('wheel')
                set_anchor(3, .2, .4)
                hold_assets = False
                for route in held_images: route.continue_()
                page.unroute('**/api/previews/*/pages/*')
                page.locator('#pdf-pages img').evaluate_all("images => images.forEach(image => image.loading = 'eager')")
                page.wait_for_function("() => document.querySelectorAll('#pdf-pages img').length>=8 && [...document.querySelectorAll('#pdf-pages img')].every(image=>image.complete&&image.naturalHeight)", timeout=45000)
                wanted = {'page': 3, 'offset': .2, 'horizontal': .4}; assert_anchor(wanted)
                print('Checking document changes', flush=True)
                # A main-document change starts at its own location, not another document's page.
                page.locator('#main-file').select_option('other.tex'); ready()
                page.wait_for_function("() => document.querySelector('#pdf-pages img')?.complete && document.querySelector('#pdf-pages img')?.naturalHeight>0")
                assert anchor()['page'] == 1
                page.locator('#main-file').select_option('main.tex'); ready()
                page.wait_for_function("number => document.querySelectorAll('#pdf-pages img').length>=8 && [...document.querySelectorAll('#pdf-pages img')].slice(0,number).every(image=>image.complete&&image.naturalHeight)", arg=wanted['page'], timeout=45000)
                assert_anchor(wanted)
                assert not errors, errors
                assert (repo / 'main.tex').read_text() == source
                assert run_git(repo, 'ls-files', '-s').stdout == index
                print('Checking a shorter PDF', flush=True)
                # A shorter revision clamps to its last page instead of leaving a blank viewport.
                settings(); page.locator('#pdf-zoom').select_option('200'); close_settings()
                set_anchor(8, .05, .2)
                shorter = '\\documentclass{article}\n\\begin{document}\nFirst.\\newpage Second.\n\\end{document}\n'
                (repo / 'main.tex').write_text(shorter)
                settings(); page.locator('#preview-selection').select_option('working'); close_settings(); ready()
                page.wait_for_function("() => document.querySelectorAll('#pdf-pages img').length===2 && [...document.querySelectorAll('#pdf-pages img')].every(image=>image.complete&&image.naturalHeight)", timeout=45000)
                assert anchor()['page'] == 2
                assert not errors, errors
                browser.close()
            print('PASS: native page target, rendered page/offset/horizontal restoration, latest reading position, zoom/viewer/document isolation, source/index unchanged.')
        finally:
            server.shutdown(); server.server_close()


if __name__ == '__main__': main()
