"""Exercise the Discord supervisor while its native runtime collects the worker list."""
import argparse
from pathlib import Path
import re
import subprocess
import tempfile

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('generated_agent',type=Path,help='Ernos-generated discord_agent.c')
    generated=parser.parse_args().generated_agent.read_text()
    function=re.search(r'^long long discord_background_active\(long long journal, long long database\) \{.*?^\}',generated,re.M|re.S)
    assert function, 'Generated agent has no background worker counter'
    code=function[0]
    lookup='row = history_collect_one('
    assert code.count(lookup)==1
    collect='pthread_mutex_lock(&ep_gc_mutex); ep_gc_collect(); pthread_mutex_unlock(&ep_gc_mutex); '
    generated=generated[:function.start()]+code.replace(lookup,collect+lookup)+generated[function.end():]
    probe=r'''long long _main() {
    long long db=archive_open((long long)":memory:");
    long long journal=archive_open((long long)":memory:");
    if (!db || !journal) return 1;
    if (sql_execute(db,(long long)"CREATE TABLE echo_web_workers(run TEXT PRIMARY KEY,status TEXT);")) return 2;
    if (sql_execute(journal,(long long)"CREATE TABLE discord_background_runs(run TEXT,state TEXT,process INTEGER);")) return 3;
    if (discord_background_active(journal,db)!=0) return 4;
    if (sql_execute(db,(long long)"INSERT INTO echo_web_workers VALUES('a','running'),('b','running'),('c','running'),('d','running');")) return 5;
    if (sql_execute(journal,(long long)"INSERT INTO discord_background_runs VALUES('a','running',1),('b','running',2),('c','running',3),('d','recovery',4);")) return 6;
    long long before=ep_gc_major_count;
    if (discord_background_active(journal,db)!=4 || ep_gc_major_count-before<4) return 7;
    if (sql_execute(db,(long long)"UPDATE echo_web_workers SET status='completed' WHERE run='a';")) return 8;
    if (sql_execute(journal,(long long)"UPDATE discord_background_runs SET process=0 WHERE run='d';")) return 9;
    if (discord_background_active(journal,db)!=2) return 10;
    return sql_close(journal)+sql_close(db);
}'''
    generated,count=re.subn(r'^long long _main\(\) \{.*?^\}',lambda _:probe,generated,flags=re.M|re.S)
    assert count==1
    with tempfile.TemporaryDirectory() as work:
        root=Path(work)
        source=root/'worker_count.c'
        binary=root/'worker_count'
        source.write_text(generated)
        subprocess.run(['clang','-w','-DEP_HAS_SQLITE',str(source),'-o',str(binary),'-lpthread','-lsqlite3'],check=True)
        subprocess.run([str(binary)],check=True)
    print('PASS: live worker counts survived forced collections during iteration.')

if __name__=='__main__':
    main()
