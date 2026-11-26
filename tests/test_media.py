"""Whole-file asset review and inspection of inapplicable patches."""
import base64
import json
from pathlib import Path
import struct
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import zlib

from papre.core import (Repository, ReviewError, ReviewStore, content_bytes, git_patch,
                        media_content, run_git, MAX_MEDIA)
from papre.preview import PreviewManager
from papre.queue import PatchQueue
from papre.server import ROOT, ReviewHTTPServer


def png(color=(40, 130, 220)):
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    raw = (b'\0' + bytes(color) * 160) * 100
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 160, 100, 8, 2, 0, 0, 0)) +
            chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b''))


def pdf():
    stream = b'BT /F1 18 Tf 40 150 Td (Asset review fixture) Tj ET\n'
    objects = [b'<< /Type /Catalog /Pages 2 0 R >>', b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
               b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 320 220] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>',
               b'<< /Length ' + str(len(stream)).encode() + b' >>\nstream\n' + stream + b'endstream',
               b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>']
    raw, offsets = b'%PDF-1.4\n', [0]
    for number, obj in enumerate(objects, 1):
        offsets.append(len(raw)); raw += f'{number} 0 obj\n'.encode() + obj + b'\nendobj\n'
    start = len(raw)
    raw += b'xref\n0 6\n0000000000 65535 f \n' + b''.join(f'{offset:010} 00000 n \n'.encode() for offset in offsets[1:])
    return raw + b'trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n' + str(start).encode() + b'\n%%EOF\n'


