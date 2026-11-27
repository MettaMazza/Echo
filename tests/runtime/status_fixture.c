#define CHECK(x) do{if(!(x)){fprintf(stderr,"FAIL %d\n",__LINE__);return 1;}}while(0)
extern int sqlite3_set_authorizer(sqlite3*,int(*)(void*,int,const char*,const char*,const char*,const char*),void*);
static int deny_insert(void*p,int action,const char*a,const char*b,const char*c,const char*d){return action==18&&a&&!strcmp(a,(char*)p)?1:0;}
int main(int argc,char**argv){init_ep_args(argc,argv);__ep_init_constants();unsetenv("ECHO_DISCORD_REDACTION_FILES");
long long db=discord_store_open((long long)argv[2],(long long)"900");CHECK(db);CHECK(!discord_interaction_schema(db));
discord_inbox_record(db,(long long)"interaction:123",(long long)"INTERACTION_CREATE",(long long)"{}");CHECK(!sql_execute(db,(long long)"INSERT INTO discord_interaction_jobs VALUES('interaction:123','acknowledged',1000,'');"));
long long body=(long long)"{\"content\":\"A new conversation is ready in this channel. Your previous conversations are preserved.\",\"allowed_mentions\":{\"parse\":[]}}";
long long lib=(long long)argv[1],token=(long long)"fixture-token-long-enough",id=(long long)"interaction:123",route=(long long)"/webhooks/900/fixture-private-credential/messages/@original";
long long r=discord_status_update_journal(lib,token,db,id,route,body);CHECK(!strcmp((char*)archive_list_text(r,0),"observed"));CHECK(probe_flush_count==0);
long long row=history_collect_one(archive_prepare(db,(long long)"SELECT count(*) FROM discord_status_intents i JOIN discord_status_responses r USING(identity) WHERE r.transport='complete' AND r.status='200';"));CHECK(!strcmp((char*)archive_list_text(row,1),"1"));
CHECK(sql_execute(db,(long long)"UPDATE discord_status_responses SET body='changed';")!=0);
setenv("FIXTURE_MODE","failed",1);r=discord_status_update_journal(lib,token,db,id,route,body);CHECK(!strcmp((char*)archive_list_text(r,0),"status-transfer-unresolved"));unsetenv("FIXTURE_MODE");
sqlite3_set_authorizer((sqlite3*)db,deny_insert,"discord_status_intents");r=discord_status_update_journal(lib,token,db,id,route,body);CHECK(!strcmp((char*)archive_list_text(r,0),"receipt-store-unavailable"));sqlite3_set_authorizer((sqlite3*)db,NULL,NULL);
sqlite3_set_authorizer((sqlite3*)db,deny_insert,"discord_status_responses");r=discord_status_update_journal(lib,token,db,id,route,body);CHECK(!strcmp((char*)archive_list_text(r,0),"receipt-store-unavailable"));sqlite3_set_authorizer((sqlite3*)db,NULL,NULL);
row=history_collect_one(archive_prepare(db,(long long)"SELECT count(*) FROM discord_status_intents;"));CHECK(!strcmp((char*)archive_list_text(row,1),"3"));
r=discord_redact_json((long long)"{\"content\":\"A new conversation is ready in this channel. Your previous conversations are preserved. private text\",\"allowed_mentions\":{\"parse\":[]}}",token);CHECK(!strcmp((char*)archive_list_text(r,0),"secret-check-failed"));
setenv("FIXTURE_MODE","limited",1);r=discord_status_update_journal(lib,token,db,id,route,body);CHECK(!strcmp((char*)archive_list_text(r,0),"http-429"));r=discord_status_update_journal(lib,token,db,id,route,body);CHECK(!strcmp((char*)archive_list_text(r,0),"rate-limited"));CHECK(probe_flush_count==0);
sql_close(db);puts("PASS: final status has zero file fsyncs; immutable journal response; intent before network; receipt failures and transfer failures fail closed; rate limits enforced; dynamic text still requires redaction");return 0;}
