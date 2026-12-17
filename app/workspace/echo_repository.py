"""Read-only, source-scoped access to the real Echo development repository.

Uses real commit objects and the real index/worktree, without loading repository
config, hooks, credentials, other refs, or unrelated files. No synthetic commits.
"""
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tempfile

OID = re.compile(r'[0-9a-f]{40}|[0-9a-f]{64}')
REV = re.compile(r'(?:HEAD|[0-9a-f]{7,64})(?:[~^][0-9]*)*')
PACK = re.compile(r'pack-[0-9a-f]{40,64}\.(?:pack|idx|rev)')


def path_allowed(value, paths):
    if not isinstance(value, str) or not value or value.startswith(('/', ':')):
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return False
    if any(ch in value for ch in ('\\', '*', '?', '[')):
        return False
    parts = value.split('/')
    if any(not x or x in ('.', '..') for x in parts):
        return False
    return any(value == root or value.startswith(root + '/') for root in paths)


def metadata(repo):
    marker = repo / '.git'
    if marker.is_file():
        value = marker.read_text().strip()
        if not value.startswith('gitdir: '):
            raise ValueError('Invalid development Git directory')
        gitdir = (repo / value[8:]).resolve()
    else:
        gitdir = marker.resolve()
    common = gitdir
    if (gitdir / 'commondir').is_file():
        common = (gitdir / (gitdir / 'commondir').read_text().strip()).resolve()
    head = (gitdir / 'HEAD').read_text().strip()
    if head.startswith('ref: '):
        ref = head[5:]
        if not ref.startswith('refs/heads/') or '..' in ref or '\\' in ref:
            raise ValueError('Invalid development HEAD')
        target = common / ref
        if target.is_file():
            oid = target.read_text().strip()
        else:
            oid = ''
            for line in (common / 'packed-refs').read_text().splitlines():
                parts = line.split(' ', 1)
                if len(parts) == 2 and parts[1] == ref:
                    oid = parts[0]
                    break
    else:
        oid = head
    if not OID.fullmatch(oid):
        raise ValueError('Development HEAD is unavailable')
    return gitdir, common, oid


def build_view(view, gitdir, common, oid):
    (view / 'objects/pack').mkdir(parents=True)
    (view / 'refs').mkdir()
    (view / 'HEAD').write_text(oid + '\n')
    (view / 'config').write_text('[core]\nrepositoryformatversion = 0\nbare = false\n')
    # Do not expose other refs or inherit config/alternates. AppleDouble sidecars
    # are not Git indexes and must never be treated as pack files.
    for entry in os.scandir(common / 'objects'):
        if re.fullmatch('[0-9a-f]{2}', entry.name) and entry.is_dir(follow_symlinks=False):
            (view / 'objects' / entry.name).symlink_to(entry.path, target_is_directory=True)
    for entry in os.scandir(common / 'objects/pack'):
        if PACK.fullmatch(entry.name) and entry.is_file(follow_symlinks=False):
            (view / 'objects/pack' / entry.name).symlink_to(entry.path)
    for entry in os.scandir(view / 'objects/pack'):
        if entry.name.startswith('._pack-') and PACK.fullmatch(entry.name[2:]):
            os.unlink(entry.path)
    for entry in os.scandir(gitdir):
        if entry.name == 'index' and entry.is_file(follow_symlinks=False):
            shutil.copyfile(entry.path, view / 'index')
        elif entry.name.startswith('sharedindex.') and re.fullmatch('sharedindex\.[0-9a-f]{40,64}', entry.name):
            shutil.copyfile(entry.path, view / entry.name)


