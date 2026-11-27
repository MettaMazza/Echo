#undef NDEBUG
#include "server-task.h"
#include "server-prompt-disk.h"
#include "server-prompt-shared.h"
#include <sys/wait.h>
#include <cassert>
#include <iostream>

#ifdef __APPLE__
bool server_prompt_wrapper_lineage(const std::string &, const std::string &, std::string &, std::string &);
std::string server_prompt_file_identity(const std::string &, const struct stat &);
#endif

int main() {
    assert(server_prompt_codec::useful_memory_prefix(19864, 90628));
    assert(!server_prompt_codec::useful_memory_prefix(1, 90628));
    assert(!server_prompt_codec::useful_memory_prefix(0, 0));
    assert(server_prompt_codec::useful_memory_prefix(1, 4));

#ifdef __APPLE__
    struct stat original{}, remounted{};
    original.st_dev=1; original.st_ino=42; original.st_size=100;
    original.st_mtimespec.tv_sec=10; original.st_ctimespec.tv_sec=11;
    remounted=original; remounted.st_dev=27;
    assert(server_prompt_file_identity("/model",original)==server_prompt_file_identity("/model",remounted));
    remounted.st_mtimespec.tv_nsec=1;
    assert(server_prompt_file_identity("/model",original)!=server_prompt_file_identity("/model",remounted));
    remounted=original;remounted.st_ino++;
    assert(server_prompt_file_identity("/model",original)!=server_prompt_file_identity("/model",remounted));
#endif

    char pattern[] = "/tmp/echo-prompt-cache-test-XXXXXX";
    const auto dir = std::filesystem::path(mkdtemp(pattern));
#ifdef __APPLE__
    {
        const std::string wrapper = (dir/"lib-test").string();
        std::ofstream(wrapper) << "new binary";
        struct stat st{}; assert(stat(wrapper.c_str(), &st) == 0);
        const auto successor = server_prompt_file_identity(wrapper, st);
        const std::string build = "Nov 26 2026:17:10:00", ancestor = "Nov 26 2026:16:39:38";
        std::string stamp, file;
        const auto manifest = wrapper + ".cache-compat";
        std::ofstream(manifest) << build << "\n" << successor << "\n" << ancestor << "\n" << wrapper << ":123\n";
        chmod(manifest.c_str(), 0600);
        assert(server_prompt_wrapper_lineage(wrapper,build,stamp,file) && stamp==ancestor && file==wrapper+":123");
        assert(!server_prompt_wrapper_lineage(wrapper,ancestor,stamp,file));
        chmod(manifest.c_str(),0666); assert(!server_prompt_wrapper_lineage(wrapper,build,stamp,file));
        chmod(manifest.c_str(),0600);
        std::ofstream(wrapper,std::ios::app) << "changed";
        assert(!server_prompt_wrapper_lineage(wrapper,build,stamp,file));
        std::filesystem::remove(manifest);std::filesystem::remove(wrapper);
    }
#endif
    const std::string identity(64, 'a');
    const uint64_t cap = 80*1024*1024;
    auto sample = std::make_shared<server_prompt_cache_state>();
    sample->prompt.tokens = server_tokens(llama_tokens{1,2,3,4,5}, false);
    sample->data.main = {10,20,30,40}; sample->data.drft = {50,60};
    common_prompt_checkpoint ck{};
    ck.n_tokens=3; ck.pos_min=0; ck.pos_max=2; ck.data_tgt={70,80}; ck.data_dft={90}; ck.data_spec={100};
    sample->prompt.checkpoints.push_back(ck);
    // Active inference postpones disk writes, including a renewed activity
    // window. The newest pending checkpoint persists once the engine is quiet.
    {
        const auto quiet_dir = dir / "quiet";
        std::filesystem::create_directory(quiet_dir);
        chmod(quiet_dir.c_str(), 0700);
        server_prompt_disk quiet(quiet_dir, identity, cap, 0);
        quiet.foreground_activity(std::chrono::milliseconds(120));
        quiet.submit(sample);
        auto small = std::make_shared<server_prompt_cache_state>();
        small->prompt.tokens = server_tokens(llama_tokens{8,9}, false);
        small->data.main = {11,12};
        quiet.submit(small);
        std::this_thread::sleep_for(std::chrono::milliseconds(30));
        assert(!quiet.has_better(sample->prompt.tokens, 0, cap));
        quiet.foreground_activity(std::chrono::milliseconds(120));
        std::this_thread::sleep_for(std::chrono::milliseconds(70));
        assert(!quiet.has_better(sample->prompt.tokens, 0, cap));
        for (int attempt=0; attempt<200 && !quiet.has_better(sample->prompt.tokens,0,cap); ++attempt) {
            std::this_thread::sleep_for(std::chrono::milliseconds(10));
        }
        assert(quiet.has_better(sample->prompt.tokens,0,cap));
        std::list<std::shared_ptr<server_prompt_cache_state>> none;
        auto restored = quiet.load_best(sample->prompt.tokens,0,none,cap);
        assert(restored && restored->data.main == sample->data.main);
        for (int attempt=0; attempt<200 && !quiet.has_better(small->prompt.tokens,0,cap); ++attempt) {
            std::this_thread::sleep_for(std::chrono::milliseconds(10));
        }
        assert(quiet.has_better(small->prompt.tokens,0,cap));
    }

    {
        server_prompt_disk store(dir, identity, cap, 0);
        bool locked=false;
        try { server_prompt_disk second(dir, identity, cap, 0); } catch (...) { locked=true; }
        assert(locked);
        store.submit(sample);
    }
    // Production with a shared-RAM store need not flush queued disk work on
    // shutdown. An interrupted candidate cannot replace the verified cache.
    {
        const auto cancel_dir = dir / "cancel";
        std::filesystem::create_directory(cancel_dir); chmod(cancel_dir.c_str(),0700);
        { server_prompt_disk first(cancel_dir, identity, cap, 0); first.submit(sample); }
        const auto started = std::chrono::steady_clock::now();
        {
            server_prompt_disk cancelled(cancel_dir,identity,cap,0,false);
            cancelled.foreground_activity(std::chrono::seconds(60));
            auto other = std::make_shared<server_prompt_cache_state>();
            other->prompt.tokens = server_tokens(llama_tokens{99,98},false);
            other->data.main={1,2}; cancelled.submit(other);
        }
        assert(std::chrono::steady_clock::now()-started < std::chrono::seconds(2));
        server_prompt_disk reopened(cancel_dir,identity,cap,0);
        std::list<std::shared_ptr<server_prompt_cache_state>> none;
        assert(reopened.load_best(sample->prompt.tokens,0,none,cap));
        assert(!reopened.has_better(server_tokens(llama_tokens{99,98},false),0,cap));
    }
    // Failed replacement must retain the older committed prefix, including
    // after reopening. The previous implementation deleted it before this guard.
    {
        const auto retained_dir=dir/"retained";
        std::filesystem::create_directory(retained_dir);chmod(retained_dir.c_str(),0700);
        {server_prompt_disk first(retained_dir,identity,cap,0);first.submit(sample);}
        auto extended=std::make_shared<server_prompt_cache_state>();
        extended->prompt.tokens=server_tokens(llama_tokens{1,2,3,4,5,6},false);
        extended->data.main={99};
        {server_prompt_disk no_space(retained_dir,identity,cap,UINT64_MAX/2);no_space.submit(extended);}
        {server_prompt_disk retained(retained_dir,identity,cap,0);
         auto old=retained.load_best(extended->prompt.tokens,0,{},cap);
         assert(old && old->data.main==sample->data.main);
         retained.submit(extended);}
        {server_prompt_disk replaced(retained_dir,identity,cap,0);
         auto latest=replaced.load_best(extended->prompt.tokens,0,{},cap);
         assert(latest && latest->data.main==extended->data.main);}
        size_t snapshots=0;for(const auto & item:std::filesystem::directory_iterator(retained_dir))if(item.path().extension()==".kv")++snapshots;
        assert(snapshots==1);
    }
    // A queued immutable checkpoint drains on clean restart and is available
    // to a new cache instance without inference or data loss.
    {
        server_prompt_shared async(dir.string()+"-async",identity,cap);
        async.submit(sample);
    }
    {
        server_prompt_shared reopened(dir.string()+"-async",identity,cap);
        auto restored=reopened.load_best(server_tokens(llama_tokens{1,2,3,4,5,6},false),0);
        assert(restored && restored->data.main==sample->data.main);
        assert(restored->prompt.checkpoints.front().data_spec==ck.data_spec);
        reopened.clear();
    }
    const server_tokens continuation(llama_tokens{1,2,3,4,5,6}, false);
    std::list<std::shared_ptr<server_prompt_cache_state>> empty;
    {
        server_prompt_disk store(dir, identity, cap, 0);
        auto got=store.load_best(continuation, 0, empty, cap);
        assert(got && got->data.main == sample->data.main && got->data.drft == sample->data.drft);
        assert(got->prompt.tokens.get_common_prefix(continuation)==5);
        assert(got->prompt.checkpoints.size()==1 && got->prompt.checkpoints.front().data_spec==ck.data_spec);
        assert(!store.load_best(continuation, 5, empty, cap));
        assert(!store.load_best(server_tokens(llama_tokens{9,9,9},false),0,empty,cap));
        empty.push_back(got);
        assert(!store.load_best(continuation,0,empty,cap));
        empty.clear();
    }
    // Corruption must become a miss, never feed bad state to llama.
    for (const auto & file : std::filesystem::directory_iterator(dir)) {
        if (file.path().extension()==".kv") {
            std::fstream io(file.path(),std::ios::in|std::ios::out|std::ios::binary);
            io.seekp(-1,std::ios::end); char damaged=0; io.write(&damaged,1);
        }
    }
    {
        server_prompt_disk store(dir,identity,cap,0);
        assert(!store.load_best(continuation,0,empty,cap));
        store.submit(sample);
    }
    {
        server_prompt_disk store(dir,std::string(64,'b'),cap,0);
        assert(!store.load_best(continuation,0,empty,cap));
    }
    // Free-space guard: no snapshot may be written if reserve cannot fit.
    {
        server_prompt_disk store(dir,identity,cap,UINT64_MAX/2);
        store.submit(sample);
    }
    size_t files=0;
    for (const auto & file:std::filesystem::directory_iterator(dir)) { if(file.path().extension()==".kv") ++files; }
    assert(files==0);
    // All recurrent checkpoints survive persistence; no context is truncated.
    for (int i=0;i<127;++i) sample->prompt.checkpoints.push_back(ck);
    {
        server_prompt_disk store(dir,identity,cap,0); store.submit(sample);
    }
    {
        server_prompt_disk store(dir,identity,cap,0);
        auto got=store.load_best(continuation,0,empty,cap);
        assert(got && got->prompt.n_tokens()==5 && got->prompt.checkpoints.size()==128);
    }
    // Cross the IO buffer boundary and retain the exact state and tail fields.
    sample->data.main.resize(8*1024*1024+73);
    for (size_t i=0; i<sample->data.main.size(); ++i) { sample->data.main[i]=uint8_t(i*37); }
    {
        server_prompt_disk store(dir,identity,cap,0); store.submit(sample);
    }
    {
        server_prompt_disk store(dir,identity,cap,0);
        // Keep the cross-buffer codec test eligible with its artificial five-token prompt.
        assert(!store.has_better(continuation, 0, cap));
        auto got=store.load_best(continuation,0,empty,cap,20);
        assert(got && got->data.main==sample->data.main && got->data.drft==sample->data.drft);
        assert(got->prompt.checkpoints.size()==128 && got->prompt.checkpoints.back().data_spec==ck.data_spec);
    }
    // A fresh process restores the entire checkpoint without disk IO.
    {
        const pid_t child=fork();assert(child>=0);
        if(child==0){server_prompt_shared cache(dir,identity,cap);cache.save(sample);_exit(0);}
        int status=0;assert(waitpid(child,&status,0)==child && WIFEXITED(status) && WEXITSTATUS(status)==0);
        server_prompt_shared cache(dir,identity,cap);
        assert(cache.has_better(continuation,0));
        auto got=cache.load_best(continuation,0);
        assert(got && got->data.main==sample->data.main && got->data.drft==sample->data.drft);
        assert(got->prompt.checkpoints.size()==128 && got->prompt.checkpoints.back().data_spec==ck.data_spec);
        assert(!cache.load_best(continuation,5));
        assert(!cache.load_best(server_tokens(llama_tokens{9,9,9},false),0));
        // Corrupt only the private fixture: checksum must reject before use.
        std::ostringstream name;const auto root=dir.string();
        name<<"/echo"<<std::hex<<std::setw(8)<<std::setfill('0')<<(uint32_t)XXH3_64bits(root.data(),root.size())<<"u"<<std::dec<<geteuid()<<"s0";
        const int fd=shm_open(name.str().c_str(),O_RDWR,0600);assert(fd>=0);struct stat st{};assert(fstat(fd,&st)==0);
        auto * data=(char*)mmap(nullptr,st.st_size,PROT_READ|PROT_WRITE,MAP_SHARED,fd,0);assert(data!=MAP_FAILED);data[4096]^=1;munmap(data,st.st_size);close(fd);
        assert(!cache.load_best(continuation,0));cache.clear();cache.save(sample);
        server_prompt_shared incompatible(dir,std::string(64,'c'),cap);assert(!incompatible.load_best(continuation,0));incompatible.clear();
        server_prompt_shared bounded(dir,identity,1024);bounded.save(sample);assert(!bounded.has_better(continuation,0));bounded.clear();
    }
    // An on-disk hit is only useful if its incremental reuse pays for the file read.
    {
        const auto folder = dir / "cost";
        std::filesystem::create_directory(folder); chmod(folder.c_str(), 0700);
        auto donor = std::make_shared<server_prompt_cache_state>();
        llama_tokens seq(20, 1);
        donor->prompt.tokens = server_tokens(seq, false);
        donor->data.main.resize(4 * 1024 * 1024);
        { server_prompt_disk writer(folder, identity, 128*1024*1024, 0); writer.submit(donor); }
        server_prompt_cache cache(128,262144);
        cache.disk=std::make_shared<server_prompt_disk>(folder,identity,128*1024*1024,0);
        seq[12] = 2;
        server_tokens asked(seq,false);
        assert(!cache.disk->plan_restore(asked,0,cache.limit_size,844).prefix);
        assert(!cache.disk->load_best(asked,0,{},cache.limit_size,844));
        assert(cache.prepare_disk(asked,0,100)); assert(!cache.disk_read.valid());
        // At 20 tokens/s the same file beats recomputing 12 tokens, but not one.
        assert(cache.disk->plan_restore(asked,0,cache.limit_size,20).prefix == 12);
        assert(!cache.disk->plan_restore(asked,11,cache.limit_size,20).prefix);
        // A blocked file read never delays other callers, or its owner past the deadline.
        std::promise<std::shared_ptr<server_prompt_cache_state>> blocked;
        cache.disk_read = blocked.get_future().share(); cache.restore_task = 101;
        cache.restore_deadline=std::chrono::steady_clock::now()+std::chrono::seconds(1);
        assert(!cache.prepare_disk(asked,0,101)); assert(cache.prepare_disk(asked,0,102));
        cache.restore_deadline=std::chrono::steady_clock::now();
        assert(cache.prepare_disk(asked,0,101)); blocked.set_value(nullptr);
        assert(cache.prepare_disk(asked,0,101));
    }
    // A pending filesystem opener cannot hold the inference admission path.
    {
        std::promise<std::pair<std::shared_ptr<server_prompt_disk>,bool>> blocked;
        server_prompt_cache cache(64,1024);cache.disk_path=dir;cache.disk_open=blocked.get_future();
        const auto started=std::chrono::steady_clock::now();
        assert(cache.prepare_disk(continuation,0,42));
        assert(std::chrono::steady_clock::now()-started<std::chrono::milliseconds(100));
        blocked.set_value({nullptr,false});
    }
    // A late external mount must not permanently disable persistence. Keep
    // unsafe ownership/permission failures separate from a missing directory.
    {
        const auto late=dir/"late-mount";
        server_prompt_cache cache(64,1024);cache.enable_disk(late,identity);
        for(int attempt=0;attempt<1000 && cache.disk_open.valid();++attempt) {
            cache.retry_disk();std::this_thread::sleep_for(std::chrono::milliseconds(1));
        }
        assert(!cache.disk && !cache.disk_path.empty());
        std::filesystem::create_directory(late);chmod(late.c_str(),0700);
        for(int attempt=0;attempt<1000 && !cache.disk;++attempt) {
            cache.disk_retry_after=0;cache.retry_disk();std::this_thread::sleep_for(std::chrono::milliseconds(1));
        }
        assert(cache.disk);
        if(cache.shared)cache.shared->clear();
    }
    // Transient ownership during restart must not disable persistence forever.
    {
        server_prompt_cache cache(64, 1024);
        {
            server_prompt_disk previous(dir,identity,cap,0);
            cache.enable_disk(dir,identity);
            assert(!cache.disk && !cache.disk_path.empty());
        }
        for(int attempt=0;attempt<1000 && !cache.disk;++attempt) {
            cache.disk_retry_after=0;cache.retry_disk();std::this_thread::sleep_for(std::chrono::milliseconds(1));
        }
        assert(cache.disk);
    }
    std::filesystem::remove_all(dir);
    std::cout << "PASS: restart roundtrip, checkpoints, draft state, locking, exact-prefix selection, warm-cache preference, corruption rejection, identity invalidation, disk reserve, full checkpoint retention, cross-process shared RAM, shared corruption/identity/budget checks\n";
}
