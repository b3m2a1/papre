import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from papre.core import Repository, ReviewError, ReviewStore, git_patch, run_git
from papre.queue import PatchQueue
from papre.server import ROOT


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        parent = ROOT / '.runtime/tests'
        parent.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=parent)
        self.root = Path(self.temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.before = 'one\ntwo\nthree\nfour\nfive\nsix\nseven\neight\nnine\nten\n'
        (self.repo / 'main.tex').write_text(self.before)
        run_git(self.repo, 'init')
        run_git(self.repo, 'add', '.')
        self.index = run_git(self.repo, 'ls-files', '-s').stdout
        self.store = ReviewStore(Repository(self.repo), self.root / 'state', False)
        self.queue = PatchQueue(self.store)

    def tearDown(self):
        self.assertEqual(run_git(self.repo, 'ls-files', '-s').stdout, self.index)
        self.store.close()
        self.temp.cleanup()

    def queued(self, after=None):
        return self.queue.enqueue(git_patch({'main.tex': (self.before, after or self.before.replace('two\n', 'TWO\n'))}), 'Example')

    def save(self, plan, text=None):
        return self.queue.save_reconciliation(plan['reference'], {f['path']: f['base_digest'] for f in plan['files']},
            {f['path']: f['result'] if text is None else text for f in plan['files']}, plan['placements'])

    def test_offset_only_match_preserves_source_and_old_patch(self):
        queued = self.queued()
        original = self.queue.text(queued['path'])
        current = 'Inserted header.\n' + self.before
        (self.repo / 'main.tex').write_text(current)
        plan = self.queue.reconcile(queued['id'])
        file = plan['files'][0]
        self.assertEqual(file['conflicts'], 0)
        self.assertEqual(file['result'], current.replace('two\n', 'TWO\n'))
        self.assertEqual(file['hunks'][0]['start'], 1)
        result = self.save(plan)
        self.assertEqual(result['proposal']['counts']['pending'], 1)
        self.assertEqual((self.repo / 'main.tex').read_text(), current)
        self.assertIn(original, [p.read_text() for p in (self.queue.root / 'superseded').glob('*.patch')])
        self.assertEqual(self.queue.open(queued['id'])['proposal']['id'], result['proposal']['id'])
        hunk = result['proposal']['files'][0]['hunks'][0]
        rejected = self.queue.review(queued['id'], result['proposal']['revision'], [{'id': hunk['id'], 'decision': 'rejected'}])
        self.assertEqual(rejected['proposal']['counts']['rejected'], 1)

    def test_saved_baseline_three_way_merge_retains_unrelated_changes(self):
        queued = self.queued()
        previous = self.queue.open(queued['id'])['proposal']
        current = 'Preface.\n' + self.before.replace('ten\n', 'TEN outside patch\n')
        (self.repo / 'main.tex').write_text(current)
        self.assertTrue(self.queue.open(queued['id'])['warning'])
        plan = self.queue.reconcile(queued['id'])
        self.assertEqual(plan['files'][0]['hunks'], [])
        self.assertEqual(plan['files'][0]['result'], current.replace('two\n', 'TWO\n'))
        result = self.save(plan)
        self.assertEqual(self.store.get(previous['id'])['status'], 'superseded')
        self.assertNotEqual(previous['id'], result['proposal']['id'])
        self.assertEqual(self.queue.get(queued['id'])['proposal'], result['proposal']['id'])

    def test_conflicts_need_resolution_and_custom_result_stays_pending(self):
        queued = self.queued()
        self.queue.open(queued['id'])
        current = self.before.replace('two\n', 'My current text\n')
        (self.repo / 'main.tex').write_text(current)
        plan = self.queue.reconcile(queued['id'])
        self.assertEqual(plan['files'][0]['conflicts'], 1)
        with self.assertRaisesRegex(ReviewError, 'Resolve every'):
            self.save(plan)
        result = self.save(plan, current.replace('My current text\n', 'My resolved update\n'))
        self.assertEqual(result['proposal']['counts']['pending'], 1)
        self.assertEqual((self.repo / 'main.tex').read_text(), current)

    def test_ambiguous_context_requires_explicit_occurrence(self):
        current = 'anchor\nold\ntrail\nseparator\nanchor\nold\ntrail\n'
        (self.repo / 'main.tex').write_text(current)
        patch = '--- a/main.tex\n+++ b/main.tex\n@@ -1,3 +1,3 @@\n anchor\n-old\n+new\n trail\n'
        queued = self.queue.enqueue(patch, 'Ambiguous')
        plan = self.queue.reconcile(queued['id'])
        hint = plan['files'][0]['hunks'][0]
        self.assertEqual(hint['candidates'], [1, 5])
        self.assertFalse(hint['confirmed'])
        with self.assertRaisesRegex(ReviewError, 'Confirm the target'):
            self.save(plan, current.replace('old', 'new', 1))
        plan = self.queue.reconcile(queued['id'], placements={'h0': {'start': 4, 'end': 7}})
        self.assertEqual(plan['files'][0]['result'], 'anchor\nold\ntrail\nseparator\nanchor\nnew\ntrail\n')
        self.save(plan)

    def test_missing_context_can_be_confirmed_then_resolved(self):
        queued = self.queued()
        current = self.before.replace('two\n', 'Different text\n')
        (self.repo / 'main.tex').write_text(current)
        plan = self.queue.reconcile(queued['id'])
        hint = plan['files'][0]['hunks'][0]
        self.assertFalse(hint['confirmed'])
        plan = self.queue.reconcile(queued['id'], placements={'h0': {'start': hint['start'], 'end': hint['end']}})
        self.assertTrue(plan['files'][0]['hunks'][0]['confirmed'])
        self.assertEqual(plan['files'][0]['conflicts'], 1)
        self.save(plan, current.replace('Different text\n', 'Reconciled text\n'))

    def test_superseded_file_is_retained_and_new_review_is_queued(self):
        queued = self.queued()
        archive = self.queue.archive(queued['id'])
        original = self.queue.text(archive['path'])
        plan = self.queue.reconcile(path=archive['path'])
        result = self.save(plan)
        self.assertNotEqual(result['entry']['id'], queued['id'])
        self.assertNotIn('/', result['entry']['path'])
        self.assertEqual(self.queue.text(archive['path']), original)
        self.assertEqual(result['proposal']['counts']['pending'], 1)

    def test_archived_known_review_still_uses_the_saved_baseline(self):
        queued = self.queued()
        self.queue.open(queued['id'])
        archive = self.queue.archive(queued['id'])
        current = 'New header.\n' + self.before
        (self.repo / 'main.tex').write_text(current)
        plan = self.queue.reconcile(path=archive['path'])
        self.assertEqual(plan['reference']['entry'], queued['id'])
        self.assertEqual(plan['files'][0]['hunks'], [])
        self.assertEqual(plan['files'][0]['result'], current.replace('two\n', 'TWO\n'))
        self.save(plan)

    def test_source_change_between_preparation_and_proposal_creation_is_refused(self):
        queued = self.queued()
        plan = self.queue.reconcile(queued['id'])
        original = self.store.create
        def changed(*args, **kwargs):
            (self.repo / 'main.tex').write_text(self.before + 'Concurrent edit.\n')
            return original(*args, **kwargs)
        with patch.object(self.store, 'create', side_effect=changed), self.assertRaisesRegex(ReviewError, 'changed during'):
            self.save(plan)
        self.assertEqual(self.queue.text(queued['path']), git_patch({'main.tex': (self.before, self.before.replace('two\n', 'TWO\n'))}))

    def test_changed_source_patch_and_review_are_guarded(self):
        queued = self.queued()
        previous = self.queue.open(queued['id'])['proposal']
        plan = self.queue.reconcile(queued['id'])
        (self.repo / 'main.tex').write_text(self.before + 'Changed while resolving.\n')
        with self.assertRaisesRegex(ReviewError, 'Source changed'):
            self.save(plan)
        (self.repo / 'main.tex').write_text(self.before)
        hunk = previous['files'][0]['hunks'][0]
        self.queue.review(queued['id'], previous['revision'], [{'id': hunk['id'], 'decision': 'accepted'}])
        with self.assertRaises(ReviewError):
            self.save(plan)
        archived = self.queue.archive(queued['id'])
        plan = self.queue.reconcile(path=archived['path'])
        (self.queue.root / archived['path']).write_text('External replacement.\n')
        with self.assertRaises(ReviewError):
            self.save(plan)

    def test_json_partial_text_anchors_and_newline_preservation(self):
        queued = self.queue.enqueue(json.dumps({'edits': [{'path': 'main.tex', 'search': 'two', 'replace': 'TWO'}]}), 'JSON')
        plan = self.queue.reconcile(queued['id'])
        self.assertEqual(plan['files'][0]['result'], self.before.replace('two', 'TWO'))
        self.save(plan)

    def test_paths_file_set_and_ranges_remain_guarded(self):
        queued = self.queued()
        plan = self.queue.reconcile(queued['id'])
        with self.assertRaisesRegex(ReviewError, 'Resolve only'):
            self.queue.save_reconciliation(plan['reference'], {'../outside': 'x'}, {'../outside': 'text'})
        for path in ['main.tex', 'superseded/../../main.tex', 'superseded/.hidden.patch']:
            with self.subTest(path=path), self.assertRaises(ReviewError):
                self.queue.reconcile(path=path)
        for selection in [{'start': True, 'end': 2}, {'start': -1, 'end': 3}, {'start': 0, 'end': 999}]:
            with self.subTest(selection=selection), self.assertRaises(ReviewError):
                self.queue.reconcile(queued['id'], placements={'h0': selection})


if __name__ == '__main__':
    unittest.main()
