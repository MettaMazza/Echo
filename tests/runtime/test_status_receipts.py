from pathlib import Path
import subprocess,tempfile,sys
source=Path(__file__).resolve().parent
work=tempfile.TemporaryDirectory(prefix='echo-status-regression-')
p=Path(work.name)
s=Path(sys.argv[1]).read_text().replace('int main(int argc, char** argv) {','int original_main(int argc, char** argv) {',1)
needle='    void* sym = dlsym((void*)handle, (const char*)name);';assert needle in s
s=s.replace(needle,'    if (!strcmp((char*)name,"fsync")) return (long long)probe_flush;\n'+needle,1)
pos=s.rfind('long long ep_dlsym(long long handle, long long name) {');assert pos>=0
s=s[:pos]+'static int probe_flush_count=0; static int probe_flush(int fd){probe_flush_count++;return fsync(fd);}\n'+s[pos:]+(source/'status_fixture.c').read_text()
(p/'test.c').write_text(s)
mock=source/'mock_curl.c'
subprocess.run(['clang','-dynamiclib',str(mock),'-o',str(p/'mock.dylib')],check=True)
with (p/'test-build.log').open('w') as f:r=subprocess.run(['clang',str(p/'test.c'),'-o',str(p/'test'),'-lpthread','-DEP_HAS_SQLITE','-lsqlite3'],stdout=f,stderr=f)
assert not r.returncode,(p/'test-build.log').read_text()[-2000:]
with tempfile.TemporaryDirectory(prefix='echo-status-test-') as d:
 subprocess.run([str(p/'test'),str(p/'mock.dylib'),str(Path(d)/'test.sqlite')],check=True)
