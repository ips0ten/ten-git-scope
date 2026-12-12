import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from git_scope import count, instant


class ScopeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = self.tmp.name
        self.git('init', '-b', 'main')
        self.git('config', 'user.name', 'Test Committer')
        self.git('config', 'user.email', 'test@example.invalid')
        self.git('config', 'commit.gpgsign', 'false')
        self.a = self.commit('Initial', 'Alice', '2026-01-01T00:00:00+00:00')
        self.b = self.commit('Fix [literal]\n\nBody detail', 'Bob', '2026-01-03T00:00:00+00:00')
        # Deliberately nonmonotonic committer dates.
        self.c = self.commit('Regression fix', 'Alice', '2026-01-02T00:00:00+00:00')

    def git(self, *args, env=None):
        return subprocess.check_output(['git', '-C', self.repo, *args], stderr=subprocess.PIPE, env=env).decode().strip()

    def commit(self, msg, author, date, author_date=None):
        env = dict(os.environ, GIT_AUTHOR_DATE=author_date or date, GIT_COMMITTER_DATE=date)
        self.git('commit', '--allow-empty', '-m', msg, '--author', f'{author} <{author.lower()}@example.invalid>', env=env)
        return self.git('rev-parse', 'HEAD')

    def test_all(self):
        self.assertEqual(set(count(self.repo)['commits']), {self.a, self.b, self.c})

    def test_author_and_literal_body(self):
        self.assertEqual(count(self.repo, author='BOB@example.invalid', message='[literal]')['commits'], [self.b])
        self.assertEqual(count(self.repo, message='BODY DETAIL')['commits'], [self.b])
        self.assertEqual(count(self.repo, author='Alice', message='fix')['commits'], [self.c])

    def test_interval_and_nonmonotonic_dates(self):
        self.assertEqual(count(self.repo, since=instant('2026-01-03T00:00:00Z'))['commits'], [self.b])
        self.assertEqual(count(self.repo, since=instant('2026-01-02T02:00:00+02:00'), until=instant('2026-01-03T00:00:00Z'))['commits'], [self.c])

    def test_distinct_author_and_committer_dates(self):
        oid = self.commit('Imported work', 'Alice', '2026-01-10T00:00:00Z',
                          author_date='2025-12-01T00:00:00Z')
        start = instant('2025-12-01T00:00:00Z')
        end = instant('2025-12-02T00:00:00Z')
        self.assertEqual(count(self.repo, since=start, until=end)['count'], 0)
        result = count(self.repo, since=start, until=end, date_field='author')
        self.assertEqual(result['commits'], [oid])
        self.assertEqual(result['filters']['date_field'], 'author')
        self.assertEqual(count(self.repo)['filters']['date_field'], 'committer')

    def test_nonmonotonic_cutoff_both_date_fields(self):
        newer = self.commit('New date', 'Alice', '2026-02-05T00:00:00Z',
                            author_date='2026-03-05T00:00:00Z')
        self.commit('Older tip', 'Alice', '2026-01-01T00:00:00Z',
                    author_date='2026-01-01T00:00:00Z')
        for field, month in [('committer', '02'), ('author', '03')]:
            with self.subTest(field=field):
                self.assertEqual(count(self.repo, date_field=field,
                    since=instant(f'2026-{month}-01T00:00:00Z'))['commits'], [newer])

    def test_shallow_output_is_explicit_even_with_no_matches(self):
        script = Path(__file__).resolve().parents[1] / 'git_scope.py'
        with tempfile.TemporaryDirectory() as clone:
            subprocess.run(['git', 'clone', '--depth', '1', Path(self.repo).as_uri(), clone], check=True, capture_output=True)
            args = [sys.executable, str(script), '--repo', clone, '--allow-shallow', '--message', 'unmatched']
            run = subprocess.run(args + ['--json'], check=True, capture_output=True, text=True)
            result = json.loads(run.stdout)
            self.assertEqual(result['count'], 0)
            self.assertIs(result['history_complete'], False)
            run = subprocess.run(args, check=True, capture_output=True, text=True)
            self.assertEqual(run.stdout.strip(), '0')
            self.assertIn('incomplete', run.stderr)
        self.assertIs(count(self.repo)['history_complete'], True)

    def test_cli_author_date(self):
        oid = self.commit('Old author date', 'Alice', '2026-02-01T00:00:00Z',
                          author_date='2025-12-01T00:00:00Z')
        script = Path(__file__).resolve().parents[1] / 'git_scope.py'
        output = subprocess.check_output([sys.executable, str(script), '--repo', self.repo,
            '--date-field', 'author', '--until', '2026-01-01T00:00:00Z', '--json'])
        self.assertEqual(json.loads(output)['commits'], [oid])

    def test_invalid_date_field(self):
        with self.assertRaisesRegex(ValueError, 'date_field'):
            count(self.repo, date_field='invalid')

    def test_invalid_interval(self):
        with self.assertRaises(ValueError):
            count(self.repo, since=2, until=1)

    def test_ref(self):
        self.assertEqual(count(self.repo, ref=self.b)['resolved_commit'], self.b)
        self.assertEqual(count(self.repo, ref=self.b)['count'], 2)

    def test_invalid_or_option_ref(self):
        for ref in ['not-a-ref', '--all']:
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                count(self.repo, ref=ref)

    def test_merge_and_first_parent(self):
        self.git('checkout', '-b', 'side', self.a)
        side = self.commit('Side work', 'Carol', '2026-01-04T00:00:00+00:00')
        self.git('checkout', 'main')
        self.git('merge', '--no-ff', '-m', 'Merge side', 'side')
        self.assertEqual(count(self.repo)['count'], 5)
        self.assertEqual(count(self.repo, first_parent=True)['count'], 4)
        self.assertNotIn(side, count(self.repo, first_parent=True)['commits'])

    def test_detached_head(self):
        self.git('checkout', '--detach', self.a)
        self.assertEqual(count(self.repo)['commits'], [self.a])

    def test_shallow(self):
        with tempfile.TemporaryDirectory() as clone:
            subprocess.run(['git', 'clone', '--depth', '1', Path(self.repo).as_uri(), clone], check=True, capture_output=True)
            with self.assertRaisesRegex(ValueError, 'shallow'):
                count(clone)
            result = count(clone, allow_shallow=True)
            self.assertTrue(result['shallow'])
            self.assertEqual(result['count'], 1)

    def test_zero_matches(self):
        self.assertEqual(count(self.repo, message='unmatched')['count'], 0)

    def test_cli_json(self):
        script = Path(__file__).resolve().parents[1] / 'git_scope.py'
        output = subprocess.check_output([sys.executable, str(script), '--repo', self.repo, '--author', 'Alice', '--json'])
        self.assertEqual(json.loads(output)['count'], 2)

    def test_cli_json_is_utf8_regardless_of_stdout_encoding(self):
        script = Path(__file__).resolve().parents[1] / 'git_scope.py'
        for encoding, ref in (('cp1252', 'feature/café'), ('ascii:strict', 'feature/درس'),
                              ('utf-16-le', 'feature/مراجعة')):
            with self.subTest(encoding=encoding):
                self.git('branch', ref)
                args = [sys.executable, str(script), '--repo', self.repo, '--ref', ref, '--json']
                expected = subprocess.check_output(args, env=dict(os.environ, PYTHONIOENCODING='UTF-8'))
                run = subprocess.run(args, env=dict(os.environ, PYTHONIOENCODING=encoding),
                                     capture_output=True)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout, expected)
                result = json.loads(run.stdout.decode('utf-8'))
                self.assertEqual(result['ref'], ref)
                self.assertEqual(result['resolved_commit'], self.c)
                self.assertEqual(result['count'], 3)

    @unittest.skipUnless(os.name == 'posix', 'byte-valued Git refs require POSIX argv')
    def test_cli_json_ref_with_undecodable_bytes_exits_without_partial_output(self):
        script = Path(__file__).resolve().parents[1] / 'git_scope.py'
        ref = b'feature/legacy-\xff'
        try:
            self.git('branch', ref)
        except subprocess.CalledProcessError as exc:
            if b'cannot lock ref' not in exc.stderr:
                raise
            self.skipTest('Git cannot store a ref with these bytes on this filesystem')
        args = [sys.executable, str(script), '--repo', self.repo, '--ref', ref]
        env = dict(os.environ, PYTHONUTF8='1', PYTHONIOENCODING='UTF-8')
        plain = subprocess.check_output(args, env=env)
        self.assertEqual(plain.strip(), b'3')
        run = subprocess.run(args + ['--json'], env=env, capture_output=True)
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertEqual(run.stdout, b'')
        self.assertIn(b'--json requires Unicode ref and filter arguments', run.stderr)
        self.assertNotIn(b'Traceback', run.stderr)

    def cli(self, *args, cwd=None, **git_env):
        script = Path(__file__).resolve().parents[1] / 'git_scope.py'
        return subprocess.run([sys.executable, str(script), *args], cwd=cwd,
                              env=dict(os.environ, **git_env), capture_output=True, text=True)

    def other_repo(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        other = Path(temp.name)
        for args in [('init', '-b', 'main'), ('-c', 'user.name=Other',
                     '-c', 'user.email=other@example.invalid', '-c', 'commit.gpgsign=false',
                     'commit', '--allow-empty', '-m', 'Unrelated history')]:
            subprocess.run(['git', '-C', str(other), *args], check=True, capture_output=True)
        return other

    def assert_full_fixture(self, run):
        self.assertEqual(run.returncode, 0, run.stderr)
        result = json.loads(run.stdout)
        self.assertEqual(result['resolved_commit'], self.c)
        self.assertEqual(result['count'], 3)
        self.assertEqual(set(result['commits']), {self.a, self.b, self.c})
        self.assertIs(result['history_complete'], True)
        self.assertIs(result['shallow'], False)

    def test_explicit_repo_ignores_foreign_git_dir(self):
        other = self.other_repo()
        self.assert_full_fixture(self.cli('--repo', self.repo, '--json', cwd=other,
                                          GIT_DIR='.git'))
        self.assert_full_fixture(self.cli('--repo', self.repo, '--json', cwd=other,
                                          GIT_DIR=str(other / '.git')))

    def test_default_repo_uses_current_directory(self):
        self.assert_full_fixture(self.cli('--json', cwd=self.repo,
                                          GIT_DIR=str(self.other_repo() / '.git')))

    def test_linked_worktree_and_bare_repo_ignore_foreign_context(self):
        other = self.other_repo()
        hook_env = {'GIT_DIR': str(other / '.git'), 'GIT_WORK_TREE': str(other),
                    'GIT_COMMON_DIR': str(other / '.git'),
                    'GIT_OBJECT_DIRECTORY': str(other / '.git' / 'objects'),
                    'GIT_INDEX_FILE': str(other / '.git' / 'index')}
        with tempfile.TemporaryDirectory() as directory:
            worktree, bare = Path(directory) / 'linked repo', Path(directory) / 'bare.git'
            self.git('worktree', 'add', '--detach', str(worktree), self.c)
            subprocess.run(['git', 'clone', '--bare', self.repo, str(bare)],
                           check=True, capture_output=True)
            for selected in [worktree, bare]:
                with self.subTest(selected=selected.name):
                    self.assert_full_fixture(self.cli('--repo', str(selected), '--json',
                                                      cwd=other, **hook_env))

    def test_full_repo_ignores_inherited_shallow_file(self):
        with tempfile.TemporaryDirectory() as directory:
            shallow_file = Path(directory) / 'unrelated-shallow'
            shallow_file.write_text(self.c + '\n', encoding='ascii')
            self.assert_full_fixture(self.cli('--repo', self.repo, '--json',
                                              GIT_SHALLOW_FILE=str(shallow_file)))

    def test_selected_shallow_repo_controls_completeness(self):
        other = self.other_repo()
        with tempfile.TemporaryDirectory() as clone:
            subprocess.run(['git', 'clone', '--depth', '1', Path(self.repo).as_uri(), clone],
                           check=True, capture_output=True)
            env = {'GIT_DIR': str(other / '.git'), 'GIT_WORK_TREE': str(other)}
            run = self.cli('--repo', clone, '--json', cwd=other, **env)
            self.assertEqual(run.returncode, 2)
            self.assertIn('shallow repository', run.stderr)
            self.assertEqual(run.stdout, '')
            run = self.cli('--repo', clone, '--json', '--allow-shallow', cwd=other, **env)
            self.assertEqual(run.returncode, 0, run.stderr)
            result = json.loads(run.stdout)
            self.assertEqual(result['resolved_commit'], self.c)
            self.assertEqual(result['commits'], [self.c])
            self.assertIs(result['shallow'], True)
            self.assertIs(result['history_complete'], False)

    def assert_rejects_grafts(self, run):
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertEqual(run.stdout, '')
        self.assertIn('legacy Git grafts', run.stderr)

    def test_subdirectory_refuses_legacy_ancestry_override(self):
        subdir = Path(self.repo) / 'nested path'
        subdir.mkdir()
        graft = Path(self.repo) / '.git' / 'info' / 'grafts'
        original = (self.c + '\n').encode('ascii')
        graft.write_bytes(original)
        self.assert_rejects_grafts(self.cli('--repo', subdir.name, '--json', cwd=self.repo))
        self.assertEqual(graft.read_bytes(), original)
        graft.unlink()
        self.assert_full_fixture(self.cli('--repo', subdir.name, '--json', cwd=self.repo))

    def test_linked_worktree_and_bare_repo_refuse_legacy_ancestry_override(self):
        with tempfile.TemporaryDirectory() as directory:
            worktree, bare = Path(directory) / 'linked', Path(directory) / 'bare.git'
            self.git('worktree', 'add', '--detach', str(worktree), self.c)
            subprocess.run(['git', 'clone', '--bare', self.repo, str(bare)],
                           check=True, capture_output=True)
            for selected, git_dir in [(worktree, Path(self.repo) / '.git'), (bare, bare)]:
                with self.subTest(selected=selected.name):
                    graft = git_dir / 'info' / 'grafts'
                    graft.write_text(self.c + '\n', encoding='ascii')
                    args = ('--repo', str(selected), '--json', '--allow-shallow')
                    try:
                        self.assert_rejects_grafts(self.cli(*args))
                    finally:
                        graft.unlink()
                    self.assert_full_fixture(self.cli(*args))

    def test_empty_graft_file_and_inherited_foreign_path_leave_history_intact(self):
        local = Path(self.repo) / '.git' / 'info' / 'grafts'
        local.touch()
        with tempfile.TemporaryDirectory() as directory:
            other = Path(directory) / 'grafts'
            other.write_text(self.c + '\n', encoding='ascii')
            self.assert_full_fixture(self.cli('--repo', self.repo, '--json',
                                              GIT_GRAFT_FILE=str(other)))

    def test_timezone_required(self):
        script = Path(__file__).resolve().parents[1] / 'git_scope.py'
        run = subprocess.run([sys.executable, str(script), '--since', '2026-01-01'], capture_output=True)
        self.assertEqual(run.returncode, 2)
        self.assertIn(b'timezone', run.stderr)


if __name__ == '__main__':
    unittest.main()
