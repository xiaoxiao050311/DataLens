"""Focused release checks for paths only; no model or security fixture."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from datalens import data_paths as paths


class TestDataPaths(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # Keep the input spelling: Windows TEMP may use a real 8.3 alias.
        self.root = Path(self.tmp.name)
        self.module = self.root / 'venv' / 'Lib' / 'site-packages' / 'datalens' / 'data_paths.py'
        self.module.parent.mkdir(parents=True)
        self.module.touch()
        self.patch_file = patch.object(paths, '__file__', str(self.module))
        self.patch_file.start()
        self.addCleanup(self.patch_file.stop)
        self.profile = self.root / 'profile'
        self.patch_home = patch.object(Path, 'home', return_value=self.profile)
        self.patch_home.start()
        self.addCleanup(self.patch_home.stop)
        self.patch_env = patch.dict(paths.os.environ, {'LOCALAPPDATA': str(self.root / 'local'), 'USERPROFILE': str(self.profile), 'HOME': str(self.profile)}, clear=True)
        self.patch_env.start()
        self.addCleanup(self.patch_env.stop)
        self.patch_platform = patch.object(paths.sys, 'platform', 'win32')
        self.patch_platform.start()
        self.addCleanup(self.patch_platform.stop)
        self.legacy = self.module.parents[2] / 'data'
        self.default = self.root / 'local' / 'DataLens' / 'data'

    def test_wheel_default_does_not_use_business_db_or_create_directories_when_resolving(self):
        with patch.dict(paths.os.environ, DATALENS_DB=str(self.root / 'business.sqlite')):
            self.assertEqual(paths.resolve_data_dir(), self.default.resolve())
        self.assertFalse(self.default.exists())
        self.assertFalse(self.legacy.exists())

    def test_absolute_override_wins_over_legacy_and_expands_home(self):
        self.legacy.mkdir()
        original = self.legacy / 'model_settings.json'
        original.write_bytes(b'not parsed: synthetic')
        with patch.dict(paths.os.environ, DATALENS_DATA_DIR='~/chosen-folder'):
            self.assertEqual(paths.resolve_data_dir(prepare=True), (self.profile / 'chosen-folder').resolve())
        self.assertFalse(self.default.exists())
        self.assertEqual(original.read_bytes(), b'not parsed: synthetic')

    def test_reject_invalid_or_relative_override_without_fallback(self):
        for raw in ('', 'relative', '  '):
            with self.subTest(raw=raw), patch.dict(paths.os.environ, DATALENS_DATA_DIR=raw):
                with self.assertRaisesRegex(paths.DataDirectoryError, 'DATALENS_DATA_DIR'):
                    paths.resolve_data_dir(prepare=True)
        self.assertFalse(self.default.exists())

    def test_unwritable_root_does_not_fall_back(self):
        target = self.root / 'chosen'
        target.mkdir()
        with patch.dict(paths.os.environ, DATALENS_DATA_DIR=str(target)), \
             patch.object(paths.os, 'open', side_effect=PermissionError('fixture')) as denied:
            with self.assertRaisesRegex(paths.DataDirectoryError, 'DATALENS_DATA_DIR'):
                paths.resolve_data_dir(prepare=True)
        self.assertEqual(list(target.iterdir()), [])
        self.assertFalse(self.default.exists())

    def test_existing_non_directory_is_rejected(self):
        target = self.root / 'fixture-as-file'
        target.write_bytes(b'unchanged')
        with patch.dict(paths.os.environ, DATALENS_DATA_DIR=str(target)):
            with self.assertRaisesRegex(paths.DataDirectoryError, 'DATALENS_DATA_DIR'):
                paths.resolve_data_dir(prepare=True)
        self.assertEqual(target.read_bytes(), b'unchanged')
        self.assertFalse(self.default.exists())

    def test_exported_datalens_source_without_git_stays_at_project(self):
        repo = self.root / 'exported'
        src = repo / 'src' / 'datalens' / 'data_paths.py'
        src.parent.mkdir(parents=True)
        src.touch()
        (repo / 'pyproject.toml').write_text('[project]\nname = "datalens-agent"\n', encoding='utf8')
        with patch.object(paths, '__file__', str(src)):
            self.assertEqual(paths.resolve_data_dir(), (repo / 'data').resolve())
        self.assertFalse((repo / '.git').exists())
        self.assertFalse((repo / 'data').exists())

    def test_unrelated_project_structure_not_recognized(self):
        repo = self.root / 'other'
        src = repo / 'src' / 'datalens' / 'data_paths.py'
        src.parent.mkdir(parents=True)
        src.touch()
        (repo / 'pyproject.toml').write_text('[project]\nname = "other-project"\n', encoding='utf8')
        (repo / '.git').mkdir()
        with patch.object(paths, '__file__', str(src)):
            self.assertEqual(paths.resolve_data_dir(), self.default.resolve())
        self.assertFalse((repo / 'data').exists())

    def test_discover_legacy_without_opening_known_files_or_creating_new_root(self):
        self.legacy.mkdir()
        secret = self.legacy / 'model_settings.json'
        secret.write_bytes(b'unparseable synthetic settings')
        with self.assertRaises(paths.LegacyDataDirectoryError) as err:
            paths.resolve_data_dir(prepare=True)
        self.assertIn(str(self.legacy.resolve()), str(err.exception))
        self.assertIn(str(self.default.resolve()), str(err.exception))
        self.assertIn('DATALENS_DATA_DIR', str(err.exception))
        self.assertIn('同时', str(err.exception))
        self.assertFalse(self.default.exists())
        self.assertEqual(secret.read_bytes(), b'unparseable synthetic settings')

    def test_known_nested_resources_trigger_conflict(self):
        slot = self.legacy / 'evaluation_reports' / 'web'
        slot.mkdir(parents=True)
        (slot / 'fixture.json').write_text('{}', encoding='utf8')
        self.default.mkdir(parents=True)
        (self.default / 'query_history.db').write_bytes(b'new fixture')
        with self.assertRaises(paths.LegacyDataDirectoryError) as err:
            paths.resolve_data_dir(prepare=True)
        self.assertIn('两处', str(err.exception))
        self.assertEqual((self.default / 'query_history.db').read_bytes(), b'new fixture')
        self.assertEqual((slot / 'fixture.json').read_text(encoding='utf8'), '{}')

    def test_empty_legacy_shell_and_unrelated_files_do_not_block(self):
        (self.legacy / 'evaluation_reports' / 'web').mkdir(parents=True)
        (self.legacy / 'sources' / 'empty-shell').mkdir(parents=True)
        (self.legacy / 'not-datalens.txt').write_text('ignored', encoding='utf8')
        (self.legacy / 'query_history.db').touch()
        self.assertEqual(paths.resolve_data_dir(prepare=True), self.default.resolve())
        self.assertTrue(self.default.is_dir())
        self.assertEqual(list(self.default.iterdir()), [])

    def test_non_windows_user_defaults_and_relative_xdg(self):
        with patch.object(paths.sys, 'platform', 'darwin'):
            self.assertEqual(paths.resolve_data_dir(), self.profile / 'Library' / 'Application Support' / 'DataLens' / 'data')
        with patch.object(paths.sys, 'platform', 'linux'):
            with patch.dict(paths.os.environ, XDG_DATA_HOME=str(self.root / 'xdg')):
                self.assertEqual(paths.resolve_data_dir(), self.root / 'xdg' / 'DataLens' / 'data')
            with patch.dict(paths.os.environ, XDG_DATA_HOME='relative-xdg'):
                self.assertEqual(paths.resolve_data_dir(), self.profile / '.local' / 'share' / 'DataLens' / 'data')


if __name__ == '__main__':
    unittest.main()
