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


def git(repo, *args, env, offline=False):
    # Prevent local git replace refs from silently altering the history examined.
    # An unsupported global flag fails before Git enters a repository, rather
    # than silently relying on an environment variable older Git may ignore.
    options = ['--no-replace-objects']
    if offline:
        options.append('--no-lazy-fetch')
    result = subprocess.run(['git', *options, '-C', repo, *args],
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


def check_history_layout(repo, env, *, offline=False):
    # Git knows where shared metadata lives for bare and linked worktrees.
    raw = git(repo, 'rev-parse', '--is-shallow-repository', '--git-path',
              'info/grafts', env=env, offline=offline)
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
          first_parent=False, allow_shallow=False, date_field='committer', offline=False):
    if date_field not in ('author', 'committer'):
        raise ValueError("date_field must be author or committer")
    if since is not None and until is not None and since >= until:
        raise ValueError('--since must precede --until')
    # git -C does not override GIT_DIR. Use the selected path consistently for
    # the shallow check, ref resolution and traversal, even inside a Git hook.
    env = {key: value for key, value in os.environ.items()
           if key.upper() not in GIT_REPO_ENV
           and not key.upper().startswith(('GIT_CONFIG_KEY_', 'GIT_CONFIG_VALUE_'))}
    if offline:
        # Defense in depth: deny every Git transport if a command attempts one.
        # This is not a general network sandbox for the Git executable.
        env['GIT_ALLOW_PROTOCOL'] = ''
    shallow = check_history_layout(repo, env, offline=offline)
    if shallow and not allow_shallow:
        raise ValueError('shallow repository: fetch full history or use --allow-shallow')
    sha = git(repo, 'rev-parse', '--verify', '--end-of-options',
              ref + '^{commit}', env=env, offline=offline).strip().decode('ascii')
    # Filter after traversal rather than --since, which can prune nonmonotonic history.
    date_placeholder = '%at' if date_field == 'author' else '%ct'
    args = ['log', '--no-show-signature', '--no-notes', '--no-decorate', '--encoding=UTF-8',
            '-z', f'--format=%H%x00%an%x00%ae%x00{date_placeholder}%x00%B']
    # Raw %an/%ae do not require a mailmap. In offline mode, skip the
    # otherwise implicit mailmap lookup, which can need omitted trees/blobs.
    if offline:
        args.append('--no-mailmap')
    if first_parent:
        args.append('--first-parent')
    raw = git(repo, *args, sha, '--', env=env, offline=offline)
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
    result = {'ref': ref, 'resolved_commit': sha, 'count': len(matched), 'commits': matched,
            'shallow': shallow, 'history_complete': not shallow, 'first_parent': first_parent,
            'filters': {'date_field': date_field, 'author': author, 'since_epoch': since, 'until_epoch': until, 'message': message}}
    if offline:
        result['offline'] = True
    return result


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
    parser.add_argument('--offline', action='store_true',
                        help='disable Git lazy object fetching; requires Git supporting --no-lazy-fetch')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    try:
        result = count(args.repo, args.ref, args.author, args.since, args.until, args.message,
                       args.first_parent, args.allow_shallow, args.date_field, offline=args.offline)
    except (ValueError, OSError) as exc:
        parser.exit(2, f'git-scope: {exc}\n')
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        if result['shallow']:
            print('warning: shallow history; count may be incomplete', file=sys.stderr)
        print(result['count'])
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
