"""Fixed Echo foreground-compute policy. No caller-supplied paths or commands."""
import hashlib,json,os,pathlib,plistlib,subprocess,tempfile
ROOT=pathlib.Path('/Library/Application Support/EchoRSI')
NAMES=('primary','embedding','omni','speech')

def configured(job,name):
    if name not in NAMES or job.get('Label')!='local.echo.'+name:
        raise ValueError('Unexpected Echo compute service')
    job=dict(job);args=list(job['ProgramArguments'])
    expected='echo_speech_service' if name=='speech' else 'llama-server'
    if pathlib.Path(args[0]).name!=expected:
        raise ValueError('Unexpected compute executable')
    job['ProcessType']='Interactive'
    job['Nice']=0
    job['LowPriorityIO']=False
    if name=='omni':
        for i in reversed([i for i,a in enumerate(args) if a in ('--load-mode','-lm')]):del args[i:i+2]
        args=[a for a in args if a not in ('--mmap','--no-mmap')]
        args.extend(['--load-mode','none'])
    if name!='speech':
        # GPU decoding only needs a small CPU coordinator. Keep speech's eight
        # threads available instead of spinning 24 decode workers per model.
        for flag,value in [('--threads','8' if name=='embedding' else '1'),('--threads-batch','8' if name=='embedding' else '24')]:
            aliases=('-t',) if flag=='--threads' else ('-tb',)
            positions=[i for i,a in enumerate(args) if a==flag or a in aliases]
            for i in reversed(positions):del args[i:i+2]
            args.extend([flag,value])
        job['ProgramArguments']=args
    return job

def write(path,data):
    fd,tmp=tempfile.mkstemp(prefix='.echo-policy-',dir=str(path.parent))
    try:
        with os.fdopen(fd,'wb') as f:f.write(data);f.flush();os.fsync(f.fileno())
        os.chmod(tmp,0o600);os.chown(tmp,0,0);os.replace(tmp,path)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)

def operate(action):
    if os.geteuid()!=0 or action not in ('apply','restore','status','omni-sequential','omni-mmap'):
        raise ValueError('Expected root and fixed policy action')
    directory=ROOT/'administration/compute-policy';record=directory/'state.json'
    if action=='status':
        print(json.dumps({'installed':record.exists(),'services':list(NAMES)}));return 0
    if not (ROOT/'maintenance').exists():raise RuntimeError('Echo maintenance must be held')
    if action in ('omni-sequential','omni-mmap'):
        p=subprocess.run(['/bin/launchctl','print','system/local.echo.omni'],capture_output=True)
        if p.returncode!=113:raise RuntimeError('Omni must be unloaded before startup policy update')
        canonical=pathlib.Path('/Library/LaunchDaemons/local.echo.omni.plist')
        job=plistlib.loads(canonical.read_bytes())
        if job.get('Label')!='local.echo.omni' or pathlib.Path(job['ProgramArguments'][0]).name!='llama-server':raise RuntimeError('Unexpected Omni definition')
        args=job['ProgramArguments']
        for i in reversed([i for i,a in enumerate(args) if a in ('--load-mode','-lm')]):del args[i:i+2]
        job['ProgramArguments']=[a for a in args if a not in ('--mmap','--no-mmap')]
        if action=='omni-sequential':job['ProgramArguments'].extend(['--load-mode','none'])
        data=plistlib.dumps(job)
        write(canonical,data);write(ROOT/'launchd'/canonical.name,data)
        print(json.dumps({'state':action}));return 0
    for name in NAMES:
        p=subprocess.run(['/bin/launchctl','print','system/local.echo.'+name],capture_output=True)
        if p.returncode==0:raise RuntimeError('Stop Echo compute services before policy update')
        if p.returncode!=113:raise RuntimeError('Cannot verify stopped service '+name)
    directory.mkdir(mode=0o700,exist_ok=True)
    paths=[pathlib.Path('/Library/LaunchDaemons')/('local.echo.'+n+'.plist') for n in NAMES]
    paths += [ROOT/'launchd'/('local.echo.'+n+'.plist') for n in NAMES]
    if not record.exists():
        previous={}
        for path in paths:
            if path.is_symlink():raise RuntimeError('Indirect service definition')
            if path.exists():
                st=path.stat()
                if st.st_uid!=0 or st.st_mode&0o022:raise RuntimeError('Unprotected service definition')
                previous[str(path)]=path.read_bytes().hex()
            else:previous[str(path)]=None
        write(record,json.dumps({'previous':previous,'state':'captured'}).encode())
    state=json.loads(record.read_bytes())
    if action=='restore':
        for path,raw in state['previous'].items():
            if raw is None:pathlib.Path(path).unlink(missing_ok=True)
            else:write(pathlib.Path(path),bytes.fromhex(raw))
        state['state']='restored'
    else:
        proposed={}
        for name in NAMES:
            path=pathlib.Path('/Library/LaunchDaemons')/('local.echo.'+name+'.plist')
            data=plistlib.dumps(configured(plistlib.loads(path.read_bytes()),name))
            proposed[path]=data;proposed[ROOT/'launchd'/path.name]=data
        try:
            for path,data in proposed.items():write(path,data)
        except BaseException:
            for path,raw in state['previous'].items():
                if raw is not None:write(pathlib.Path(path),bytes.fromhex(raw))
            raise
        state['state']='applied'
        state['sha256']={str(p):hashlib.sha256(data).hexdigest() for p,data in proposed.items()}
    write(record,json.dumps(state).encode())
    print(json.dumps({'state':state['state'],'services':list(NAMES)}));return 0
