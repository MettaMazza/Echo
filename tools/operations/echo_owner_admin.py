#!/usr/bin/python3 -I
"""Local owner's delegated Echo administration. No shell or arbitrary command verb."""
import fcntl, hashlib, json, os, pathlib, pwd, re, shutil, stat, subprocess, sys, tempfile, time

P = pathlib.Path
ROOT = P('/Library/Application Support/EchoRSI')
HOME = ROOT / 'administration'
ENV = {'PATH': '/usr/bin:/bin:/usr/sbin:/sbin', 'HOME': '/var/root'}
SERVICES = (
    'web', 'agent', 'activity', 'queue_controls', 'gateway', 'actions',
    'interaction_ack', 'rsi-controller', 'tool-registry', 'self-monitor',
    'primary', 'embedding', 'omni', 'speech', 'proxy',
)
BIN_ARTIFACTS = ('rsi_controller', 'rsi_service', 'rsi_health', 'rsi_acceptance', 'rsi_initialize', 'qualification_probe')
DEFAULT_MAX_BYTES = 64 * 1024 * 1024


def fail(message):
    raise RuntimeError(message)


def _read_fd_bounded(fd, max_bytes):
    with os.fdopen(fd, 'rb') as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            fail('Not a regular file')
        data = f.read(max_bytes + 1)
        if len(data) > max_bytes:
            fail('File exceeds maximum allowed size')
        return data


def regular(path, max_bytes=DEFAULT_MAX_BYTES):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    return _read_fd_bounded(fd, max_bytes)


def open_stage(stage_path, expected_uid=None):
    if not isinstance(stage_path, str) or not stage_path or '\x00' in stage_path:
        fail('Invalid stage path')
    stage = P(stage_path)
    if not stage.is_absolute() or stage.resolve() != stage:
        fail('Package must be canonical and absolute')
    if expected_uid is None:
        expected_uid = int(os.environ['SUDO_UID'])
    dir_fd = os.open(str(stage), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        st = os.fstat(dir_fd)
        if not stat.S_ISDIR(st.st_mode):
            fail('Package stage is not a directory')
        if st.st_uid != expected_uid:
            fail('Package must be owned by the authorized local user')
        if st.st_mode & 0o022:
            fail('Package must not be writable by other accounts')
        return stage, dir_fd
    except Exception:
        os.close(dir_fd)
        raise


def regular_at(dir_fd, rel, max_bytes=DEFAULT_MAX_BYTES):
    if not isinstance(rel, str) or not rel or '\x00' in rel:
        fail('Invalid relative package path')
    p = P(rel)
    if p.is_absolute() or '..' in p.parts or '.' in p.parts or any(not part for part in p.parts):
        fail('Indirect package path')
    cur_fd = dir_fd
    opened_fds = []
    try:
        for part in p.parts[:-1]:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=cur_fd)
            opened_fds.append(nxt)
            cur_fd = nxt
        leaf_fd = os.open(p.parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=cur_fd)
        return _read_fd_bounded(leaf_fd, max_bytes)
    finally:
        for fd in reversed(opened_fds):
            os.close(fd)


