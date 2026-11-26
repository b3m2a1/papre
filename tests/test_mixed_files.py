"""Mixed paper/code/data reviews and standalone complete-file inspection."""
import base64
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

from papre.core import Repository, ReviewStore, ReviewError, content_bytes, git_patch, run_git
from papre.preview import PreviewManager
from papre.queue import PatchQueue
from papre.server import ROOT, ReviewHTTPServer


class MixedFileTests(unittest.TestCase):
    def setUp(self):
        parent = ROOT / '.runtime/tests'; parent.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=parent)
        self.root = Path(self.temp.name); self.repo = self.root / 'repo'; self.repo.mkdir()
        self.tex = '\\documentclass{article}\n\\begin{document}\nOriginal prose.\n\\end{document}\n'
        (self.repo / 'SI.tex').write_text(self.tex)
        (self.repo / 'helper.py').write_text('value = 1\n')
        (self.repo / 'old.md').write_text('Old complete file.\n')
        run_git(self.repo, 'init'); run_git(self.repo, 'add', '.')
        self.index = run_git(self.repo, 'ls-files', '-s').stdout
        self.store = ReviewStore(Repository(self.repo), self.root / 'state', True)
        self.queue = PatchQueue(self.store)
        self.addCleanup(self.temp.cleanup); self.addCleanup(self.store.close)
        self.data = '{"description": "New file from the patch", "values": [1, 2, 3]}\n'
        self.raw = b'\0\xffarbitrary data format\0'
        self.encoded = base64.b64encode(self.raw).decode('ascii')

    def patch(self, stale=False):
        return git_patch({'SI.tex': (self.tex if not stale else self.tex.replace('Original', 'Outdated'), self.tex.replace('Original', 'Updated')),
                          'helper.py': ('value = 1\n', 'value = 2\n'),
                          'data/new.json': (None, self.data), 'old.md': ('Old complete file.\n', None),
                          'data/new.bin': (None, self.encoded)}, binary_paths={'data/new.bin'})

    def test_latex_mode_reviews_all_text_types_and_whole_binary_files(self):
        row = self.queue.enqueue(self.patch(), 'Mixed paper changes')
        result = self.queue.open(row['id']); self.assertIsNone(result['warning'])
        files = result['proposal']['files']
        self.assertEqual([f.get('operation') for f in files], ['modify', 'modify', 'create', 'delete', 'create'])
        self.assertEqual([f.get('mode') for f in files[:4]], ['latex', 'code', 'code', 'code'])
        self.assertEqual(files[-1]['kind'], 'binary'); self.assertEqual(files[-1]['hunks'][0]['new'], '')
        decisions = [{'id': f['hunks'][0]['id'], 'decision': 'rejected' if f['path'] == 'helper.py' else 'accepted'} for f in files]
        result = self.queue.review(row['id'], result['proposal']['revision'], decisions)
        result = self.queue.apply(row['id'], result['proposal']['revision'])
        self.assertEqual((self.repo / 'data/new.json').read_text(), self.data)
        self.assertEqual((self.repo / 'data/new.bin').read_bytes(), self.raw)
        self.assertEqual((self.repo / 'helper.py').read_text(), 'value = 1\n')
        self.assertFalse((self.repo / 'old.md').exists())
        self.assertEqual(run_git(self.repo, 'ls-files', '-s').stdout, self.index)
        self.queue.apply(row['id'], result['proposal']['revision'], undo=True)
        self.assertEqual((self.repo / 'SI.tex').read_text(), self.tex)
        self.assertFalse((self.repo / 'data/new.json').exists())
        self.assertFalse((self.repo / 'data/new.bin').exists())
        self.assertEqual((self.repo / 'old.md').read_text(), 'Old complete file.\n')

    def test_created_and_deleted_content_can_be_inspected_despite_stale_other_hunks(self):
        row = self.queue.enqueue(self.patch(stale=True), 'Stale manuscript')
        (self.repo / 'old.md').unlink()
        self.assertEqual(self.queue.open(row['id'])['entry']['status'], 'invalid')
        inspection = self.queue.inspect(row['id'])
        added = next(f for f in inspection['files'] if f['path'] == 'data/new.json')
        self.assertEqual(added['operation'], 'create'); self.assertTrue(added['changed_file']); self.assertFalse(added['exists'])
        created = self.queue.changed_file(row['id'], 'data/new.json', inspection['hash'])
        deleted = self.queue.changed_file(row['id'], 'old.md', inspection['hash'])
        binary = self.queue.changed_file(row['id'], 'data/new.bin', inspection['hash'])
        self.assertEqual(created['content'], self.data); self.assertFalse(created['editable'])
        self.assertEqual(deleted['content'], 'Old complete file.\n')
        self.assertEqual(content_bytes(binary['path'], binary['content'], binary=True), self.raw)
        self.assertFalse((self.repo / 'data').exists()); self.assertFalse((self.repo / 'old.md').exists())
        self.assertEqual((self.repo / 'SI.tex').read_text(), self.tex)
        self.assertEqual(run_git(self.repo, 'ls-files', '-s').stdout, self.index)
        with self.assertRaises(ReviewError): self.queue.changed_file(row['id'], 'SI.tex', inspection['hash'])

    def test_unknown_binary_modification_keeps_baseline_and_recovery(self):
        path = self.repo / 'opaque.dat'; path.write_bytes(self.raw)
        after = base64.b64encode(self.raw + b'changed').decode()
        proposal = self.store.import_patch(git_patch({'opaque.dat': (self.encoded, after)}, binary_paths={'opaque.dat'}), 'Binary update')
        hunk = proposal['files'][0]['hunks'][0]
        with self.assertRaises(ReviewError): self.store.update(proposal['id'], 1, [{'id': hunk['id'], 'new': 'edited'}])
        proposal = self.store.update(proposal['id'], 1, [{'id': hunk['id'], 'decision': 'accepted'}])
        proposal = self.store.apply(proposal['id'], proposal['revision'])
        path.write_bytes(self.raw + b'newer user change')
        with self.assertRaises(ReviewError): self.store.undo(proposal['id'], proposal['revision'])
        path.write_bytes(self.raw + b'changed')
        self.store.undo(proposal['id'], proposal['revision'])
        self.assertEqual(path.read_bytes(), self.raw)

    def test_empty_and_glob_named_files_are_reconstructed_independently(self):
        name = 'data/[draft]*?.json'
        if __import__('sys').platform == 'win32': self.skipTest('Filename uses POSIX-only characters')
        patch = git_patch({name: (None, self.data), 'data/empty.txt': (None, ''), 'old.md': ('Old complete file.\n', None)})
        row = self.queue.enqueue(patch, 'Complete files'); info = self.queue.inspect(row['id'])
        self.assertEqual(self.queue.changed_file(row['id'], name, info['hash'])['content'], self.data)
        self.assertEqual(self.queue.changed_file(row['id'], 'data/empty.txt', info['hash'])['content'], '')
        self.assertEqual(self.queue.changed_file(row['id'], 'old.md', info['hash'])['content'], 'Old complete file.\n')
        with self.assertRaises(ReviewError): self.queue.changed_file(row['id'], '../outside.json', info['hash'])
        (self.repo / 'review_queue' / row['path']).write_text(patch + '\n')
        with self.assertRaises(ReviewError): self.queue.changed_file(row['id'], name, info['hash'])
        self.queue.scan()
        with self.assertRaises(ReviewError): self.queue.changed_file(row['id'], name, info['hash'])

    def test_binary_change_before_text_deletion_keeps_the_last_hunk_intact(self):
        patch = git_patch({'new.bin': (None, self.encoded), 'old.md': ('Old complete file.\n', None)}, binary_paths={'new.bin'})
        row = self.queue.enqueue(patch, 'Binary then text deletion')
        result = self.queue.open(row['id'])
        self.assertIsNone(result['warning'])
        self.assertEqual(result['proposal']['counts']['total'], 2)
        inspection = self.queue.inspect(row['id'])
        self.assertEqual([f['path'] for f in inspection['files']], ['new.bin', 'old.md'])
        self.assertEqual(self.queue.changed_file(row['id'], 'old.md', inspection['hash'])['content'], 'Old complete file.\n')

    def test_text_context_uses_file_language_and_does_not_execute_new_code(self):
        region = self.store.source_region('helper.py', 1)
        self.assertEqual(region['mode'], 'code')
        self.assertEqual(self.store.repo.inspect('SI.tex')['mode'], 'latex')
        (self.repo / 'notes.csv').write_text('x,y\n1,2\n')
        self.assertIn('notes.csv', self.store.repo.files())
        self.assertEqual(self.store.repo.inspect('notes.csv')['mode'], 'code')
        with self.assertRaises(ReviewError): self.store.repo.path('.git/config')

    def test_http_new_file_preview_and_generic_binary_download_are_guarded(self):
        row = self.queue.enqueue(self.patch(stale=True), 'Stale patch')
        self.queue.open(row['id'])
        server = ReviewHTTPServer(('127.0.0.1', 0), self.store, 'SI.tex', state_base=self.root / 'states')
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        def close(): server.shutdown(); server.server_close(); thread.join(2)
        self.addCleanup(close)
        url = f'http://127.0.0.1:{server.server_port}'
        with urlopen(url + f'/api/queue/{row["id"]}/inspect') as response: inspect = json.load(response)
        query = urlencode({'path': 'data/new.json', 'hash': inspect['hash']})
        with urlopen(url + f'/api/queue/{row["id"]}/file?' + query) as response: info = json.load(response)
        self.assertEqual(info['text'], self.data); self.assertFalse(info['editable'])
        query = urlencode({'path': 'data/new.bin', 'hash': inspect['hash']})
        with urlopen(url + f'/api/queue/{row["id"]}/file?' + query) as response: info = json.load(response)
        with urlopen(url + info['url']) as response:
            self.assertEqual(response.read(), self.raw)
            self.assertEqual(response.headers['Content-Type'], 'application/octet-stream')
            self.assertIn('attachment;', response.headers['Content-Disposition'])
        with self.assertRaises(HTTPError): urlopen(url + f'/api/queue/{row["id"]}/file?path=data/new.json&hash=stale')

    @unittest.skipUnless(PreviewManager.available()['latexmk'] and 'pdflatex' in PreviewManager.available()['engines'], 'Local TeX unavailable')
    def test_json_and_unknown_binary_reach_proposed_latex_snapshot_as_real_bytes(self):
        result = self.queue.open(self.queue.enqueue(self.patch(), 'Mixed compile')['id'])
        proposal = result['proposal']; manager = PreviewManager(self.store); self.addCleanup(manager.close)
        job = manager.start('SI.tex', 'pdflatex', 'proposed', proposal['id'], proposal['revision'], strict=True)
        deadline = time.monotonic() + 30
        while manager.get(job['id'])['status'] == 'running' and time.monotonic() < deadline: time.sleep(.03)
        job = manager.get(job['id']); self.assertEqual(job['status'], 'succeeded', job['log'])
        snapshot = manager.root / job['id'] / 'source'
        self.assertEqual((snapshot / 'data/new.json').read_text(), self.data)
        self.assertEqual((snapshot / 'data/new.bin').read_bytes(), self.raw)
        self.assertFalse((snapshot / 'old.md').exists())
