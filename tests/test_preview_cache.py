"""Incremental artifacts, exact cache hits, and early PDF publication."""
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from papre.core import Repository, ReviewError, ReviewStore, run_git
from papre.preview import PreviewManager
from papre.server import ROOT


class PreviewCacheTests(unittest.TestCase):
    def setUp(self):
        parent = ROOT / '.runtime/tests'
        parent.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=parent)
        self.root = Path(self.temp.name)
        repo = self.root / 'repo'
        repo.mkdir()
        (repo / 'main.tex').write_text('First.\n')
        run_git(repo, 'init')
        self.store = ReviewStore(Repository(repo), self.root / 'state')
        self.manager = PreviewManager(self.store, timeout=5)
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.store.close)
        self.addCleanup(lambda: self.manager.close())
        self.dependency = self.root / 'external.sty'
        self.dependency.write_text('package v1')
        self.calls = []
        self.tools = {'latexmk': 'fake-latexmk', 'engines': ['pdflatex'],
                      'engine_paths': {'pdflatex': 'fake-engine'}, 'renderer': None, 'synctex': None}
        self.available = patch.object(PreviewManager, 'available', return_value=self.tools)
        self.available.start()
        self.addCleanup(self.available.stop)
        self.process = patch.object(PreviewManager, '_run_process', autospec=True, side_effect=self.compile_process)
        self.run_mock = self.process.start()
        self.addCleanup(self.process.stop)

    def compile_process(self, manager, job, command, **kwargs):
        output = Path(next(arg.split('=', 1)[1] for arg in command if arg.startswith('-outdir=')))
        source = kwargs['cwd'] / 'main.tex'
        text = source.read_text()
        aux = output / 'main.aux'
        self.calls.append({'text': text, 'aux': aux.read_text() if aux.exists() else None,
                           'source_mtime': source.stat().st_mtime_ns, 'command': command})
        aux.write_text('aux: ' + text)
        (output / 'main.fls').write_text('INPUT ' + str(self.dependency) + '\nINPUT ' + str(source) + '\n')
        if 'FAIL' in text:
            kwargs['stdout'].write(b'! LaTeX Error: synthetic failure.\n')
            return 1, None
        (output / 'main.pdf').write_bytes(b'%PDF-1.5\n' + text.encode() + b'\n%%EOF\n')
        kwargs['stdout'].write(b'Compilation complete.\n')
        return 0, None

    def start(self, text=None, **options):
        if text is not None:
            (self.store.repo.root / 'main.tex').write_text(text + '\n')
        return self.manager.start('main.tex', 'pdflatex', 'working', None, None, **options)

    def wait(self, job, details=True):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            current = self.manager.get(job['id'])
            if current['status'] != 'running' and (not details or current.get('details_status') not in {'pending', 'running'}):
                return current
            time.sleep(.01)
        self.fail('Preview did not finish')

    def test_build_storage_is_ignored_and_never_a_snapshot_input(self):
        job = self.wait(self.start())
        self.assertEqual(job['status'], 'succeeded', job.get('error'))
        self.assertEqual(self.manager.root, self.store.repo.root / 'review_queue/build')
        self.assertTrue(run_git(self.store.repo.root, 'check-ignore', 'review_queue/build/cache.json').stdout)
        self.assertNotIn('review_queue', '\n'.join(self.store.repo.files(source_only=False)))
        self.assertFalse((self.store.state / 'builds').exists())
        self.assertTrue((self.manager.root / job['id'] / 'output/main.aux').exists())
        self.assertFalse((self.manager.root / job['id'] / 'source/review_queue').exists())

    def test_incremental_state_and_unchanged_source_mtime_survive_input_changes(self):
        first = self.wait(self.start())
        old_pdf = self.manager.pdf(first['id']).read_bytes()
        (self.store.repo.root / 'figure.txt').write_text('new resource')
        second = self.wait(self.start())
        self.assertTrue(second['incremental'])
        self.assertEqual(self.calls[1]['aux'], 'aux: First.\n')
        self.assertEqual(self.calls[0]['source_mtime'], self.calls[1]['source_mtime'])
        third = self.wait(self.start('Third.'))
        self.assertTrue(third['incremental'])
        self.assertEqual(self.manager.pdf(first['id']).read_bytes(), old_pdf)
        self.assertNotEqual(self.manager.pdf(third['id']).read_bytes(), old_pdf)

    def test_content_cache_reuses_across_proposals_and_server_restart(self):
        p = self.store.create({'main.tex': 'Same output.\n'}, 'First proposal')
        first = self.wait(self.manager.start('main.tex', 'pdflatex', 'accepted', p['id'], p['revision']))
        # Accepted selection contains unchanged source; proposal identity is irrelevant.
        q = self.store.create({'main.tex': 'Another pending edit.\n'}, 'Different proposal')
        second = self.wait(self.manager.start('main.tex', 'pdflatex', 'accepted', q['id'], q['revision']))
        self.assertTrue(second['cache_hit'])
        self.assertEqual(len(self.calls), 1)
        self.manager.close()
        self.manager = PreviewManager(self.store)
        third = self.wait(self.start())
        self.assertTrue(third['cache_hit'])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.manager.pdf(first['id']).read_bytes(), self.manager.pdf(third['id']).read_bytes())

    def test_external_dependency_change_invalidates_even_with_preserved_mtime(self):
        import os
        first = self.wait(self.start())
        stamp = self.dependency.stat()
        self.dependency.write_text('package v2')
        os.utime(self.dependency, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        second = self.wait(self.start())
        self.assertNotEqual(second['id'], first['id'])
        self.assertFalse(second['cache_hit'])
        self.assertIn('-g', self.calls[-1]['command'])

    def test_failed_build_never_serves_old_pdf_and_next_build_restores_good_aux(self):
        first = self.wait(self.start())
        bad = self.wait(self.start('FAIL'))
        self.assertEqual(bad['status'], 'failed')
        self.assertIsNone(bad['pdf'])
        with self.assertRaises(ReviewError):
            self.manager.pdf(bad['id'])
        latest = self.wait(self.start('Recovered.'))
        self.assertEqual(latest['status'], 'succeeded', latest.get('error'))
        self.assertEqual(self.calls[-1]['aux'], 'aux: First.\n')
        self.assertTrue(self.manager.pdf(first['id']).exists())

    def test_deleted_snapshot_input_is_removed_from_reusable_workspace(self):
        file = self.store.repo.root / 'old.txt'
        file.write_text('old input')
        self.wait(self.start())
        file.unlink()
        latest = self.wait(self.start('Next.'))
        self.assertFalse((Path(latest['synctex_source']) / 'old.txt').exists())
        self.assertFalse((self.manager.root / latest['id'] / 'source/old.txt').exists())

    def test_strict_engine_environment_and_day_settings_do_not_share_workspaces(self):
        first = self.wait(self.start())
        strict = self.wait(self.start(strict=True))
        self.assertNotEqual(first['workspace_key'], strict['workspace_key'])
        with patch.dict('os.environ', {'TEXINPUTS': 'changed-search-path'}):
            env = self.wait(self.start())
        self.assertNotEqual(first['workspace_key'], env['workspace_key'])
        with patch('papre.preview.time.strftime', return_value='2099-01-02'):
            tomorrow = self.wait(self.start())
        self.assertNotEqual(first['workspace_key'], tomorrow['workspace_key'])
        self.tools['engine_paths']['pdflatex'] = 'new-engine'
        engine = self.wait(self.start())
        self.assertNotEqual(first['workspace_key'], engine['workspace_key'])

    def test_pdf_publishes_before_optional_work_and_new_build_preempts_it(self):
        entered = threading.Event()
        def mapping(job, pdf):
            if not entered.is_set():
                entered.set()
                while True:
                    self.manager._check_cancelled(job)
                    time.sleep(.01)
        with patch.object(self.manager, '_locate_changes', side_effect=mapping):
            first = self.start()
            self.assertTrue(entered.wait(3))
            ready = self.wait(first, details=False)
            self.assertEqual(ready['status'], 'succeeded')
            self.assertTrue(self.manager.pdf(first['id']).exists())
            self.assertFalse((self.manager.root / first['id'] / 'pages').exists())
            latest = self.wait(self.start('Newer.'))
        self.assertEqual(latest['status'], 'succeeded')
        self.assertEqual(self.manager.get(first['id'])['status'], 'succeeded')
        self.assertEqual(self.manager.get(first['id'])['details_status'], 'cancelled')

    def test_page_request_is_lazy_and_does_not_compile_or_replace_pdf(self):
        first = self.wait(self.start())
        pdf = self.manager.pdf(first['id']).read_bytes()
        with patch.object(self.manager, '_render_pages', return_value=['/a/page']) as render:
            self.manager.details(first['id'], pages=True)
            result = self.wait(first)
            render.assert_called_once()
        self.assertTrue(result['render_attempted'])
        self.assertEqual(result['pages'], ['/a/page'])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.manager.pdf(first['id']).read_bytes(), pdf)

    def test_same_repository_managers_serialize_compilation(self):
        other = PreviewManager(self.store)
        self.addCleanup(other.close)
        entered, release = threading.Event(), threading.Event()
        real = self.compile_process
        active = 0
        def block(manager, job, command, **kwargs):
            nonlocal active
            active += 1
            self.assertEqual(active, 1)
            try:
                if not entered.is_set():
                    entered.set()
                    self.assertTrue(release.wait(3))
                return real(manager, job, command, **kwargs)
            finally:
                active -= 1
        self.run_mock.side_effect = block
        first = self.start()
        self.assertTrue(entered.wait(3))
        second = other.start('main.tex', 'pdflatex', 'working', None, None, strict=True)
        release.set()
        self.assertEqual(self.wait(first)['status'], 'succeeded')
        deadline = time.monotonic() + 5
        while other.get(second['id'])['status'] == 'running' and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(other.get(second['id'])['status'], 'succeeded')

    def test_build_directory_symlinks_are_rejected(self):
        self.manager.close()
        import shutil
        shutil.rmtree(self.manager.root)
        target = self.root / 'outside'
        target.mkdir()
        self.manager.root.symlink_to(target, target_is_directory=True)
        with self.assertRaises(ReviewError):
            PreviewManager(self.store)
        self.assertFalse(list(target.iterdir()))