def publish_at(dir_fd, name, data):
    if not isinstance(name, str) or not name or '/' in name or '\x00' in name or name in ('.', '..'):
        fail('Invalid publish target name')
    tmp_name = f'.echo-admin-{os.getpid()}-{os.urandom(8).hex()}'
    fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644, dir_fd=dir_fd)
    moved = False
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, 0o644, dir_fd=dir_fd, follow_symlinks=False) if os.chmod in os.supports_dir_fd else None
        os.replace(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        moved = True
    finally:
        if not moved:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass


def publish(directory, name, data):
    dir_fd = os.open(str(directory), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        publish_at(dir_fd, name, data)
    finally:
        os.close(dir_fd)


def validate_receipt_path(receipt, work_dir=None):
    if not isinstance(receipt, str) or not receipt or '\x00' in receipt:
        fail('Invalid receipt path')
    work = P(work_dir) if work_dir is not None else (HOME / 'work')
    rp = P(receipt)
    if not rp.is_absolute() or '..' in rp.parts:
        fail('Receipt path must be absolute and canonical')
    if rp.is_symlink() or rp.is_dir():
        fail('Receipt path must be a regular file target')
    work_resolved = work.resolve()
    parent = rp.parent
    if parent.is_symlink():
        fail('Receipt parent cannot be a symlink')
    if parent == work or parent == work_resolved:
        pass
    elif parent.parent == work or parent.parent == work_resolved:
        if parent.parent.is_symlink():
            fail('Receipt work root cannot be a symlink')
        if not re.fullmatch(r'package-[A-Za-z0-9._-]+', parent.name):
            fail('Receipt package directory is outside allowed naming')
    else:
        fail('Receipt path must reside under Echo administration work directory')
    if parent.resolve() != work_resolved and parent.parent.resolve() != work_resolved:
        fail('Receipt path escapes Echo administration work directory')
    if not re.fullmatch(r'[A-Za-z0-9._-]+\.json', rp.name):
        fail('Invalid receipt filename')
    return rp


def service(verb, name):
    if name not in SERVICES:
        fail('Unknown Echo service')
    target = 'system/local.echo.' + name
    if verb == 'status':
        return subprocess.run(['/bin/launchctl', 'print', target], env=ENV).returncode
    if verb == 'stop':
        args = ['/bin/launchctl', 'bootout', target]
    elif verb == 'start':
        args = ['/bin/launchctl', 'bootstrap', 'system', str(ROOT / 'launchd' / ('local.echo.' + name + '.plist'))]
    else:
        args = ['/bin/launchctl', 'kickstart', '-k', target]
    return subprocess.run(args, env=ENV).returncode


def prepare(stage_arg):
    stage, stage_fd = open_stage(stage_arg)
    snapshot = None
    try:
        raw = regular_at(stage_fd, 'package.json', max_bytes=4 * 1024 * 1024)
        spec = json.loads(raw)
        if not isinstance(spec, dict):
            fail('Invalid package specification')
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,100}', str(spec.get('release', ''))):
            fail('Invalid release name')
        runtime = P(spec['runtime'])
        config = json.loads(regular(HOME / 'policy.json'))
        if str(runtime) != config['runtime']:
            fail('Different Echo runtime')
        for key in ('vault_root', 'spool_root'):
            if key in spec and spec[key] not in config['storage_roots']:
                fail('Unregistered Echo storage root')
        if spec.get('mail_installation') and spec['mail_installation']['mail_root'] not in config['storage_roots']:
            fail('Unregistered Echo mailbox root')
        snapshot = P(tempfile.mkdtemp(prefix='package-', dir=str(HOME / 'work')))

        def copy_rel(rel, pin=None):
            data = regular_at(stage_fd, rel)
            if pin and hashlib.sha256(data).hexdigest() != pin:
                fail('Package hash mismatch: ' + rel)
            dst = snapshot / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(data)
            dst.chmod(0o444)

        for rel, pin in spec['files'].items():
            p = P(rel)
            if p.is_absolute() or '..' in p.parts or rel in ('', '.') or not re.fullmatch(r'[A-Za-z0-9_./-]+', rel):
                fail('Invalid release path')
            if len(p.parts) == 1 and rel not in config['artifacts'] and rel != 'client.js':
                fail('Unknown application artifact')
            if len(p.parts) > 1 and p.parts[0] not in ('app', 'tests', 'assets'):
                fail('Unknown application directory')
            copy_rel('files/' + rel, pin)
        if not set(spec['executables']).issubset(set(spec['files']) & set(config['artifacts'])):
            fail('Invalid executable set')
        copy_rel('test-receipt.json')
        for key, module in [
            ('tool_installation', 'tool_installation.py'),
            ('research_catalog', 'research_installation.py'),
            ('mail_installation', 'gmail_installation.py'),
            ('self_monitor', 'self_monitor_installation.py'),
        ]:
            if spec.get(key):
                trusted = regular(HOME / module)
                if hashlib.sha256(trusted).hexdigest() != spec[key]['module_sha256']:
                    fail('Installer module is not enrolled')
                (snapshot / module).write_bytes(trusted)
        if spec.get('research_catalog'):
            copy_rel('research-catalog.json', spec['research_catalog']['sha256'])
        if spec.get('tool_installation'):
            settings = spec['tool_installation']
            copy_rel('tool-fixture/package.json', settings['fixture_manifest_sha256'])
            fixture = json.loads((snapshot / 'tool-fixture/package.json').read_bytes())
            expected = {
                'tool_registration_controller', 'tool_registry_check',
                'test_registered_workflow', 'execute_guardian',
                'tool_behavior_probe', 'tool_behavior_probe.ep',
            }
            if set(fixture['files']) != expected:
                fail('Invalid tool fixture')
            for rel, item in fixture['files'].items():
                copy_rel('tool-fixture/' + rel, item['sha256'])
            trusted = regular(HOME / 'qualify-tool-registration.py')
            if hashlib.sha256(trusted).hexdigest() != settings['fixture_installer_sha256']:
                fail('Tool installer is not enrolled')
            (snapshot / 'tool-fixture/qualify-tool-registration.py').write_bytes(trusted)
        (snapshot / 'package.json').write_bytes(raw)
        shutil.copyfile(HOME / 'install-root.py', snapshot / 'install-root.py')
        shutil.copyfile(HOME / 'qol_notice.py', snapshot / 'qol_notice.py')
        return stage, stage_fd, snapshot
    except Exception:
        os.close(stage_fd)
        if snapshot is not None and snapshot.exists():
            shutil.rmtree(snapshot, ignore_errors=True)
        raise


def private_json(path, value):
    private_bytes(path, json.dumps(value, sort_keys=True).encode())


def private_bytes(path, data):
    fd, tmp = tempfile.mkstemp(prefix='.owner-pin-', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def owner_pin_recover():
    record = HOME / 'owner-pin-update.json'
    if not record.exists():
        return
    tx = json.loads(regular(record))
    if tx.get('state') != 'pending':
        return
    receipt_path = validate_receipt_path(tx.get('receipt', ''))
    active = json.loads(regular(ROOT / 'releases/active.json'))
    source = P(active['source_root'])
    matches = lambda pins: all(hashlib.sha256(regular(source / name)).hexdigest() == pin for name, pin in pins.items())
    if matches(tx['new_pins']):
        which, state = 'new', 'committed'
    elif matches(tx['old_pins']):
        which, state = 'old', 'rolled-back'
    else:
        fail('Active protected source differs from both owner-update baselines')
    for name in ('acceptance', 'pipeline'):
        path = ROOT / 'config' / (name + '.json')
        current = json.loads(regular(path))
        if name == 'pipeline' and which == 'new':
            if (current.get('acceptance_spec') != tx['new_pipeline']['acceptance_spec']
                    or current.get('acceptance_spec_sha256') != tx['new_pipeline']['acceptance_spec_sha256']):
                fail('Committed pipeline acceptance reference changed')
            continue
        if current not in (tx['old_' + name], tx['new_' + name]):
            fail('Owner configuration changed during pin update')
        private_bytes(path, bytes.fromhex(tx[which + '_' + name + '_bytes']))
    tx['state'] = state
    private_json(record, tx)
    private_json(receipt_path, tx)


def owner_pin_prepare(snapshot):
    spec = json.loads(regular(snapshot / 'package.json'))
    active_bytes = regular(ROOT / 'releases/active.json')
    if hashlib.sha256(active_bytes).hexdigest() != spec['active_sha256']:
        fail('Active release changed before owner pin update')
    active = json.loads(active_bytes)
    source = P(active['source_root'])
    old = json.loads(regular(ROOT / 'config/acceptance.json'))
    new = json.loads(json.dumps(old))
    old_pins, new_pins = {}, {}
    for entry in new.get('protected_sources', []):
        name = entry['path']
        if name not in spec['files']:
            continue
        if not name.startswith('app/') or '..' in P(name).parts:
            fail('Invalid protected source path')
        if hashlib.sha256(regular(source / name)).hexdigest() != entry['sha256']:
            fail('Installed source no longer matches its protected pin')
        replacement = hashlib.sha256(regular(snapshot / 'files' / name)).hexdigest()
        if replacement != spec['files'][name]:
            fail('Owner replacement differs from captured package')
        if replacement != entry['sha256']:
            old_pins[name] = entry['sha256']
            new_pins[name] = replacement
            entry['sha256'] = replacement
    if not old_pins:
        return False
    pipeline = json.loads(regular(ROOT / 'config/pipeline.json'))
    if pipeline.get('acceptance_spec') != str(ROOT / 'config/acceptance.json'):
        fail('Unexpected acceptance specification')
    if pipeline.get('acceptance_spec_sha256') != hashlib.sha256(regular(ROOT / 'config/acceptance.json')).hexdigest():
        fail('Acceptance specification pin changed')
    updated = dict(pipeline)
    updated['acceptance_spec_sha256'] = hashlib.sha256(json.dumps(new, sort_keys=True).encode()).hexdigest()
    receipt_path = validate_receipt_path(str(snapshot / 'owner-pin-update.json'))
    tx = dict(
        state='pending', old_acceptance=old, new_acceptance=new,
        old_pipeline=pipeline, new_pipeline=updated,
        old_pins=old_pins, new_pins=new_pins, receipt=str(receipt_path),
    )
    for name in ('acceptance', 'pipeline'):
        tx['old_' + name + '_bytes'] = regular(ROOT / 'config' / (name + '.json')).hex()
        tx['new_' + name + '_bytes'] = json.dumps(tx['new_' + name], sort_keys=True).encode().hex()
    private_json(HOME / 'owner-pin-update.json', tx)
    private_json(receipt_path, tx)
    private_json(ROOT / 'config/acceptance.json', new)
    private_json(ROOT / 'config/pipeline.json', updated)
    return True


def storage_device():
    import ctypes
    lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib')
    buf = ctypes.create_string_buffer(2168 * 256)
    count = lib.getfsstat(buf, len(buf), 2)
    if count < 0:
        fail('Cannot inspect cached mount table')
    for i in range(count):
        row = buf.raw[i * 2168:(i + 1) * 2168]
        mount = row[88:1112].split(b'\0', 1)[0].decode()
        if mount == '/Volumes/One Touch':
            device = row[1112:2136].split(b'\0', 1)[0].decode()
            if not re.fullmatch(r'/dev/disk[0-9]+s[0-9]+', device):
                fail('Unexpected Echo volume device')
            return device
    fail('Echo volume is not mounted; refusing to guess a device')


def recover_storage():
    device = storage_device()
    if not (ROOT / 'maintenance').exists():
        fail('Put Echo in maintenance before storage recovery')
    for command, timeout in [
        (['/sbin/umount', '-f', '/Volumes/One Touch'], 30),
        (['/usr/sbin/diskutil', 'mount', device], 60),
    ]:
        child = subprocess.Popen(command, env=ENV, start_new_session=True)
        try:
            code = child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            import signal
            os.killpg(child.pid, signal.SIGKILL)
            fail('Storage operation timed out; no further recovery attempted')
        if code:
            fail('Storage operation failed: ' + str(code))
    return 0


def maintenance(action):
    marker = ROOT / 'maintenance'
    if action == 'on':
        publish(ROOT, 'maintenance', b'Echo operator maintenance\n')
        return 0
    if action != 'off':
        fail('Unknown maintenance action')
    import urllib.request
    for port in (8080, 8081, 49675):
        with urllib.request.urlopen('http://127.0.0.1:' + str(port) + '/health', timeout=5) as response:
            if json.load(response).get('status') not in ('ok', 'ready'):
                fail('Echo service is not ready')
    storage_device()
    uid = json.loads(regular(HOME / 'policy.json'))['uid']
    account = pwd.getpwuid(uid)
    probe = (
        "import os,tempfile; fd,p=tempfile.mkstemp(prefix='echo-recovery-',"
        "dir='/Volumes/One Touch/Echo/evidence'); os.write(fd,b'recovery check');"
        " os.fsync(fd); os.close(fd); os.unlink(p)"
    )
    child = subprocess.Popen(
        ['/usr/bin/python3', '-I', '-c', probe], cwd='/Users/Shared', env=ENV,
        user=uid, group=account.pw_gid,
        extra_groups=os.getgrouplist(account.pw_name, account.pw_gid),
        start_new_session=True,
    )
    try:
        code = child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        import signal
        os.killpg(child.pid, signal.SIGKILL)
        fail('External storage check timed out; intake remains held')
    if code:
        fail('External storage check failed; intake remains held')
    marker.unlink(missing_ok=True)
    return 0


def diagnose_storage():
    expected_raw = None
    try:
        dev = storage_device()
        expected_raw = dev.replace('/dev/disk', '/dev/rdisk', 1)
    except RuntimeError:
        expected_raw = None
    rows = subprocess.check_output(['/bin/ps', '-axo', 'uid=,pid=,args='], text=True).splitlines()
    matches = []
    for row in rows:
        fields = row.strip().split()
        if len(fields) < 4 or fields[0] != '0':
            continue
        if fields[2] != '/System/Library/Filesystems/exfat.fs/Contents/Resources/./fsck_exfat':
            continue
        raw_dev = fields[-1]
        if expected_raw is not None:
            if raw_dev == expected_raw:
                matches.append(fields[1])
        elif re.fullmatch(r'/dev/rdisk[0-9]+s[0-9]+', raw_dev):
            matches.append(fields[1])
    if len(matches) != 1:
        fail('Expected exactly one root-owned existing Echo filesystem check')
    pid = matches[0]
    parent = HOME / 'diagnostics'
    parent.mkdir(mode=0o755, exist_ok=True)
    if parent.is_symlink() or parent.stat().st_uid != 0 or parent.stat().st_mode & 0o022:
        fail('Unprotected diagnostics directory')
    output = P(tempfile.mkdtemp(prefix='storage-', dir=str(parent)))
    results = {}
    commands = [
        ('disk-io.log', ['/usr/bin/fs_usage', '-w', '-f', 'diskio', '-t', '12', pid], 20),
        ('process-sample.log', ['/usr/bin/sample', pid, '1', '-file', str(output / 'sample.txt')], 10),
    ]
    for name, command, timeout in commands:
        with (output / name).open('w') as log:
            try:
                results[name] = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, env=ENV, timeout=timeout).returncode
            except subprocess.TimeoutExpired:
                results[name] = 'diagnostic-timeout'
    uid = json.loads(regular(HOME / 'policy.json'))['uid']
    gid = pwd.getpwuid(uid).pw_gid
    for file in output.iterdir():
        file.chmod(0o600)
        os.chown(file, uid, gid)
    os.chown(output, uid, gid)
    output.chmod(0o700)
    print(json.dumps({'repair_pid': int(pid), 'directory': str(output), 'results': results}))
    return 0


def wait_for_echo_idle(timeout_s=1800):
    import sqlite3, urllib.request
    journal = P('/Users/Shared/EchoData/discord-integration-20261020-123419/journal.sqlite')
    deadline = time.monotonic() + timeout_s
    announced = False
    while True:
        busy = []
        try:
            with sqlite3.connect('file:' + str(journal) + '?mode=ro', uri=True, timeout=5) as c:
                if c.execute("SELECT count(*) FROM discord_agent_jobs WHERE state='claimed'").fetchone()[0]:
                    busy.append('discord-claimed-job')
                if c.execute("SELECT count(*) FROM discord_outbox WHERE state='sending'").fetchone()[0]:
                    busy.append('discord-sending-outbox')
        except Exception:
            pass
        try:
            with urllib.request.urlopen('http://127.0.0.1:8080/slots', timeout=5) as f:
                if any(x.get('is_processing') for x in json.load(f)):
                    busy.append('llama-8080-processing')
        except Exception:
            pass
        if not busy:
            if announced:
                print('Echo turn finished; proceeding with bin update.', flush=True)
            return
        if time.monotonic() >= deadline:
            fail('Timed out waiting for Echo turn to finish: ' + ','.join(busy))
        if not announced:
            print('Waiting for active Echo turn to finish (' + ','.join(busy) + ')...', flush=True)
            announced = True
        time.sleep(2)


def update_bin(stage_dir):
    _stage, stage_fd = open_stage(stage_dir)
    try:
        spec = json.loads(regular_at(stage_fd, 'manifest.json', max_bytes=1024 * 1024))
        files = spec.get('files') if isinstance(spec, dict) else None
        if not isinstance(files, dict) or not files:
            fail('Empty bin manifest')
        staged = {}
        for name, pin in files.items():
            if name not in BIN_ARTIFACTS:
                fail('Unknown Echo bin artifact: ' + str(name))
            data = regular_at(stage_fd, 'bin/' + name)
            if hashlib.sha256(data).hexdigest() != pin:
                fail('Bin hash mismatch: ' + name)
            staged[name] = data
    finally:
        os.close(stage_fd)
    with (HOME / 'operation.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        wait_for_echo_idle()
        backups = HOME / 'bin-backups'
        backups.mkdir(mode=0o755, exist_ok=True)
        stamp = time.strftime('%Y%m%d-%H%M%S')
        need_restart = 'rsi_controller' in staged
        if need_restart:
            service('stop', 'rsi-controller')
        gid = ROOT.stat().st_gid
        for name, data in staged.items():
            target = ROOT / 'bin' / name
            if target.exists():
                shutil.copy2(target, backups / (name + '.' + stamp))
            fd, tmp = tempfile.mkstemp(prefix='.bin-upd-', dir=str(ROOT / 'bin'))
            try:
                with os.fdopen(fd, 'wb') as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                os.chown(tmp, 0, gid)
                os.chmod(tmp, 0o555)
                os.replace(tmp, target)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        if need_restart:
            rc = service('start', 'rsi-controller')
            if rc != 0:
                fail('Failed to start rsi-controller after update')
            time.sleep(2)
            if service('status', 'rsi-controller') != 0:
                fail('rsi-controller not running after update')
    print(json.dumps({'updated': sorted(staged), 'rsi_controller_restarted': need_restart}))
    return 0


def main():
    if os.geteuid() != 0 or os.environ.get('SUDO_UID') != str(json.loads(regular(HOME / 'policy.json'))['uid']):
        fail('Only the enrolled local owner can administer Echo')
    args = sys.argv[1:]
    if len(args) == 2 and args[0] == 'latency-policy':
        sys.path.insert(0, str(HOME))
        from inference_service_policy import operate
        return operate(args[1])
    if len(args) == 3 and args[0] == 'qol-flag':
        if args[1] not in ('me_file', 'recall_awareness', 'change_notices', 'disclaimer_flag') or args[2] not in ('on', 'off'):
            fail('Expected qol-flag <feature> on|off')
        path = ROOT / 'notices/qol.json'
        value = json.loads(regular(path))
        value[args[1]] = args[2] == 'on'
        publish(path.parent, path.name, json.dumps(value, sort_keys=True).encode())
        return subprocess.run(
            ['/usr/bin/python3', '-I', str(HOME / 'qol_notice.py'), '--kind', 'policy',
             '--summary', 'QoL ' + args[1] + ' ' + args[2],
             '--version', hashlib.sha256(regular(path)).hexdigest()],
            env=ENV,
        ).returncode
    if args == ['notice-refresh']:
        return subprocess.run(['/usr/bin/python3', '-I', str(HOME / 'qol_notice.py'), '--refresh-controller'], env=ENV, timeout=1).returncode
    if args and args[0] == 'notice':
        return subprocess.run(['/usr/bin/python3', '-I', str(HOME / 'qol_notice.py'), *args[1:]], env=ENV).returncode
    if args == ['status']:
        active = json.loads(regular(ROOT / 'releases/active.json'))
        print(json.dumps({
            'unattended': True,
            'source_root': active['source_root'],
            'commands': [
                'status', 'start <Echo service>', 'stop <Echo service>', 'restart <Echo service>',
                'storage-status', 'recover-storage', 'maintenance on|off', 'diagnose-storage',
                'check-package <directory>', 'deploy <directory>', 'deploy-owner <directory>', 'update-bin <directory>',
            ],
        }))
        return 0
    if len(args) == 2 and args[0] in ('start', 'stop', 'restart'):
        return service(args[0], args[1])
    if len(args) == 2 and args[0] == 'maintenance':
        return maintenance(args[1])
    if args == ['storage-status']:
        print(json.dumps({'mount': '/Volumes/One Touch', 'device': storage_device()}))
        return 0
    if args == ['recover-storage']:
        return recover_storage()
    if args == ['diagnose-storage']:
        return diagnose_storage()
    if len(args) == 2 and args[0] == 'update-bin':
        return update_bin(args[1])
    if len(args) != 2 or args[0] not in ('deploy', 'deploy-owner', 'check-package'):
        fail('Unsupported operation')
    with (HOME / 'operation.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        owner_pin_recover()
        _stage, stage_fd, snapshot = prepare(args[1])
        try:
            if args[0] == 'check-package':
                shutil.rmtree(snapshot, ignore_errors=True)
                print('PASS: pinned package captured; protected installer selected; no deployment performed.')
                return 0
            if args[0] == 'deploy-owner' and owner_pin_prepare(snapshot):
                service('restart', 'rsi-controller')
            control = snapshot / 'control'
            control.mkdir()
            proc = subprocess.Popen(
                ['/usr/bin/python3', '-I', str(snapshot / 'install-root.py'), str(snapshot), str(control)],
                cwd=str(snapshot), env=ENV,
            )
            last = None
            while proc.poll() is None:
                progress = control / 'progress.json'
                if progress.exists():
                    data = progress.read_bytes()
                    if data != last:
                        publish_at(stage_fd, 'progress.json', data)
                        last = data
                try:
                    decision = regular_at(stage_fd, 'decision.json', max_bytes=4095)
                    item = json.loads(decision)
                    if isinstance(item, dict) and item.get('decision') in ('proceed', 'abort'):
                        publish(control, 'decision.json', decision)
                except (FileNotFoundError, ValueError, RuntimeError):
                    pass
                time.sleep(.1)
            if (control / 'progress.json').exists():
                publish_at(stage_fd, 'progress.json', (control / 'progress.json').read_bytes())
            owner_pin_recover()
            return proc.returncode
        finally:
            os.close(stage_fd)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as error:
        print(type(error).__name__ + ': ' + str(error), file=sys.stderr)
        sys.exit(1)
