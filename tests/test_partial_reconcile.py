"""Resolve individual files in mixed patches without discarding valid changes."""
import base64
import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

from papre.core import Repository, ReviewError, ReviewStore, git_patch, media_content, run_git
from papre.queue import PatchQueue
from papre.server import ROOT, ReviewHTTPServer
from test_media import png, pdf


class PartialReconcileTests(unittest.TestCase):
    def setUp(self):
        parent = ROOT / '.runtime/tests'; parent.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=parent); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name); self.repo = self.root / 'repo'; self.repo.mkdir()
        self.source = 'one\ntwo\nthree\n'
        (self.repo / 'main.py').write_text(self.source)
        run_git(self.repo, 'init'); run_git(self.repo, 'add', '.')
        self.index = run_git(self.repo, 'ls-files', '-s').stdout
        self.store = ReviewStore(Repository(self.repo, 'code'), self.root / 'state', True)
        self.addCleanup(self.store.close); self.queue = PatchQueue(self.store)

    def prepare(self, changes, binary_paths=None):
        changes = {'main.py': (self.source, self.source.replace('two', 'TWO')), **changes}
        patch = git_patch(changes, binary_paths=binary_paths)
        entry = self.queue.enqueue(patch, 'Mixed patch')
        self.queue.open(entry['id'])
        return self.queue.reconcile(entry=entry['id']), patch

    def save(self, plan, choices=None, results=None):
        return self.queue.save_reconciliation(plan['reference'],
            {f['path']: f['base_digest'] for f in plan['files']},
            {f['path']: f['result'] if f['result_exists'] else None for f in plan['files']} | (results or {}),
            plan['placements'], choices)

    def unchanged(self):
        self.assertEqual((self.repo / 'main.py').read_text(), self.source)
        self.assertEqual(run_git(self.repo, 'ls-files', '-s').stdout, self.index)

    def test_keep_conflicting_image_retains_text_and_other_new_files(self):
        (self.repo / 'existing.png').write_bytes(png())
        incoming = media_content('existing.png', png((0, 200, 0)))
        plan, original = self.prepare({'existing.png': (None, incoming), 'new.json': (None, '{"ok":true}\n'),
                                       'new.pdf': (None, media_content('new.pdf', pdf()))})
        image = next(f for f in plan['files'] if f['path'] == 'existing.png')
        self.assertIsNone(image['resolution']); self.assertTrue(image['incoming_available'])
        self.assertNotIn(incoming, json.dumps(plan)); self.assertEqual(image['current'], '')
        with self.assertRaisesRegex(ReviewError, 'Choose how'):
            self.save(plan)
        result = self.save(plan, {'existing.png': 'current'})
        self.assertEqual({f['path'] for f in result['proposal']['files']}, {'main.py', 'new.json', 'new.pdf'})
        self.assertTrue(all(h['decision'] == 'pending' for f in result['proposal']['files'] for h in f['hunks']))
        self.assertIn(original, [p.read_text() for p in (self.queue.root / 'superseded').glob('*.patch')])
        self.unchanged(); self.assertEqual((self.repo / 'existing.png').read_bytes(), png())
        self.assertFalse((self.repo / 'new.json').exists())

    def test_use_incoming_image_rebases_replacement_and_apply_undo(self):
        current, incoming = png(), png((0, 200, 0))
        (self.repo / 'existing.png').write_bytes(current)
        plan, _ = self.prepare({'existing.png': (None, media_content('existing.png', incoming))})
        result = self.save(plan, {'existing.png': 'incoming'}, {'existing.png': 'untrusted client blob'})
        proposal = self.store.get(result['proposal']['id'])
        image = next(f for f in proposal['files'] if f['path'] == 'existing.png')
        self.assertEqual(image['operation'], 'modify'); self.unchanged()
        proposal = self.store.update(proposal['id'], proposal['revision'],
            [{'id': h['id'], 'decision': 'accepted'} for f in proposal['files'] for h in f['hunks']])
        proposal = self.store.apply(proposal['id'], proposal['revision'])
        self.assertEqual((self.repo / 'existing.png').read_bytes(), incoming)
        self.store.undo(proposal['id'], proposal['revision'])
        self.assertEqual((self.repo / 'existing.png').read_bytes(), current); self.unchanged()

    def test_identical_asset_is_omitted_without_blocking_other_changes(self):
        (self.repo / 'same.pdf').write_bytes(pdf())
        plan, _ = self.prepare({'same.pdf': (None, media_content('same.pdf', pdf()))})
        self.assertEqual(next(f for f in plan['files'] if f['path'] == 'same.pdf')['resolution'], 'current')
        result = self.save(plan)
        self.assertEqual([f['path'] for f in result['proposal']['files']], ['main.py'])

    def test_changed_binary_deletion_needs_choice_and_can_remove_current(self):
        raw = b'changed\0binary'; (self.repo / 'remove.bin').write_bytes(raw)
        old = base64.b64encode(b'old\0binary').decode()
        plan, _ = self.prepare({'remove.bin': (old, None)}, {'remove.bin'})
        file = next(f for f in plan['files'] if f['path'] == 'remove.bin')
        self.assertIsNone(file['resolution']); self.assertTrue(file['incoming_available']); self.assertFalse(file['incoming_exists'])
        result = self.save(plan, {'remove.bin': 'incoming'})
        deleted = next(f for f in self.store.get(result['proposal']['id'])['files'] if f['path'] == 'remove.bin')
        self.assertEqual(deleted['operation'], 'delete'); self.assertEqual(deleted['before'], base64.b64encode(raw).decode())
        self.assertEqual((self.repo / 'remove.bin').read_bytes(), raw)

    def test_unavailable_binary_update_and_missing_text_can_be_kept(self):
        (self.repo / 'opaque.bin').write_bytes(b'current\0binary')
        b64 = lambda data: base64.b64encode(data).decode()
        plan, _ = self.prepare({'opaque.bin': (b64(b'old\0binary'), b64(b'new\0binary')),
                                'missing.py': ('old\n', 'new\n')}, {'opaque.bin'})
        binary = next(f for f in plan['files'] if f['path'] == 'opaque.bin')
        missing = next(f for f in plan['files'] if f['path'] == 'missing.py')
        self.assertFalse(binary['incoming_available']); self.assertTrue(missing['blocked'])
        result = self.save(plan, {'opaque.bin': 'current', 'missing.py': 'current'})
        self.assertEqual([f['path'] for f in result['proposal']['files']], ['main.py']); self.unchanged()

    def test_whole_text_file_can_be_omitted_but_other_hunks_need_confirmation(self):
        (self.repo / 'other.py').write_text('different\n')
        plan, _ = self.prepare({'other.py': ('stale\n', 'incoming\n')})
        with self.assertRaisesRegex(ReviewError, 'Confirm the target'):
            self.save(plan)
        result = self.save(plan, {'other.py': 'current'})
        self.assertEqual([f['path'] for f in result['proposal']['files']], ['main.py'])
        self.assertEqual((self.repo / 'other.py').read_text(), 'different\n')

    def test_archived_saved_binary_baseline_preserves_archive_and_pending_choices(self):
        before, incoming, current = png(), png((0, 200, 0)), png((200, 0, 0))
        (self.repo / 'existing.png').write_bytes(before)
        plan, _ = self.prepare({'existing.png': (media_content('existing.png', before), media_content('existing.png', incoming))})
        archive = self.queue.archive(plan['reference']['entry'])
        archived = self.queue.text(archive['path'])
        (self.repo / 'existing.png').write_bytes(current)
        plan = self.queue.reconcile(path=archive['path'])
        file = next(f for f in plan['files'] if f['path'] == 'existing.png')
        self.assertIsNone(file['resolution']); self.assertTrue(file['incoming_available'])
        result = self.save(plan, {'existing.png': 'incoming'})
        self.assertEqual(self.queue.text(archive['path']), archived)
        self.assertNotEqual(result['entry']['path'], archive['path'])
        proposed = self.store.render(self.store.get(result['proposal']['id']), 'all')
        self.assertEqual(proposed['existing.png'], media_content('existing.png', incoming))
        self.assertEqual((self.repo / 'existing.png').read_bytes(), current)
        self.unchanged()

    def test_kept_files_remain_guarded_and_all_kept_does_not_replace_patch(self):
        (self.repo / 'existing.png').write_bytes(png())
        plan, original = self.prepare({'existing.png': (None, media_content('existing.png', png((0, 200, 0))))})
        with self.assertRaisesRegex(ReviewError, 'No changes remain'):
            self.save(plan, {f['path']: 'current' for f in plan['files']})
        self.assertEqual(self.queue.text(plan['reference']['path']), original)
        (self.repo / 'existing.png').write_bytes(png((200, 0, 0)))
        with self.assertRaisesRegex(ReviewError, 'Source changed'):
            self.save(plan, {'existing.png': 'current'})
        self.unchanged()

    def test_asset_api_serves_individual_sides_and_guards_hash_source_and_session(self):
        (self.repo / 'existing.png').write_bytes(png())
        incoming = png((0, 200, 0))
        plan, _ = self.prepare({'existing.png': (None, media_content('existing.png', incoming))})
        server = ReviewHTTPServer(('127.0.0.1', 0), self.store, state_base=self.root / 'states', mode='code')
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        self.addCleanup(server.server_close); self.addCleanup(server.shutdown)
        file = next(f for f in plan['files'] if f['path'] == 'existing.png')
        prefix = f'http://127.0.0.1:{server.server_port}/api/reconcile/asset?'
        params = {'reference': json.dumps(plan['reference']), 'path': 'existing.png', 'base': file['base_digest']}
        for side, raw in [('current', png()), ('incoming', incoming)]:
            with urlopen(prefix + urlencode(params | {'side': side})) as response:
                self.assertEqual(response.headers['Content-Type'], 'image/png'); self.assertEqual(response.read(), raw)
        for change in [{'session': 'unknown'}, {'base': 'stale'}, {'path': '../escape'}]:
            with self.assertRaises(HTTPError): urlopen(prefix + urlencode(params | {'side': 'incoming'} | change))
        changed = plan['reference'] | {'hash': 'stale'}
        with self.assertRaises(HTTPError): urlopen(prefix + urlencode(params | {'side': 'incoming', 'reference': json.dumps(changed)}))
        (self.repo / 'existing.png').write_bytes(png((200, 0, 0)))
        with self.assertRaises(HTTPError): urlopen(prefix + urlencode(params | {'side': 'incoming'}))


if __name__ == '__main__':
    unittest.main()
