"""Count Git commits within an explicit, reproducible scope."""
import argparse
from datetime import datetime
import json
import os
import stat
import subprocess
import sys


# Repository-local overrides from Git's "rev-parse --local-env-vars", plus
# repository namespace and quarantine context. Global config and the rest of
# the process environment still apply.
GIT_REPO_ENV = frozenset({
    'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_COMMON_DIR', 'GIT_CONFIG',
    'GIT_CONFIG_COUNT', 'GIT_CONFIG_PARAMETERS', 'GIT_DIR', 'GIT_GRAFT_FILE',
    'GIT_IMPLICIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_NAMESPACE',
    'GIT_NO_REPLACE_OBJECTS', 'GIT_OBJECT_DIRECTORY', 'GIT_PREFIX',
    'GIT_QUARANTINE_PATH', 'GIT_REPLACE_REF_BASE', 'GIT_SHALLOW_FILE',
    'GIT_WORK_TREE',
})


def git(repo, *args, env):
    # Prevent local git replace refs from silently altering the history examined.
    result = subprocess.run(['git', '--no-replace-objects', '-C', repo, *args],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            check=False, env=env)
    if result.returncode:
        raise ValueError(result.stderr.decode('utf-8', 'replace').strip() or 'Git failed')
    return result.stdout


def instant(value):
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError('timezone required')
        return parsed.timestamp()
    except (ValueError, OverflowError, OSError) as exc:
        raise argparse.ArgumentTypeError('use an ISO 8601 timestamp with timezone, e.g. 2026-01-01T00:00:00Z') from exc


def check_history_layout(repo, env):
    # Git knows where shared metadata lives for bare and linked worktrees.
    raw = git(repo, 'rev-parse', '--is-shallow-repository', '--git-path',
              'info/grafts', env=env)
    shallow, _, graft_path = raw.partition(b'\n')
    shallow = shallow.rstrip(b'\r')
    graft_path = graft_path.rstrip(b'\r\n')
    if shallow not in (b'true', b'false') or not graft_path:
        raise ValueError('could not determine Git repository history layout')
    path = os.path.join(repo, os.fsdecode(graft_path))
    try:
        graft = os.stat(path)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(graft.st_mode) or graft.st_size:
            raise ValueError('legacy Git grafts are not supported; refusing an ambiguous history count')
    return shallow == b'true'


def count(repo, ref='HEAD', author=None, since=None, until=None, message=None,
          first_parent=False, allow_shallow=False, date_field='committer'):
    if date_field not in ('author', 'committer'):
        raise ValueError("date_field must be author or committer")
    if since is not None and until is not None and since >= until:
        raise ValueError('--since must precede --until')
    # git -C does not override GIT_DIR. Use the selected path consistently for
    # the shallow check, ref resolution and traversal, even inside a Git hook.
    env = {key: value for key, value in os.environ.items()
           if key.upper() not in GIT_REPO_ENV
           and not key.upper().startswith(('GIT_CONFIG_KEY_', 'GIT_CONFIG_VALUE_'))}
    shallow = check_history_layout(repo, env)
    if shallow and not allow_shallow:
        raise ValueError('shallow repository: fetch full history or use --allow-shallow')
    sha = git(repo, 'rev-parse', '--verify', '--end-of-options',
              ref + '^{commit}', env=env).strip().decode('ascii')
    # Filter after traversal rather than --since, which can prune nonmonotonic history.
    date_placeholder = '%at' if date_field == 'author' else '%ct'
    args = ['log', '--no-show-signature', '--no-notes', '--no-decorate', '--encoding=UTF-8',
            '-z', f'--format=%H%x00%an%x00%ae%x00{date_placeholder}%x00%B']
    if first_parent:
        args.append('--first-parent')
    raw = git(repo, *args, sha, '--', env=env)
    fields = raw.split(b'\0')
    if fields[-1] != b'':
        raise ValueError('unexpected unterminated Git log')
    fields.pop()
    if len(fields) % 5:
        raise ValueError('unexpected Git log format; refusing partial count')
    matched = []
    for i in range(0, len(fields), 5):
        oid, name, email, stamp, body = [v.decode('utf-8', 'replace') for v in fields[i:i+5]]
        t = int(stamp)
        if author is not None and author.casefold() not in f'{name} <{email}>'.casefold():
            continue
        if since is not None and t < since:
            continue
        if until is not None and t >= until:
            continue
        if message is not None and message.casefold() not in body.casefold():
            continue
        matched.append(oid)
    return {'ref': ref, 'resolved_commit': sha, 'count': len(matched), 'commits': matched,
            'shallow': shallow, 'history_complete': not shallow, 'first_parent': first_parent,
            'filters': {'date_field': date_field, 'author': author, 'since_epoch': since, 'until_epoch': until, 'message': message}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', default=os.getcwd())
    parser.add_argument('--ref', default='HEAD')
    parser.add_argument('--author', help='case-insensitive literal substring in raw author name/email')
    parser.add_argument('--date-field', choices=('committer', 'author'), default='committer',
                        help='timestamp used by date filters (default: committer)')
    parser.add_argument('--since', type=instant, help='inclusive timestamp in selected date field')
    parser.add_argument('--until', type=instant, help='exclusive timestamp in selected date field')
    parser.add_argument('--message', help='case-insensitive literal substring in commit message')
    parser.add_argument('--first-parent', action='store_true')
    parser.add_argument('--allow-shallow', action='store_true')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    try:
        result = count(args.repo, args.ref, args.author, args.since, args.until, args.message,
                       args.first_parent, args.allow_shallow, args.date_field)
    except (ValueError, OSError) as exc:
        parser.exit(2, f'git-scope: {exc}\n')
    if args.json:
        # This is a UTF-8 wire format, independent of the terminal's text encoding.
        # Encode the complete document first so invalid arguments never emit partial JSON.
        try:
            payload = (json.dumps(result, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        except UnicodeEncodeError:
            parser.exit(2, 'git-scope: --json requires Unicode ref and filter arguments\n')
        sys.stdout.buffer.write(payload)
    else:
        if result['shallow']:
            print('warning: shallow history; count may be incomplete', file=sys.stderr)
        print(result['count'])
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
