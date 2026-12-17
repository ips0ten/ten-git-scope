"""Git text filters must not manufacture matches by replacing invalid bytes."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CLI = Path(__file__).resolve().parents[1] / 'git_scope.py'

class TextEncodingTests(unittest.TestCase):
    def test_query_relevant_text_only(self):
        for fmt in ('sha1', 'sha256'):
            with self.subTest(object_format=fmt), tempfile.TemporaryDirectory() as folder:
                def git(*args, raw=None):
                    return subprocess.check_output(['git', '-C', folder, *args], input=raw).strip()
                git('init', '-q', '--object-format=' + fmt)
                tree = git('mktree', raw=b'')

                def commit(name, body, encoding=None, stamp=1767225600):
                    date = str(stamp).encode()
                    raw = (b'tree ' + tree + b'\nauthor ' + name + b' <writer@example.test> ' + date
                           + b' +0000\ncommitter Writer <writer@example.test> ' + date + b' +0000\n')
                    if encoding:
                        raw += b'encoding ' + encoding + b'\n'
                    return git('hash-object', '-t', 'commit', '-w', '--stdin',
                               raw=raw + b'\n' + body + b'\n').decode('ascii')

                bad_body = commit(b'Writer', b'prep\xff', b'UTF-8')
                bad_author = commit(b'Writer\xff', b'plain', b'UTF-8')
                real_replacement = commit('Writer\ufffd'.encode(), 'prep\ufffd'.encode())
                legacy = commit(b'Andr\xe9', b'caf\xe9', b'ISO-8859-1')
                self.assertIn(b'prep\xff', git('show', '-s', '--encoding=UTF-8', '--format=%B', bad_body))
                self.assertIn(b'caf\xc3\xa9', git('show', '-s', '--encoding=UTF-8', '--format=%B', legacy))

                def query(ref, *args, count=None, bad_field=None):
                    result = subprocess.run([sys.executable, str(CLI), '--repo', folder,
                                             '--ref', ref, '--json', *args], capture_output=True)
                    if bad_field:
                        self.assertEqual(result.returncode, 2, result)
                        self.assertEqual(result.stdout, b'')
                        self.assertIn(b'invalid UTF-8', result.stderr)
                        self.assertIn(bad_field.encode(), result.stderr)
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(json.loads(result.stdout)['count'], count)

                query(bad_body, '--message', '\ufffd', bad_field='message')
                query(bad_author, '--author', '\ufffd', bad_field='author identity')
                query(real_replacement, '--message', '\ufffd', '--author', '\ufffd', count=1)
                query(legacy, '--message', 'café', '--author', 'André', count=1)
                query(bad_body, '--since', '2025-01-01T00:00:00Z', count=1)
                query(bad_body, '--since', '2027-01-01T00:00:00Z', '--message', '\ufffd', count=0)
                query(bad_body, '--author', 'writer', count=1)
                query(bad_author, '--message', 'plain', count=1)
                query(bad_body, '--author', 'other', '--message', '\ufffd', count=0)
