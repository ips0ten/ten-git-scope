"""Offline CLI regression: real Git objects, local transport, and Trace2."""
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

from git_scope import count

SCRIPT = Path(__file__).resolve().parents[1] / 'git_scope.py'


class OfflineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.supported = subprocess.run(
            ['git', '--no-lazy-fetch', '--version'], capture_output=True
        ).returncode == 0

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.sequence = 0
        self.env = dict(os.environ)
        # Ignore external Git configs, hooks, or transport restrictions.
        self.env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_ALLOW_PROTOCOL='file', GIT_NO_LAZY_FETCH='0')
        self.env.pop('GIT_TRACE2_EVENT', None)

    def git(self, repo, *args, input=None, check=True):
        return subprocess.run(['git', '-C', str(repo), *args], input=input,
                              capture_output=True, check=check, env=self.env)

    def make_origin(self, algorithm):
        origin = self.root / ('origin-' + algorithm)
        origin.mkdir()
        self.git(origin, 'init', '-b', 'main', '--object-format=' + algorithm)
        for key, value in [('user.name', 'Raw'), ('user.email', 'raw@example.invalid'),
                           ('commit.gpgsign', 'false'), ('uploadpack.allowFilter', 'true'),
                           ('uploadpack.allowReachableSHA1InWant', 'true'),
                           ('uploadpack.allowTipSHA1InWant', 'true')]:
            self.git(origin, 'config', key, value)
        (origin / '.mailmap').write_text('Canonical <mapped@example.invalid> Raw <raw@example.invalid>\n')
        (origin / 'payload').write_text('before\n')
        self.git(origin, 'add', '.mailmap', 'payload')
        self.git(origin, 'commit', '-m', 'Parent')
        parent = self.git(origin, 'rev-parse', 'HEAD').stdout.decode().strip()
        (origin / 'payload').write_text('after\n')
        self.git(origin, 'add', 'payload')
        self.git(origin, 'commit', '-m', 'Tip')
        tip = self.git(origin, 'rev-parse', 'HEAD').stdout.decode().strip()
        mailmap = self.git(origin, 'rev-parse', 'HEAD:.mailmap').stdout.decode().strip()
        tree = self.git(origin, 'rev-parse', 'HEAD^{tree}').stdout.decode().strip()
        return origin, parent, tip, mailmap, tree

    def audit(self, repo, *args, offline=True, env=None):
        self.sequence += 1
        trace = self.root / f'trace-{self.sequence}.jsonl'
        run = subprocess.run([sys.executable, str(SCRIPT), '--repo', str(repo),
                              '--json', *(['--offline'] if offline else []), *args],
                             env=dict(env or self.env, GIT_TRACE2_EVENT=str(trace)),
                             capture_output=True, text=True)
        events = [json.loads(line) for line in trace.read_text().splitlines()] if trace.exists() else []
        return run, events

    def assert_no_transport(self, events):
        # No Git child process is needed by the three audit commands.
        # Also reject a fetch start event even if parent tracing were incomplete.
        self.assertTrue(events, 'Trace2 instrumentation did not produce evidence')
        self.assertEqual([e for e in events if e.get('event') == 'child_start'], [])
        self.assertNotIn('fetch', [e.get('name') for e in events if e.get('event') == 'cmd_name'])

    def assert_offline_success(self, run, events, ids, *, shallow=False):
        self.assertEqual(run.returncode, 0, run.stderr)
        result = json.loads(run.stdout)
        self.assertEqual(set(result['commits']), set(ids))
        self.assertEqual(result['count'], len(ids))
        self.assertIs(result['offline'], True)
        self.assertIs(result['shallow'], shallow)
        self.assertIs(result['history_complete'], not shallow)
        self.assert_no_transport(events)

    def object_snapshot(self, repo):
        git_dir = Path(self.git(repo, 'rev-parse', '--absolute-git-dir').stdout.decode().strip())
        store = git_dir / 'objects'
        return {p.relative_to(store).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in store.rglob('*') if p.is_file()}

    def require_offline(self):
        if not self.supported:
            self.skipTest('Git lacks --no-lazy-fetch')

    def test_normal_and_bare_preserve_default_json_and_raw_author(self):
        self.require_offline()
        for algorithm in ('sha1', 'sha256'):
            origin, parent, tip, _, _ = self.make_origin(algorithm)
            bare = self.root / ('full-' + algorithm + '.git')
            self.git(self.root, 'clone', '--bare', origin.as_uri(), str(bare))
            for repo in (origin, bare):
                with self.subTest(algorithm=algorithm, bare=repo == bare):
                    default, _ = self.audit(repo, '--author', 'raw@example.invalid', offline=False)
                    self.assertEqual(default.returncode, 0, default.stderr)
                    baseline = json.loads(default.stdout)
                    self.assertNotIn('offline', baseline)
                    run, events = self.audit(repo, '--author', 'raw@example.invalid')
                    self.assert_offline_success(run, events, [parent, tip])
                    actual = json.loads(run.stdout)
                    del actual['offline']
                    self.assertEqual(actual, baseline)
                    run, events = self.audit(repo, '--author', 'mapped@example.invalid')
                    self.assert_offline_success(run, events, [])
                    self.assertTrue(count(str(repo), offline=True)['offline'])

    def test_partial_clones_do_not_fetch_omitted_mailmap_or_tree(self):
        self.require_offline()
        for algorithm in ('sha1', 'sha256'):
            origin, parent, tip, mailmap, tree = self.make_origin(algorithm)
            for mode in ('blob:none', 'tree:0'):
                with self.subTest(algorithm=algorithm, filter=mode):
                    partial = self.root / (algorithm + '-' + mode.replace(':', '-'))
                    self.git(self.root, 'clone', '--bare', '--filter=' + mode,
                             origin.as_uri(), str(partial))
                    self.git(partial, 'config', 'mailmap.blob', 'HEAD:.mailmap')
                    self.assertNotEqual(self.git(partial, '--no-lazy-fetch', 'cat-file',
                                                 '-e', mailmap, check=False).returncode, 0)
                    if mode == 'tree:0':
                        self.assertNotEqual(self.git(partial, '--no-lazy-fetch', 'cat-file',
                                                     '-e', tree, check=False).returncode, 0)
                    before = self.object_snapshot(partial)
                    run, events = self.audit(partial, '--author', 'raw@example.invalid')
                    self.assert_offline_success(run, events, [parent, tip])
                    self.assertEqual(self.object_snapshot(partial), before)
                    self.assertNotEqual(self.git(partial, '--no-lazy-fetch', 'cat-file',
                                                 '-e', mailmap, check=False).returncode, 0)
                    if mode == 'tree:0':
                        self.assertNotEqual(self.git(partial, '--no-lazy-fetch', 'cat-file',
                                                     '-e', tree, check=False).returncode, 0)
                    # Positive control proves the same local transport is usable.
                    run, events = self.audit(partial, '--author', 'raw@example.invalid', offline=False)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    self.assertEqual(set(json.loads(run.stdout)['commits']), {parent, tip})
                    self.assertIn('fetch', [e.get('name') for e in events
                                            if e.get('event') == 'cmd_name'])
                    self.assertNotEqual(self.object_snapshot(partial), before)
                    self.assertEqual(self.git(partial, '--no-lazy-fetch', 'cat-file',
                                              '-e', mailmap, check=False).returncode, 0)

    def test_missing_required_commits_are_rejected_without_transport(self):
        self.require_offline()
        for algorithm in ('sha1', 'sha256'):
            origin, parent, tip, _, _ = self.make_origin(algorithm)
            incomplete = self.root / ('incomplete-' + algorithm)
            incomplete.mkdir()
            self.git(incomplete, 'init', '-b', 'main', '--object-format=' + algorithm)
            self.git(incomplete, 'remote', 'add', 'origin', origin.as_uri())
            self.git(incomplete, 'config', 'core.repositoryFormatVersion', '1')
            self.git(incomplete, 'config', 'extensions.partialClone', 'origin')
            self.git(incomplete, 'config', 'remote.origin.promisor', 'true')
            self.git(incomplete, 'config', 'remote.origin.partialCloneFilter', 'blob:none')
            tip_raw = self.git(origin, 'cat-file', 'commit', tip).stdout
            self.assertEqual(self.git(incomplete, 'hash-object', '-w', '-t', 'commit',
                                      '--stdin', input=tip_raw).stdout.decode().strip(), tip)
            self.git(incomplete, 'update-ref', 'refs/heads/main', tip)
            self.assertNotEqual(self.git(incomplete, '--no-lazy-fetch', 'cat-file',
                                         '-e', parent, check=False).returncode, 0)
            before = self.object_snapshot(incomplete)
            for ref in (parent, 'HEAD'):
                with self.subTest(algorithm=algorithm, ref=ref):
                    run, events = self.audit(incomplete, '--ref', ref)
                    self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
                    self.assertEqual(run.stdout, '')
                    self.assert_no_transport(events)
                    self.assertEqual(self.object_snapshot(incomplete), before)
            # Git's normal traversal may reject a missing parent even online.
            # A separate explicit object read proves the promisor can supply it.
            trace = self.root / ('missing-control-' + algorithm + '.jsonl')
            control = subprocess.run(['git', '-C', str(incomplete), 'cat-file',
                                      'commit', parent], capture_output=True,
                                     env=dict(self.env, GIT_TRACE2_EVENT=str(trace)))
            self.assertEqual(control.returncode, 0, control.stderr)
            events = [json.loads(line) for line in trace.read_text().splitlines()]
            self.assertIn('fetch', [e.get('name') for e in events
                                    if e.get('event') == 'cmd_name'])
            self.assertNotEqual(self.object_snapshot(incomplete), before)
            run, events = self.audit(incomplete)
            self.assert_offline_success(run, events, [parent, tip])

    def test_shallow_requires_explicit_permission_even_offline(self):
        self.require_offline()
        origin, _, tip, _, _ = self.make_origin('sha1')
        shallow = self.root / 'shallow'
        self.git(self.root, 'clone', '--depth', '1', origin.as_uri(), str(shallow))
        run, events = self.audit(shallow)
        self.assertEqual(run.returncode, 2)
        self.assertEqual(run.stdout, '')
        self.assertIn('shallow repository', run.stderr)
        self.assert_no_transport(events)
        run, events = self.audit(shallow, '--allow-shallow')
        self.assert_offline_success(run, events, [tip], shallow=True)

    @unittest.skipIf(os.name != 'posix', 'POSIX executable shim fixture')
    def test_unsupported_flag_fails_closed_no_retry(self):
        origin, _, _, _, _ = self.make_origin('sha1')
        shim = self.root / 'shim'
        shim.mkdir()
        binary = shim / 'git'
        invocations = self.root / 'calls'
        real = shutil.which('git')
        binary.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> ' + shlex.quote(str(invocations))
                          + '\nfor arg do\n if [ "$arg" = --no-lazy-fetch ]; then\n'
                          + "  echo 'unknown option: --no-lazy-fetch' >&2\n  exit 129\n fi\ndone\n"
                          + 'exec ' + shlex.quote(real) + ' "$@"\n')
        binary.chmod(0o700)
        env = dict(self.env, PATH=str(shim) + os.pathsep + self.env['PATH'])
        run, _ = self.audit(origin, env=env)
        self.assertEqual(run.returncode, 2)
        self.assertEqual(run.stdout, '')
        self.assertIn('unknown option: --no-lazy-fetch', run.stderr)
        self.assertEqual(len(invocations.read_text().splitlines()), 1)
        self.assertIn('--no-lazy-fetch', invocations.read_text())
        run, _ = self.audit(origin, offline=False, env=env)
        self.assertEqual(run.returncode, 0, run.stderr)


if __name__ == '__main__':
    unittest.main()