class MediaTests(unittest.TestCase):
    def setUp(self):
        parent = ROOT / '.runtime/tests'; parent.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=parent)
        self.root = Path(self.temp.name); self.repo = self.root / 'repo'; self.repo.mkdir()
        self.source = '\\documentclass{article}\n\\begin{document}\nOriginal.\n\\end{document}\n'
        (self.repo / 'main.tex').write_text(self.source)
        run_git(self.repo, 'init'); run_git(self.repo, 'add', '.')
        self.index = run_git(self.repo, 'ls-files', '-s').stdout
        self.store = ReviewStore(Repository(self.repo), self.root / 'state', True)
        self.queue = PatchQueue(self.store)
        self.addCleanup(self.temp.cleanup); self.addCleanup(self.store.close)

    def accept(self, proposal):
        return self.store.update(proposal['id'], proposal['revision'], [
            {'id': h['id'], 'decision': 'accepted'} for f in proposal['files'] for h in f['hunks']])

    def test_mixed_source_png_pdf_review_and_selective_apply_undo(self):
        picture, document = media_content('figures/new.png', png()), media_content('report.pdf', pdf())
        patch = git_patch({'main.tex': (self.source, self.source.replace('Original.', 'Updated.')),
                           'figures/new.png': (None, picture), 'report.pdf': (None, document)})
        self.assertIn('GIT binary patch', patch)
        row = self.queue.enqueue(patch, 'Source and assets')
        result = self.queue.open(row['id']); proposal = self.store.get(result['proposal']['id'])
        self.assertEqual([f['path'] for f in proposal['files']], ['main.tex', 'figures/new.png', 'report.pdf'])
        self.assertEqual(proposal['files'][1]['kind'], 'media')
        self.assertEqual(result['proposal']['files'][1]['hunks'][0]['new'], '')
        self.assertFalse((self.repo / 'figures/new.png').exists())
        decisions = [{'id': f['hunks'][0]['id'], 'decision': 'rejected' if f['path'] == 'report.pdf' else 'accepted'} for f in proposal['files']]
        result = self.queue.review(row['id'], proposal['revision'], decisions)
        self.assertEqual(result['entry']['status'], 'processed')
        applied = self.queue.apply(row['id'], result['proposal']['revision'])['proposal']
        self.assertEqual((self.repo / 'figures/new.png').read_bytes(), png())
        self.assertFalse((self.repo / 'report.pdf').exists())
        self.assertEqual(run_git(self.repo, 'ls-files', '-s').stdout, self.index)
        self.queue.apply(row['id'], applied['revision'], undo=True)
        self.assertFalse((self.repo / 'figures/new.png').exists())
        self.assertEqual((self.repo / 'main.tex').read_text(), self.source)

    def test_asset_modification_deletion_stale_baseline_and_safe_undo(self):
        (self.repo / 'old.png').write_bytes(png()); (self.repo / 'old.pdf').write_bytes(pdf())
        before = self.store.repo.read_optional('old.png')
        proposal = self.store.create({'old.png': media_content('old.png', png((50, 180, 80))), 'old.pdf': None}, 'Replace and remove')
        self.assertEqual([f['operation'] for f in proposal['files']], ['modify', 'delete'])
        self.assertEqual([len(f['hunks']) for f in proposal['files']], [1, 1])
        proposal = self.accept(proposal)
        (self.repo / 'old.png').write_bytes(png((200, 30, 30)))
        with self.assertRaises(ReviewError): self.store.apply(proposal['id'], proposal['revision'])
        (self.repo / 'old.png').write_bytes(content_bytes('old.png', before))
        proposal = self.store.apply(proposal['id'], proposal['revision'])
        self.assertFalse((self.repo / 'old.pdf').exists())
        (self.repo / 'old.png').write_bytes(png((230, 200, 20)))
        with self.assertRaises(ReviewError): self.store.undo(proposal['id'], proposal['revision'])
        (self.repo / 'old.png').write_bytes(png((50, 180, 80)))
        self.store.undo(proposal['id'], proposal['revision'])
        self.assertEqual((self.repo / 'old.png').read_bytes(), png())
        self.assertEqual((self.repo / 'old.pdf').read_bytes(), pdf())

    def test_svg_binary_export_and_code_mode_asset_support(self):
        svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="80" height="60"><rect width="80" height="60" fill="green"/></svg>'
        proposal = self.store.import_patch(git_patch({'diagram.svg': (None, media_content('diagram.svg', svg))}), 'SVG')
        proposal = self.accept(proposal); proposal = self.store.apply(proposal['id'], proposal['revision'])
        self.assertEqual((self.repo / 'diagram.svg').read_bytes(), svg)
        self.assertIn('diagram.svg', Repository(self.repo, 'code').files())
        self.assertIn('diagram.svg', self.store.repo.files())

    def test_assets_are_not_text_editable_and_bad_formats_are_rejected(self):
        proposal = self.store.create({'new.png': media_content('new.png', png())}, 'Image')
        with self.assertRaises(ReviewError):
            self.store.update(proposal['id'], 1, [{'id': proposal['files'][0]['hunks'][0]['id'], 'new': 'corrupt'}])
        for content in ['not base64!', None, base64.b64encode(b'not an image').decode()]:
            with self.assertRaises(ReviewError): self.store.create({'bad.png': content}, 'Bad')
        with self.assertRaises(ReviewError): media_content('big.png', b'x' * (MAX_MEDIA + 1))
        binary = git_patch({'new.png': (None, media_content('new.png', png()))})
        generic = self.store.import_patch(binary.replace('new.png', 'new.bin'), 'Generic binary')
        self.assertEqual(generic['files'][0]['kind'], 'binary')
        with self.assertRaisesRegex(ReviewError, 'git diff --binary'):
            self.store.import_patch('diff --git a/new.png b/new.png\nnew file mode 100644\nBinary files /dev/null and b/new.png differ\n', 'Missing payload')
        plan = self.queue.reconcile(entry=self.queue.enqueue(binary, 'Complete file choice')['id'])
        self.assertEqual(plan['files'][0]['kind'], 'media')
        self.assertTrue(plan['files'][0]['incoming_available'])

    def test_binary_delta_and_space_paths_round_trip_with_trailing_whitespace_removed(self):
        import hashlib
        name = 'figures/a plot.png'
        original = png() + b''.join(hashlib.sha256(str(i).encode()).digest() for i in range(4000))
        changed = original[:-20] + bytes([original[-20] ^ 1]) + original[-19:]
        path = self.repo / name; path.parent.mkdir(); path.write_bytes(original)
        patch = git_patch({name: (media_content(name, original), media_content(name, changed))})
        self.assertIn('delta ', patch)
        row = self.queue.enqueue(patch.rstrip(), 'Delta image')
        result = self.queue.open(row['id'])
        self.assertIsNone(result['warning'])
        proposal = self.accept(self.store.get(result['proposal']['id']))
        proposal = self.store.apply(proposal['id'], proposal['revision'])
        self.assertEqual(path.read_bytes(), changed)
        self.store.undo(proposal['id'], proposal['revision'])
        self.assertEqual(path.read_bytes(), original)
        with self.assertRaises(ReviewError):
            git_patch({'../escape.png': (None, media_content('escape.png', png()))})

    def test_interrupted_binary_apply_recovers_without_writing_source(self):
        proposal = self.accept(self.store.create({'new.png': media_content('new.png', png())}, 'Recovery'))
        proposal['recovery_after'] = self.store.render(proposal); proposal['status'] = 'applying'
        self.store._save(proposal, 'fixture')
        (self.repo / 'new.png').write_bytes(png())
        self.store.recover()
        self.assertEqual(self.store.get(proposal['id'])['status'], 'applied')
        self.assertEqual((self.repo / 'new.png').read_bytes(), png())

    def test_inapplicable_patch_inspection_opens_existing_unsupported_text_read_only(self):
        (self.repo / 'notes.md').write_text('Existing notes.\n')
        patch = git_patch({'notes.md': ('Older notes.\n', 'Suggested notes.\n')})
        row = self.queue.enqueue(patch, 'Unsupported target')
        self.assertEqual(self.queue.open(row['id'])['entry']['status'], 'invalid')
        inspection = self.queue.inspect(row['id'])
        self.assertEqual(inspection['text'], patch)
        self.assertEqual(inspection['files'], [{'path': 'notes.md', 'kind': 'text', 'editable': True, 'exists': True, 'operation': 'modify', 'changed_file': False}])
        self.assertEqual(self.store.repo.inspect('notes.md')['text'], 'Existing notes.\n')
        for name in ('../outside.md', '.git/config', 'review_queue/private.patch'):
            with self.assertRaises(ReviewError): self.store.repo.inspect(name)

    def test_malformed_patch_still_exposes_inspection_text(self):
        for text in ('{"edits": null}', '{not json', 'not a diff at all'):
            row = self.queue.enqueue(text, 'Malformed patch')
            self.assertEqual(self.queue.open(row['id'])['entry']['status'], 'invalid')
            inspection = self.queue.inspect(row['id'])
            self.assertEqual(inspection['text'], text)
            self.assertEqual(inspection['files'], [])

    def server(self):
        server = ReviewHTTPServer(('127.0.0.1', 0), self.store, 'main.tex', state_base=self.root / 'states')
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        def close(): server.shutdown(); server.server_close(); thread.join(2)
        self.addCleanup(close)
        return f'http://127.0.0.1:{server.server_port}'

    def test_http_asset_bytes_inspection_and_session_guards(self):
        proposal = self.store.create({'new.png': media_content('new.png', png()), 'new.pdf': media_content('new.pdf', pdf())}, 'Assets')
        url = self.server()
        for name, mime, raw in [('new.png', 'image/png', png()), ('new.pdf', 'application/pdf', pdf())]:
            with urlopen(url + f'/api/proposals/{proposal["id"]}/asset?path={name}&side=after') as response:
                self.assertEqual(response.headers['Content-Type'], mime); self.assertEqual(response.read(), raw)
            with self.assertRaises(HTTPError): urlopen(url + f'/api/proposals/{proposal["id"]}/asset?path={name}&side=before')
        with urlopen(url + f'/api/proposals/{proposal["id"]}') as response:
            public = json.load(response)
        self.assertEqual(public['files'][0]['hunks'][0]['new'], '')
        self.assertNotIn(media_content('new.png', png()), json.dumps(public))
        (self.repo / 'figure.png').write_bytes(png())
        with urlopen(url + '/api/file?path=figure.png') as response: info = json.load(response)
        self.assertEqual(info['kind'], 'media')
        with urlopen(url + info['url']) as response: self.assertEqual(response.read(), png())
        with urlopen(url + '/api/session') as response: session = json.load(response)
        self.assertIn('figure.png', session['files']); self.assertNotIn('figure.png', session['context_files'])
        with self.assertRaises(HTTPError): urlopen(url + info['url'] + '&session=invalid')
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><style>rect{fill:green}</style><rect width="50" height="20"/></svg>'
        (self.repo / 'styled.svg').write_bytes(svg)
        with urlopen(url + '/api/asset?path=styled.svg') as response:
            self.assertEqual(response.read(), svg)
            policies = response.headers.get_all('Content-Security-Policy')
            self.assertEqual(len(policies), 1)
            self.assertIn('sandbox;', policies[0])
            self.assertIn("style-src 'unsafe-inline'", policies[0])

        invalid = self.queue.enqueue(git_patch({'main.tex': ('Missing.\n', 'New.\n')}), 'Cannot apply')
        self.queue.open(invalid['id'])
        with urlopen(url + f'/api/queue/{invalid["id"]}/inspect') as response: inspect = json.load(response)
        self.assertEqual(inspect['files'][0]['path'], 'main.tex')

    @unittest.skipUnless(PreviewManager.available()['latexmk'] and 'pdflatex' in PreviewManager.available()['engines'], 'Local TeX unavailable')
    def test_proposed_images_are_decoded_into_latex_preview_snapshot(self):
        target = self.source.replace('\\begin{document}', '\\usepackage{graphicx}\n\\begin{document}').replace('Original.', '\\includegraphics{new.png}')
        proposal = self.store.create({'main.tex': target, 'new.png': media_content('new.png', png())}, 'Illustrated paper')
        manager = PreviewManager(self.store); self.addCleanup(manager.close)
        job = manager.start('main.tex', 'pdflatex', 'proposed', proposal['id'], proposal['revision'], strict=True)
        deadline = time.monotonic() + 30
        while manager.get(job['id'])['status'] == 'running' and time.monotonic() < deadline: time.sleep(.03)
        job = manager.get(job['id'])
        self.assertEqual(job['status'], 'succeeded', job['log'])
        self.assertEqual((manager.root / job['id'] / 'source/new.png').read_bytes(), png())
        self.assertFalse((self.repo / 'new.png').exists())
