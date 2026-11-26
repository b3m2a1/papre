"""Creation/deletion review uses the normal proposal, queue, preview and recovery flow."""
from pathlib import Path
import tempfile
import time
import unittest

from papre.annotations import review_annotations
from papre.core import Repository, ReviewError, ReviewStore, git_patch, run_git
from papre.preview import PreviewManager
from papre.queue import PatchQueue
from papre.server import ROOT


class FileOperationTests(unittest.TestCase):
    def setUp(self):
        parent = ROOT / '.runtime/tests'
        parent.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=parent)
        self.root = Path(self.temp.name)
        self.repo_path = self.root / 'repo'
        self.repo_path.mkdir()
        self.before = 'Existing file.\nSecond line.\n'
        (self.repo_path / 'old.tex').write_text(self.before)
        run_git(self.repo_path, 'init')
        run_git(self.repo_path, 'add', '.')
        self.index = run_git(self.repo_path, 'ls-files', '-s').stdout
        self.store = ReviewStore(Repository(self.repo_path), self.root / 'state', True)
        self.queue = PatchQueue(self.store)

    def tearDown(self):
        self.assertEqual(run_git(self.repo_path, 'ls-files', '-s').stdout, self.index)
        self.store.close()
        self.temp.cleanup()

    def imported(self, changes, modes=None):
        return self.store.import_patch(git_patch(changes, modes), 'File operations')

    def decide(self, proposal, decisions=None):
        return self.store.update(proposal['id'], proposal['revision'], decisions or [
            {'id': hunk['id'], 'decision': 'accepted'} for file in proposal['files'] for hunk in file['hunks']])

    def test_mixed_modify_create_delete_selectively_apply_and_undo(self):
        (self.repo_path / 'modified.tex').write_text('Before.\n')
        proposal = self.imported({'new/section.tex': (None, 'New content.\n'), 'old.tex': (self.before, None), 'modified.tex': ('Before.\n', 'After.\n')})
        self.assertFalse((self.repo_path / 'new/section.tex').exists())
        self.assertEqual((self.repo_path / 'old.tex').read_text(), self.before)
        self.assertEqual([f['operation'] for f in proposal['files']], ['create', 'delete', 'modify'])
        proposal = self.decide(proposal)
        exported = self.store.patch(proposal)
        self.assertIn('--- /dev/null', exported)
        self.assertIn('+++ /dev/null', exported)
        self.assertEqual(run_git(self.repo_path, 'apply', '--check', '-', patch=exported).returncode, 0)
        proposal = self.store.apply(proposal['id'], proposal['revision'])
        self.assertEqual((self.repo_path / 'new/section.tex').read_text(), 'New content.\n')
        self.assertFalse((self.repo_path / 'old.tex').exists())
        self.assertEqual((self.repo_path / 'modified.tex').read_text(), 'After.\n')
        proposal = self.store.undo(proposal['id'], proposal['revision'])
        self.assertEqual(proposal['status'], 'undone')
        self.assertFalse((self.repo_path / 'new/section.tex').exists())
        self.assertEqual((self.repo_path / 'old.tex').read_text(), self.before)
        self.assertEqual((self.repo_path / 'modified.tex').read_text(), 'Before.\n')

    def test_rejected_creation_and_deletion_preserve_existence(self):
        proposal = self.imported({'new.tex': (None, 'New.\n'), 'old.tex': (self.before, None)})
        proposal = self.decide(proposal, [{'id': h['id'], 'decision': 'rejected'} for f in proposal['files'] for h in f['hunks']])
        self.assertEqual(self.store.patch(proposal), '')
        self.assertIsNone(self.store.render(proposal)['new.tex'])
        self.assertEqual(self.store.render(proposal)['old.tex'], self.before)
        self.assertFalse((self.repo_path / 'new.tex').exists())

    def test_empty_file_creation_and_empty_file_deletion(self):
        (self.repo_path / 'empty.tex').write_text('')
        proposal = self.imported({'newempty.tex': (None, ''), 'empty.tex': ('', None)})
        self.assertEqual(self.store.counts(proposal)['pending'], 2)
        proposal = self.decide(proposal)
        proposal = self.store.apply(proposal['id'], proposal['revision'])
        self.assertTrue((self.repo_path / 'newempty.tex').is_file())
        self.assertEqual((self.repo_path / 'newempty.tex').read_text(), '')
        self.assertFalse((self.repo_path / 'empty.tex').exists())
        self.store.undo(proposal['id'], proposal['revision'])
        self.assertFalse((self.repo_path / 'newempty.tex').exists())
        self.assertTrue((self.repo_path / 'empty.tex').is_file())

    def test_creation_can_be_edited_to_empty_then_rejected(self):
        queued = self.queue.enqueue(git_patch({'new.tex': (None, 'New content.\n')}), 'New file')
        proposal = self.queue.open(queued['id'])['proposal']
        hunk = proposal['files'][0]['hunks'][0]
        result = self.queue.review(queued['id'], proposal['revision'], [{'id': hunk['id'], 'new': '', 'decision': 'pending'}])
        self.assertEqual(self.store.render(result['proposal'], 'all')['new.tex'], '')
        self.assertIn('new file mode', self.queue.text(self.queue.get(queued['id'])['path']))
        self.assertTrue(list((self.queue.root / 'superseded').glob('*.patch')))
        result = self.queue.review(queued['id'], result['proposal']['revision'], [{'id': hunk['id'], 'decision': 'rejected'}])
        self.assertEqual(self.queue.text(result['entry']['path']), '')
        self.assertFalse((self.repo_path / 'new.tex').exists())

    def test_deletion_cannot_be_turned_into_an_unreviewed_partial_edit(self):
        proposal = self.imported({'old.tex': (self.before, None)})
        hunk = proposal['files'][0]['hunks'][0]
        with self.assertRaisesRegex(ReviewError, 'deletion content'):
            self.decide(proposal, [{'id': hunk['id'], 'new': 'Retain a fragment.\n'}])
        with self.assertRaises(ReviewError):
            self.store.source_region('old.tex', 1, proposal['id'], proposal['revision'])

    def test_existing_creation_target_and_changed_deletion_are_refused(self):
        (self.repo_path / 'new.tex').write_text('')
        with self.assertRaisesRegex(ReviewError, 'already exists'):
            self.imported({'new.tex': (None, 'Do not overwrite.\n')})
        proposal = self.decide(self.imported({'later.tex': (None, 'New.\n'), 'old.tex': (self.before, None)}))
        (self.repo_path / 'later.tex').write_text('Concurrent user file.\n')
        with self.assertRaises(ReviewError):
            self.store.apply(proposal['id'], proposal['revision'])
        self.assertEqual((self.repo_path / 'old.tex').read_text(), self.before)
        (self.repo_path / 'later.tex').unlink()
        (self.repo_path / 'old.tex').write_text('Newer user content.\n')
        with self.assertRaises(ReviewError):
            self.store.apply(proposal['id'], proposal['revision'])
        self.assertFalse((self.repo_path / 'later.tex').exists())

    def test_undo_refuses_changed_created_file_and_recreated_deleted_file(self):
        proposal = self.decide(self.imported({'new.tex': (None, 'New.\n'), 'old.tex': (self.before, None)}))
        proposal = self.store.apply(proposal['id'], proposal['revision'])
        (self.repo_path / 'old.tex').write_text('Recreated independently.\n')
        with self.assertRaisesRegex(ReviewError, 'newer work'):
            self.store.undo(proposal['id'], proposal['revision'])
        (self.repo_path / 'old.tex').unlink()
        (self.repo_path / 'new.tex').write_text('Edited after apply.\n')
        with self.assertRaisesRegex(ReviewError, 'newer work'):
            self.store.undo(proposal['id'], proposal['revision'])

    def test_executable_creation_and_deleted_executable_restoration(self):
        self.store.repo.mode = 'code'
        (self.repo_path / 'old.py').write_text('print("old")\n')
        (self.repo_path / 'old.py').chmod(0o755)
        proposal = self.decide(self.imported({'new.py': (None, 'print("new")\n'), 'old.py': ('print("old")\n', None)},
                                            {'new.py': '100755', 'old.py': '100755'}))
        proposal = self.store.apply(proposal['id'], proposal['revision'])
        self.assertTrue((self.repo_path / 'new.py').stat().st_mode & 0o111)
        self.store.undo(proposal['id'], proposal['revision'])
        self.assertTrue((self.repo_path / 'old.py').stat().st_mode & 0o111)

    def test_recovery_classifies_missing_files_instead_of_treating_them_as_errors(self):
        for status, applied, expected in [('applying', False, 'reviewing'), ('applying', True, 'applied'),
                                           ('undoing', False, 'undone'), ('undoing', True, 'applied')]:
            with self.subTest(status=status, applied=applied):
                (self.repo_path / 'old.tex').write_text(self.before)
                (self.repo_path / 'new.tex').unlink(missing_ok=True)
                proposal = self.decide(self.imported({'new.tex': (None, 'New.\n'), 'old.tex': (self.before, None)}))
                proposal.update(status=status, recovery_after=self.store.render(proposal))
                self.store._save(proposal, 'test-interruption')
                if applied:
                    (self.repo_path / 'new.tex').write_text('New.\n')
                    (self.repo_path / 'old.tex').unlink()
                self.store.recover()
                self.assertEqual(self.store.get(proposal['id'])['status'], expected)

    def test_symlinks_special_modes_hidden_paths_and_directory_collisions_are_refused(self):
        for name in ['../escape.tex', '.secret.tex', 'review_queue/new.tex', 'old.tex/child.tex']:
            with self.subTest(name=name), self.assertRaises(ReviewError):
                self.imported({name: (None, 'Unsafe.\n')})
        (self.repo_path / 'linked').symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ReviewError):
            self.imported({'linked/new.tex': (None, 'Unsafe.\n')})
        raw = git_patch({'link.tex': (None, 'target\n')}).replace('100644', '120000')
        with self.assertRaises(ReviewError):
            self.store.import_patch(raw, 'No symlinks')

    def test_annotation_and_reconciliation_keep_absence_distinct_from_empty(self):
        proposal = self.imported({'new.tex': (None, 'New prose.\n'), 'old.tex': (self.before, None)})
        output, _ = review_annotations(proposal, 'proposed')
        self.assertIsNone(output['old.tex'])
        self.assertIn('New prose.', output['new.tex'])
        queued = self.queue.enqueue(self.store.patch(proposal, 'all'), 'Operations')
        plan = self.queue.reconcile(queued['id'])
        self.assertEqual([f['result_exists'] for f in plan['files']], [True, False])
        result = self.queue.save_reconciliation(plan['reference'], {f['path']: f['base_digest'] for f in plan['files']},
            {f['path']: f['result'] if f['result_exists'] else None for f in plan['files']})
        self.assertEqual([f['operation'] for f in result['proposal']['files']], ['create', 'delete'])

    def test_reconcile_changed_deletion_creates_a_fresh_whole_file_decision(self):
        queued = self.queue.enqueue(git_patch({'old.tex': (self.before, None)}), 'Deletion conflict')
        current = self.before + 'New local content.\n'
        (self.repo_path / 'old.tex').write_text(current)
        plan = self.queue.reconcile(queued['id'])
        self.assertEqual(plan['files'][0]['conflicts'], 1)
        self.assertFalse(plan['files'][0]['result_exists'])
        result = self.queue.save_reconciliation(plan['reference'], {'old.tex': plan['files'][0]['base_digest']}, {'old.tex': None})
        file = result['proposal']['files'][0]
        self.assertEqual(file['operation'], 'delete')
        self.assertEqual(file['before'], current)
        self.assertEqual(result['proposal']['counts']['pending'], 1)
        self.assertEqual((self.repo_path / 'old.tex').read_text(), current)

    @unittest.skipUnless(PreviewManager.available()['can_compile'], 'LaTeX unavailable')
    def test_snapshot_creation_deletion_and_new_main_compile_without_source_writes(self):
        (self.repo_path / 'main.tex').write_text('\\documentclass{article}\n\\begin{document}\n\\input{new/part}\n\\end{document}\n')
        new_main = '\\documentclass{article}\n\\begin{document}\nNew main.\n\\end{document}\n'
        proposal = self.imported({'new/part.tex': (None, 'A new section.\n'), 'old.tex': (self.before, None), 'newmain.tex': (None, new_main)})
        manager = PreviewManager(self.store)
        try:
            for main in ['main.tex', 'newmain.tex']:
                job = manager.start(main, 'pdflatex', 'proposed', proposal['id'], proposal['revision'], True)
                deadline = time.monotonic() + 35
                while job['status'] == 'running' and time.monotonic() < deadline:
                    time.sleep(.1)
                    job = manager.get(job['id'])
                self.assertEqual(job['status'], 'succeeded', job.get('log'))
                snapshot = manager.root / job['id'] / 'source'
                self.assertFalse((snapshot / 'old.tex').exists())
                self.assertTrue((snapshot / 'new/part.tex').is_file())
            self.assertTrue((self.repo_path / 'old.tex').exists())
            self.assertFalse((self.repo_path / 'newmain.tex').exists())
            deletion = self.imported({'main.tex': ((self.repo_path / 'main.tex').read_text(), None)})
            with self.assertRaisesRegex(ReviewError, 'absent from this preview'):
                manager.start('main.tex', 'pdflatex', 'proposed', deletion['id'], deletion['revision'])
        finally:
            manager.close()
