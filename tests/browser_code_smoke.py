"""Verify code review and independent windows on one port using disposable repos."""
from pathlib import Path
import shutil
import sys
import tempfile
import threading
from urllib.parse import urlsplit

APP_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_ROOT))

from playwright.sync_api import sync_playwright, expect
from papre.core import git_patch, run_git
from papre.server import DEMO, ROOT, ReviewHTTPServer


def main():
    qa = ROOT / '.runtime/qa'
    qa.mkdir(parents=True, exist_ok=True)
    parent = ROOT / '.runtime/tests'
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent) as folder:
        base = Path(folder)
        repos = []
        for name in ['code-one', 'code-two']:
            repo = base / name
            repo.mkdir()
            shutil.copyfile(DEMO / 'example.py', repo / 'example.py')
            (repo / 'docs').mkdir()
            (repo / 'docs' / 'main.tex').write_text('\\documentclass{article}\n\\begin{document}\nOriginal text.\n\\end{document}\n')
            for args in [('init',), ('add', '.'), ('-c', 'user.name=QA', '-c', 'user.email=qa@example.invalid',
                         '-c', 'core.hooksPath=/dev/null', 'commit', '-m', 'fixture')]:
                result = run_git(repo, *args)
                assert result.returncode == 0, result.stderr.decode()
            repos.append(repo)
        before = (repos[0] / 'example.py').read_text()
        index = run_git(repos[0], 'ls-files', '-s').stdout
        server = ReviewHTTPServer(('127.0.0.1', 0), browse_start=base, state_base=base / 'state')
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f'http://127.0.0.1:{server.server_port}/'
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True, channel='chromium')
                context = browser.new_context(viewport={'width': 1600, 'height': 1000})
                first, second = context.new_page(), context.new_page()
                errors, preview_requests = [], []
                for page in [first, second]:
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.on('request', lambda request: preview_requests.append(request.url) if urlsplit(request.url).path.startswith('/api/previews') else None)
                    page.goto(url)
                    expect(page.locator('#repo-dialog dialog')).to_be_visible()
                    expect(page.locator('#repo-mode')).to_have_value('auto')

                def attach(page, repo, mode='auto', write=False):
                    if not page.locator('#repo-dialog dialog').is_visible():
                        page.get_by_role('button', name='Choose repository', exact=True).click()
                    page.locator('#directory-path').fill(str(repo))
                    page.get_by_role('button', name='Go', exact=True).click()
                    expect(page.get_by_role('button', name='Attach repository', exact=True)).to_be_enabled()
                    if mode == 'auto':
                        expected = 'LaTeX / PDF' if (repo / 'main.tex').exists() else 'Code'
                        expect(page.locator('#repo-mode option[value="auto"]')).to_have_text('Automatic — ' + expected)
                    page.locator('#repo-mode').select_option(mode)
                    page.locator('#repo-write').set_checked(write)
                    if page == first and mode == 'auto' and not (repo / 'main.tex').exists():
                        page.screenshot(path=str(qa / 'auto-code-picker.png'))
                    page.get_by_role('button', name='Attach repository', exact=True).click()
                    expect(page.locator('#repo-dialog dialog')).not_to_be_visible()
                    expect(page.locator('#repo-path')).to_have_text(str(repo))

                def import_patch(page, title, patch):
                    page.get_by_role('button', name='Import LLM patch', exact=True).click()
                    page.locator('#import-title').fill(title)
                    page.locator('#patch-input').fill(patch)
                    page.get_by_role('button', name='Add to queue', exact=True).click()
                    expect(page.locator('#import-dialog dialog')).not_to_be_visible()
                    expect(page.locator('#proposal-title')).to_have_text(title)

                attach(first, repos[0], write=True)
                attach(second, repos[1])
                first_id = first.evaluate("sessionStorage.getItem('papre.session')")
                second_id = second.evaluate("sessionStorage.getItem('papre.session')")
                assert first_id != second_id
                import_patch(first, 'Code changes', (DEMO / 'code-example.patch').read_text())
                expect(first.locator('article[data-hunk]')).to_have_count(2)
                expect(first.locator('#review-mode')).to_have_text('Code review')
                for selector in ['#toggle-preview', '#preview-pane', '#preview-splitter', '#compile']:
                    expect(first.locator(selector)).not_to_be_visible()
                expect(first.get_by_role('button', name='Scroll to Section', exact=True)).to_have_count(0)
                assert first.locator('.syntax-command, .syntax-comment').count() == 0
                expect(second.locator('#queue-count')).to_have_text('0')
                first.screenshot(path=str(qa / 'code-review.png'))

                change = first.locator('article[data-hunk]').first
                change.get_by_role('button', name='Edit', exact=True).click()
                editor = change.locator('source-editor .cm-content')
                editor.fill(editor.evaluate("element => element.closest('source-editor').value") + '    # Reviewed update.\n')
                change.get_by_role('button', name='Save edit', exact=True).click()
                expect(change.locator('source-editor .cm-content')).to_have_count(0)
                change.get_by_role('button', name='Accept', exact=True).click()
                expect(change.locator('.decision')).to_have_text('accepted')
                first.locator('article[data-hunk]').last.get_by_role('button', name='Reject', exact=True).click()
                expect(first.get_by_role('button', name='Apply accepted changes', exact=True)).to_be_enabled()
                assert (repos[0] / 'example.py').read_text() == before
                href = first.locator('#export-patch').get_attribute('href')
                assert 'session=' + first_id in href
                exported = context.request.get(url.rstrip('/') + href)
                assert exported.ok and '# Reviewed update.' in exported.text()
                assert 'average = mean(values)' not in exported.text()
                first.get_by_role('button', name='Apply accepted changes', exact=True).click()
                expect(first.locator('#apply-summary')).to_have_text('Accepted changes applied')
                assert '# Reviewed update.' in (repos[0] / 'example.py').read_text()
                assert (repos[1] / 'example.py').read_text() == before
                assert run_git(repos[0], 'ls-files', '-s').stdout == index
                first.get_by_role('button', name='Undo apply', exact=True).click()
                expect(first.locator('#apply-summary')).to_have_text('Apply undone')
                assert (repos[0] / 'example.py').read_text() == before

                # Source-region editing creates a pending code patch, with no PDF UI.
                first.locator('#file-list').get_by_role('button', name='example.py', exact=True).click()
                first.locator('#source-text .source-row').first.dblclick()
                expect(first.get_by_role('button', name='More context', exact=True)).to_be_visible()
                region = first.locator('source-region-editor source-editor .cm-content')
                region.fill(region.evaluate("element => element.closest('source-editor').value").replace('"""Return the arithmetic mean', '"""Calculate the arithmetic mean'))
                first.get_by_role('button', name='Save as patch', exact=True).click()
                expect(first.locator('#review-counts')).to_contain_text('1 pending')
                first.get_by_role('button', name='Reject pending', exact=True).click()
                expect(first.locator('#review-counts')).to_contain_text('0 pending')
                first.reload()
                expect(first.locator('#repo-path')).to_have_text(str(repos[0]))
                expect(first.locator('#review-mode')).to_have_text('Code review')
                reloaded = first.evaluate("sessionStorage.getItem('papre.session')")
                assert reloaded != first_id

                # Simulate a duplicated tab's copied sessionStorage; it must fork again.
                second.evaluate('id => sessionStorage.setItem("papre.session", id)', reloaded)
                second.reload()
                expect(second.locator('#repo-path')).to_have_text(str(repos[0]))
                assert second.evaluate("sessionStorage.getItem('papre.session')") != reloaded
                attach(second, repos[1])
                expect(first.locator('#repo-path')).to_have_text(str(repos[0]))
                expect(second.locator('#queue-count')).to_have_text('0')
                assert not preview_requests, preview_requests
                assert not server.preview_managers

                # The same port can also serve the full LaTeX/native PDF workflow.
                shutil.copyfile(repos[0] / 'docs' / 'main.tex', repos[0] / 'main.tex')
                attach(first, repos[0], mode='code')
                expect(first.locator('#review-mode')).to_have_text('Code review')
                expect(first.locator('#preview-pane')).not_to_be_visible()
                attach(first, repos[0])
                original = (repos[0] / 'main.tex').read_text()
                import_patch(first, 'LaTeX edit', git_patch({'main.tex': (original, original.replace('Original text.', 'Proposed text.'))}))
                expect(first.locator('#build-badge')).to_contain_text('Ready', timeout=60000)
                expect(first.locator('#pdf-frame')).to_be_visible()
                assert 'session=' + reloaded in first.locator('#pdf-frame').get_attribute('src')
                pdf = context.request.get(url.rstrip('/') + first.locator('#open-pdf').get_attribute('href'))
                assert pdf.ok and pdf.body().startswith(b'%PDF')
                expect(second.locator('#preview-pane')).not_to_be_visible()
                expect(second.locator('#review-mode')).to_have_text('Code review')
                expect(second.locator('#repo-path')).to_have_text(str(repos[1]))
                first.screenshot(path=str(qa / 'code-and-latex-sessions.png'))
                assert not errors, errors
                browser.close()
                print('Automatic root-only mode detection, explicit overrides, code review, independent windows, reload/duplicate isolation, and mixed LaTeX/PDF sessions passed.')
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == '__main__':
    main()