def command(operation, args, paths):
    """Return explicit builtin argv and commit revisions requiring ancestry checks."""
    if not isinstance(args, (list, tuple)) or not all(isinstance(x, str) for x in args):
        raise ValueError('Arguments must be a list of strings')
    if not isinstance(paths, (list, tuple)) or not all(isinstance(x, str) for x in paths):
        raise ValueError('Paths must be a list of strings')
    before, selected = list(args), list(paths)
    if '--' in before:
        split = before.index('--')
        selected = before[split + 1:] or list(paths)
        before = before[:split]
        if not all(path_allowed(x, paths) for x in selected):
            raise ValueError('Paths must be within the published source scope')
    revisions = []
    if operation == 'status':
        if any(x not in ('--short', '-s', '--porcelain', '--porcelain=v1') for x in before):
            raise ValueError('echo status supports --short/--porcelain and source paths after --')
        return ['status', '--short', '--untracked-files=normal', '--ignore-submodules=all', '--'] + selected, revisions
    if operation in ('diff', 'log'):
        options = []
        i = 0
        while i < len(before):
            value = before[i]
            if REV.fullmatch(value):
                revisions.append(value); options.append(value)
            elif operation == 'diff' and (value in ('--cached', '--staged', '--stat', '--name-only', '--name-status', '--numstat') or re.fullmatch(r'--unified=[0-9]+|-U[0-9]+', value)):
                options.append(value)
            elif operation == 'log' and value in ('--oneline', '--stat', '--name-only', '--name-status'):
                if value != '--oneline': options.append(value)
            elif operation == 'log' and re.fullmatch(r'--max-count=[0-9]+|-[0-9]+', value):
                options.append(value)
            elif operation == 'log' and value in ('-n', '--max-count') and i + 1 < len(before) and re.fullmatch(r'[0-9]+', before[i + 1]):
                options += [value, before[i + 1]]; i += 1
            else:
                raise ValueError('Unsupported source-read option; use diff/log revisions and source paths after --')
            i += 1
        if len(revisions) > (2 if operation == 'diff' else 1):
            raise ValueError('Too many revisions')
        fixed = ['--no-ext-diff', '--no-textconv', '--ignore-submodules=all']
        if operation == 'log':
            fixed += ['--format=%H %s']
            if not any(x.startswith(('-n', '--max-count')) or re.fullmatch('-[0-9]+', x) for x in options): fixed += ['-n', '20']
        return [operation] + options + fixed + ['--'] + selected, revisions
    if operation == 'show':
        if len(before) != 1 or ':' not in before[0]:
            raise ValueError('Use show with one REV:source/path argument, e.g. HEAD:app/server.ep')
        rev, path = before[0].split(':', 1)
        if not REV.fullmatch(rev) or not path_allowed(path, paths):
            raise ValueError('show requires an ancestor revision and a source-scoped path')
        return ['show', '--no-ext-diff', '--no-textconv', rev + ':' + path], [rev]
    if operation == 'ls-files':
        if before: raise ValueError('Use operation ls-files and arguments ["--","app/memory"]. Omit the subcommand from arguments. This target accepts path filters only; read the returned listing to count files.')
        return ['ls-files', '--cached', '--'] + selected, revisions
    if operation == 'rev-parse':
        if before != ['HEAD']: raise ValueError('echo rev-parse supports HEAD')
        return ['rev-parse', '--verify', 'HEAD'], revisions
    raise ValueError('echo is the real read-only source repository: use status, diff, log, show, ls-files or rev-parse HEAD. Use a workspace clone for ordinary Git writes; use the existing RSI pipeline for protected Echo changes.')


def run(argv, profile, runtime, compiler, workspace):
    config = json.loads(Path(__file__).with_name('echo_repository.json').read_text())
    repo = Path(config['repository']).resolve()
    paths = config['paths']
    if argv[:3] != ['--no-pager', '-C', 'echo'] or len(argv) < 4:
        raise ValueError('Invalid echo repository target')
    operation, revisions = command(argv[3], argv[4:], paths)
    gitdir, common, oid = metadata(repo)
    ws_tmp = Path(workspace) / '.echo-tmp'
    scratch = ws_tmp if ws_tmp.parent.is_dir() else Path(config['scratch_root'])
    scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='read-', dir=scratch) as temporary:
        view = Path(temporary)
        build_view(view, gitdir, common, oid)
        quote = json.dumps
        additions = '\n(allow file-read* (subpath ' + quote(str(common / 'objects')) + ') (subpath ' + quote(str(view)) + '))\n'
        for value in [repo / x for x in paths]:
            additions += '(allow file-read* (subpath ' + quote(str(value)) + '))\n'
        additions += '(allow file-read-data (literal ' + quote(str(repo)) + '))\n'
        additions += '(allow file-read-metadata (path-ancestors ' + quote(str(repo)) + ') (literal ' + quote(str(repo)) + '))\n'
        # getcwd is evaluated in the conversation workspace, never a protected
        # ancestor. Only the worktree root listing is needed for scoped status;
        # no access to files outside the approved source paths is added.
        runner = ['/usr/bin/sandbox-exec', '-D', 'ECHO_RUNTIME=' + runtime, '-D', 'ECHO_ERNOS_RUNTIME=' + compiler,
                  '-D', 'ECHO_WORKSPACE=' + workspace, '-D', 'ECHO_EXECUTABLE=/Library/Developer/CommandLineTools/usr/bin/git', '-p', profile + additions,
                  '--', '/Library/Developer/CommandLineTools/usr/bin/git', '--no-pager', '--git-dir=' + str(view), '--work-tree=' + str(repo)]
        env = dict(os.environ, HOME=str(view), GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null',
                   GIT_ATTR_NOSYSTEM='1', GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0',
                   GIT_NO_REPLACE_OBJECTS='1', DEVELOPER_DIR='/Library/Developer/CommandLineTools')
        for revision in revisions:
            check = subprocess.run(runner + ['merge-base', '--is-ancestor', revision, 'HEAD'], env=env,
                                   cwd=workspace, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if check.returncode != 0:
                raise ValueError('Revision must be an ancestor of the current development HEAD')
        return subprocess.call(runner + operation, env=env, cwd=workspace)
