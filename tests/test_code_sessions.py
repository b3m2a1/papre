import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from unittest.mock import patch

from papre.core import Repository, ReviewError, ReviewStore, git_patch, run_git
from papre.preview import PreviewManager
from papre.server import ROOT, ReviewHTTPServer


class Client:
    def __init__(self, url, resume=None):
        self.url = url
        self.session = None
        bootstrap = self.get('/api/session')
        self.session = self.post('/api/sessions', {'resume': resume}, token=bootstrap['token'])

    def request(self, path, data=None, token=None, key=None, raw=False):
        if self.session:
            path += ('&' if '?' in path else '?') + urlencode({'session': self.session['id']})
        headers = {}
        if data is not None:
            headers = {'Content-Type': 'application/json', 'X-Review-Token': token or self.session['token']}
            if key is not None or self.session and self.session['repo_key']:
                headers['X-Repository-Key'] = key or self.session['repo_key']
        request = Request(self.url + path, data=json.dumps(data).encode() if data is not None else None, headers=headers)
        with urlopen(request, timeout=15) as response:
            return response.read() if raw else json.load(response)

    def get(self, path, **kwargs):
        return self.request(path, **kwargs)

    def post(self, path, data, **kwargs):
        return self.request(path, data, **kwargs)

    def attach(self, path, mode='code', allow_write=False):
        self.session = self.post('/api/repository', {'path': str(path), 'mode': mode, 'allow_write': allow_write})
        return self.session


class CodeSessionTests(unittest.TestCase):
    def setUp(self):
        parent = ROOT / '.runtime/tests'
        parent.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=parent)
        self.root = Path(self.temp.name)
        self.repos = []
        for name, value in [('first', 1), ('second', 10)]:
            repo = self.root / name
            repo.mkdir()
            (repo / 'main.py').write_text(f'def answer():\n    return {value}\n\n# More context.\n')
            (repo / 'settings.toml').write_text('enabled = true\n')
            (repo / 'Makefile').write_text('test:\n\tpython -m unittest\n')
            (repo / 'main.tex').write_text('\\documentclass{article}\n\\begin{document}\nExample.\n\\end{document}\n')
            (repo / 'binary.dat').write_bytes(b'\x00\xff\x00')
            (repo / 'windows.txt').write_bytes(b'CRLF\r\n')
            (repo / '.hidden.py').write_text('private = True\n')
            (repo / 'link.py').symlink_to(repo / 'main.py')
            for args in [('init',), ('add', '.'), ('-c', 'user.name=QA', '-c', 'user.email=qa@example.invalid',
                         '-c', 'core.hooksPath=/dev/null', 'commit', '-m', 'fixture')]:
                self.assertEqual(run_git(repo, *args).returncode, 0)
            self.repos.append(repo)
        self.server = ReviewHTTPServer(('127.0.0.1', 0), browse_start=self.root, state_base=self.root / 'states', mode='code')
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f'http://127.0.0.1:{self.server.server_port}'

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temp.cleanup()

    def proposal(self, client, after='    return 2\n'):
        before = (self.repos[0] / 'main.py').read_text()
        queued = client.post('/api/import', {'title': 'Code edit', 'patch': git_patch({'main.py': (before, before.replace('    return 1\n', after))})})
        proposal = client.post(f"/api/queue/{queued['id']}/open", {})['proposal']
        self.assertIsNotNone(proposal)
        return queued, proposal

    def test_code_mode_has_no_tex_tools_and_excludes_unsupported_source(self):
        with patch('papre.server.PreviewManager.available', side_effect=AssertionError('TeX detection in code mode')):
            client = Client(self.url)
            session = client.attach(self.repos[0])
            self.assertIsNone(session['compiler'])
            self.assertEqual(session['main'], '')
            self.assertEqual(set(session['files']), {'main.py', 'settings.toml', 'Makefile', 'main.tex', 'binary.dat'})
            self.assertEqual(self.server.preview_managers, [])
            queued, proposal = self.proposal(client)
            hunk = proposal['files'][0]['hunks'][0]
            client.post(f"/api/queue/{queued['id']}/review", {'revision': proposal['revision'], 'decisions': [{'id': hunk['id'], 'decision': 'rejected'}]})
            for path, data in [('/api/previews', {}), ('/api/previews/cancel', {}), ('/api/previews/missing/source', {})]:
                with self.subTest(path=path), self.assertRaises(HTTPError) as error:
                    client.post(path, data)
                self.assertEqual(error.exception.code, 409)
            with self.assertRaises(HTTPError) as error:
                client.get('/api/previews/missing/pdf')
            self.assertEqual(error.exception.code, 409)
            context = client.post('/api/context', {'files': ['main.py', 'settings.toml']})['text']
            self.assertIn('Review this code repository', context)
            self.assertNotIn('scientific LaTeX', context)
            self.assertNotIn('binary.dat', session['context_files'])
            self.assertEqual(client.get('/api/file?path=binary.dat')['kind'], 'binary')
            for name in ['.hidden.py', 'link.py', '../main.py', '.git/config', 'review_queue/code.patch', 'windows.txt']:
                with self.subTest(name=name), self.assertRaises(HTTPError):
                    client.get('/api/file?' + urlencode({'path': name}))

    def test_file_operations_use_review_permissions_without_staging_or_tex(self):
        client = Client(self.url)
        client.attach(self.repos[0])
        current = (self.repos[0] / 'main.py').read_text()
        index = run_git(self.repos[0], 'ls-files', '-s').stdout
        with patch('papre.server.PreviewManager.available', side_effect=AssertionError('TeX discovery')):
            queued = client.post('/api/import', {'patch': git_patch({'new/utility.py': (None, 'VALUE = 42\n'), 'main.py': (current, None)})})
            proposal = client.post(f"/api/queue/{queued['id']}/open", {})['proposal']
            self.assertEqual([f['operation'] for f in proposal['files']], ['create', 'delete'])
            result = client.post(f"/api/queue/{queued['id']}/review", {'revision': proposal['revision'], 'decisions': [
                {'id': f['hunks'][0]['id'], 'decision': 'accepted' if f['operation'] == 'create' else 'rejected'} for f in proposal['files']]})
            with self.assertRaises(HTTPError) as caught:
                client.post(f"/api/queue/{queued['id']}/apply", {'revision': result['proposal']['revision']})
            self.assertEqual(caught.exception.code, 403)
            self.assertFalse((self.repos[0] / 'new/utility.py').exists())
            writer = Client(self.url)
            writer.attach(self.repos[0], allow_write=True)
            applied = writer.post(f"/api/queue/{queued['id']}/apply", {'revision': result['proposal']['revision']})
            self.assertEqual((self.repos[0] / 'new/utility.py').read_text(), 'VALUE = 42\n')
            self.assertEqual((self.repos[0] / 'main.py').read_text(), current)
            writer.post(f"/api/queue/{queued['id']}/undo", {'revision': applied['proposal']['revision']})
            self.assertFalse((self.repos[0] / 'new/utility.py').exists())
            self.assertEqual(run_git(self.repos[0], 'ls-files', '-s').stdout, index)

    def test_automatic_attachment_uses_root_files_and_never_probes_tex_for_code(self):
        repo = self.repos[0]
        (repo / 'docs').mkdir()
        (repo / 'main.tex').rename(repo / 'docs' / 'main.tex')
        (repo / '.hidden.tex').write_text('Hidden file.\n')
        (repo / 'folder.tex').mkdir()
        (repo / 'linked.tex').symlink_to(repo / 'docs' / 'main.tex')
        with patch('papre.server.PreviewManager.available', side_effect=AssertionError('TeX detection in automatic code mode')):
            client = Client(self.url)
            listing = client.get('/api/directories?' + urlencode({'path': str(repo)}))
            self.assertEqual(listing['detected_mode'], 'code')
            # An omitted mode also requests detection, rather than inheriting a window's mode.
            client.session = client.post('/api/repository', {'path': str(repo)})
            self.assertEqual(client.session['mode'], 'code')
            self.assertEqual(client.session['mode_preference'], 'auto')
            self.assertIsNone(client.session['compiler'])
            self.assertEqual(self.server.preview_managers, [])
            clone = Client(self.url, resume=client.session['id'])
            self.assertEqual(clone.session['mode_preference'], 'auto')
        other = Client(self.url)
        session = other.attach(self.repos[1], mode='auto')
        self.assertEqual(session['mode'], 'latex')
        self.assertEqual(session['mode_preference'], 'auto')
        self.assertEqual(client.get('/api/session')['mode'], 'code')
        session = client.attach(repo, mode='latex')
        self.assertEqual(session['mode'], 'latex')
        self.assertEqual(session['mode_preference'], 'latex')
        self.assertEqual(session['main'], 'docs/main.tex')
        with patch('papre.server.PreviewManager.available', side_effect=AssertionError('TeX discovery after automatic reattachment')):
            client.session = client.post('/api/repository', {'path': str(repo)})
            self.assertEqual(client.session['mode'], 'code')
            self.assertEqual(client.session['mode_preference'], 'auto')

    def test_automatic_attachment_rechecks_root_when_tex_is_added_or_removed(self):
        repo = self.repos[0]
        client = Client(self.url)
        self.assertEqual(client.attach(repo, mode='auto')['mode'], 'latex')
        (repo / 'main.tex').unlink()
        self.assertEqual(client.attach(repo, mode='auto')['mode'], 'code')
        # Adding an untracked root document is sufficient; overrides still take precedence.
        (repo / 'Paper.tex').write_text('\\documentclass{article}\n')
        self.assertEqual(client.attach(repo, mode='auto')['mode'], 'latex')
        self.assertEqual(client.session['main'], 'Paper.tex')
        self.assertEqual(client.attach(repo, mode='code')['mode'], 'code')

    def test_independent_repos_tokens_queue_downloads_apply_and_undo(self):
        first, second = Client(self.url), Client(self.url)
        first.attach(self.repos[0], allow_write=True)
        second.attach(self.repos[1])
        queued, proposal = self.proposal(first)
        self.assertEqual(second.get('/api/queue')['entries'], [])
        self.assertEqual(first.get('/api/session')['repo']['root'], str(self.repos[0]))
        self.assertEqual(second.get('/api/session')['repo']['root'], str(self.repos[1]))
        for endpoint in [f"/api/queue/{queued['id']}/open", f"/api/proposals/{proposal['id']}/review"]:
            with self.subTest(endpoint=endpoint), self.assertRaises(HTTPError) as error:
                second.post(endpoint, {'revision': proposal['revision'], 'decisions': []})
            self.assertEqual(error.exception.code, 404)
        with self.assertRaises(HTTPError) as error:
            second.post('/api/import', {'patch': 'bad'}, token=first.session['token'])
        self.assertEqual(error.exception.code, 403)
        with self.assertRaises(HTTPError) as error:
            first.post('/api/import', {'patch': 'bad'}, key=second.session['repo_key'])
        self.assertEqual(error.exception.code, 409)
        hunk = proposal['files'][0]['hunks'][0]
        result = first.post(f"/api/queue/{queued['id']}/review", {'revision': proposal['revision'], 'decisions': [
            {'id': hunk['id'], 'new': '    return 3\n', 'decision': 'accepted'}]})
        self.assertTrue(result['entry']['path'].startswith('processed/'))
        exported = first.get(f"/api/proposals/{proposal['id']}/patch", raw=True)
        self.assertIn(b'+    return 3', exported)
        before_index = run_git(self.repos[0], 'ls-files', '-s').stdout
        result = first.post(f"/api/queue/{queued['id']}/apply", {'revision': result['proposal']['revision']})
        self.assertIn('return 3', (self.repos[0] / 'main.py').read_text())
        self.assertIn('return 10', (self.repos[1] / 'main.py').read_text())
        self.assertEqual(run_git(self.repos[0], 'ls-files', '-s').stdout, before_index)
        first.post(f"/api/queue/{queued['id']}/undo", {'revision': result['proposal']['revision']})
        self.assertIn('return 1', (self.repos[0] / 'main.py').read_text())

    def test_same_repo_permissions_and_concurrent_revision_guards(self):
        writable, readonly = Client(self.url), Client(self.url)
        writable.attach(self.repos[0], allow_write=True)
        readonly.attach(self.repos[0])
        self.assertIs(self.server.sessions[writable.session['id']].store, self.server.sessions[readonly.session['id']].store)
        queued, proposal = self.proposal(writable)
        hunk = proposal['files'][0]['hunks'][0]
        def review(client):
            try:
                client.post(f"/api/queue/{queued['id']}/review", {'revision': proposal['revision'], 'decisions': [{'id': hunk['id'], 'decision': 'accepted'}]})
                return 200
            except HTTPError as error:
                return error.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(review, [writable, readonly])), [200, 409])
        current = writable.get(f"/api/proposals/{proposal['id']}")
        for endpoint in [f"/api/queue/{queued['id']}/apply", f"/api/proposals/{proposal['id']}/apply"]:
            with self.subTest(endpoint=endpoint), self.assertRaises(HTTPError) as error:
                readonly.post(endpoint, {'revision': current['revision']})
            self.assertEqual(error.exception.code, 403)
        self.assertFalse(readonly.get('/api/session')['allow_write'])
        self.assertTrue(writable.get('/api/session')['allow_write'])

    def test_reload_or_duplicate_forks_selection_and_mode(self):
        original = Client(self.url)
        original.attach(self.repos[0])
        clone = Client(self.url, resume=original.session['id'])
        self.assertNotEqual(clone.session['id'], original.session['id'])
        self.assertEqual(clone.session['repo']['root'], str(self.repos[0]))
        old_token = original.session['token']
        clone.attach(self.repos[1], mode='latex')
        self.assertEqual(set(clone.get('/api/session')['files']), {'main.py', 'settings.toml', 'Makefile', 'main.tex', 'binary.dat'})
        self.assertEqual(original.get('/api/session')['token'], old_token)
        self.assertEqual(original.get('/api/session')['repo']['root'], str(self.repos[0]))
        self.assertEqual(original.get('/api/session')['mode'], 'code')
        for mode in ['unknown', [], 3]:
            with self.subTest(mode=mode), self.assertRaises(HTTPError) as error:
                original.post('/api/repository', {'path': str(self.repos[0]), 'mode': mode})
            self.assertEqual(error.exception.code, 400)
        with self.assertRaises(HTTPError) as error:
            urlopen(self.url + '/api/session?session=expired', timeout=10)
        self.assertEqual(error.exception.code, 404)

    def test_code_context_edits_are_pending_and_revision_guarded(self):
        client = Client(self.url)
        client.attach(self.repos[0])
        before = (self.repos[0] / 'main.py').read_text()
        region = client.post('/api/source-region', {'path': 'main.py', 'line': 2})
        self.assertEqual(region['mode'], 'code')
        result = client.post('/api/source-edit', region | {'new': region['before'].replace('return 1', 'return 4')})
        self.assertEqual(result['proposal']['counts']['pending'], 1)
        self.assertEqual((self.repos[0] / 'main.py').read_text(), before)
        region = client.post('/api/source-region', {'path': 'settings.toml', 'line': 1, 'proposal': result['proposal']['id'], 'revision': result['proposal']['revision']})
        client.post('/api/source-edit', region | {'entry': result['entry']['id'], 'new': 'enabled = false\n'})
        with self.assertRaises(HTTPError) as error:
            client.post('/api/source-edit', region | {'entry': result['entry']['id'], 'new': 'enabled = true\n'})
        self.assertEqual(error.exception.code, 409)
        self.assertTrue(client.get('/api/queue')['archives'])

    def test_reconciliation_routes_preserve_session_permissions_and_source(self):
        first, second = Client(self.url), Client(self.url)
        first.attach(self.repos[0])
        second.attach(self.repos[1])
        queued, proposal = self.proposal(first)
        before = (self.repos[0] / 'main.py').read_text()
        current = '# Added header.\n' + before
        (self.repos[0] / 'main.py').write_text(current)
        with patch('papre.server.PreviewManager.available', side_effect=AssertionError('Code reconciliation probed TeX')):
            plan = first.post('/api/reconcile', {'entry': queued['id']})
            payload = {'reference': plan['reference'], 'placements': plan['placements'],
                       'bases': {f['path']: f['base_digest'] for f in plan['files']},
                       'results': {f['path']: f['result'] for f in plan['files']}}
            with self.assertRaises(HTTPError) as caught:
                first.post('/api/reconcile', {'entry': queued['id']}, token='bad')
            self.assertEqual(caught.exception.code, 403)
            with self.assertRaises(HTTPError) as caught:
                second.post('/api/reconcile', {'entry': queued['id']})
            self.assertEqual(caught.exception.code, 404)
            with self.assertRaises(HTTPError) as caught:
                second.post('/api/reconcile/save', payload)
            self.assertEqual(caught.exception.code, 404)
            result = first.post('/api/reconcile/save', payload)
            self.assertEqual(result['proposal']['counts']['pending'], 1)
            self.assertEqual((self.repos[0] / 'main.py').read_text(), current)
            self.assertIsNone(first.get('/api/session')['compiler'])
            self.assertEqual(self.server.preview_managers, [])
            self.assertEqual(second.get('/api/queue')['entries'], [])

    @unittest.skipUnless(PreviewManager.available()['latexmk'] and 'pdflatex' in PreviewManager.available()['engines'], 'LaTeX unavailable')
    def test_preview_workers_and_pdf_routes_are_independent_between_repos(self):
        first, second = Client(self.url), Client(self.url)
        first.attach(self.repos[0], mode='latex')
        second.attach(self.repos[1], mode='latex')
        entered, release = threading.Event(), threading.Event()
        original = PreviewManager._compile
        def delayed(manager, job_id):
            if manager.store.repo.root == self.repos[0]:
                entered.set()
                release.wait(timeout=15)
            original(manager, job_id)
        def finish(client, job):
            deadline = time.monotonic() + 35
            while time.monotonic() < deadline:
                job = client.get('/api/previews/' + job['id'])
                if job['status'] != 'running':
                    return job
                time.sleep(.05)
            self.fail('PDF build did not finish')
        with patch.object(PreviewManager, '_compile', delayed):
            try:
                first_job = first.post('/api/previews', {'main': 'main.tex', 'selection': 'working'})
                self.assertTrue(entered.wait(timeout=3))
                second_job = finish(second, second.post('/api/previews', {'main': 'main.tex', 'selection': 'working'}))
                self.assertEqual(second_job['status'], 'succeeded', second_job['log'])
                second.post('/api/previews/cancel', {})
                second.attach(self.repos[1], mode='code')
                self.assertEqual(first.get('/api/previews/' + first_job['id'])['status'], 'running')
            finally:
                release.set()
            first_job = finish(first, first_job)
        self.assertEqual(first_job['status'], 'succeeded', first_job['log'])
        self.assertIn('session=' + first.session['id'], first_job['pdf'])
        with urlopen(self.url + first_job['pdf'], timeout=10) as response:
            self.assertTrue(response.read().startswith(b'%PDF'))
        with self.assertRaises(HTTPError) as error:
            second.get('/api/previews/' + first_job['id'] + '/pdf')
        self.assertEqual(error.exception.code, 409)


if __name__ == '__main__':
    unittest.main()
