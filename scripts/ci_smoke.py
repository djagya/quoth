import pathlib,subprocess,sqlite3,json,hashlib,asyncio,sys,tarfile,zipfile,argparse,tempfile
from mcp import ClientSession,StdioServerParameters
from mcp.client.stdio import stdio_client
repo=pathlib.Path(__file__).resolve().parents[1]
p=argparse.ArgumentParser(); p.add_argument('--output',required=True); p.add_argument('--require-wheel',action='store_true'); options=p.parse_args()
root=pathlib.Path(tempfile.mkdtemp(prefix='quoth-ci-'))
if options.require_wheel:
 import quoth
 assert '/site-packages/' in str(quoth.__file__), 'wheel smoke must not import editable source'

vault=root/'vault'; source=root/'source.db'
for rel,body in {'NOTES/diary.md':'# Diary\n\nШелест планирует поездку к морю. Kite spot checklist: board, harness, pump.\n',
                 'KNOWLEDGE/медитация.md':'# Медитация\n\nЕжедневная медитация помогает сосредоточиться.\n',
                 'WORK/plan.md':'# Plan\n\nQuarterly delivery plan.\n'}.items():
 (vault/rel).parent.mkdir(parents=True,exist_ok=True); (vault/rel).write_text(body,encoding='utf-8')
cli=pathlib.Path(sys.executable).parent/'quoth'; receipts=[]
def invoke(*args):
 p=subprocess.run([str(cli),*map(str,args)],capture_output=True,text=True,timeout=30)
 receipts.append({'args':list(map(str,args)),'returncode':p.returncode,'stdout':p.stdout,'stderr':p.stderr})
 (root/'cli-receipts.json').write_text(json.dumps(receipts,ensure_ascii=False,indent=2))
 assert p.returncode==0,p.stderr
 return p.stdout
def sha(p):return hashlib.sha256(p.read_bytes()).hexdigest()
invoke('ingest','--vault',vault,'--db',source); invoke('embed','--db',source,'--model','hash-ngram')
with sqlite3.connect(source) as conn:
 assert conn.execute('pragma integrity_check').fetchone()[0]=='ok'; assert conn.execute('pragma foreign_key_check').fetchall()==[]
initial=sha(source); output={'queries':{}}
for query in ['медитация','kite']:
 result=json.loads(invoke('search',query,'--db',source,'--json')); assert result
 output['queries'][query]=len(result)
assert sha(source)==initial
async def mcpcheck():
 before=sha(source); results=[]
 params=StdioServerParameters(command=str(cli),args=['mcp','--db',str(source)])
 async with stdio_client(params) as (read,write):
  async with ClientSession(read,write) as sess:
   init=await sess.initialize(); listing=await sess.list_tools(); assert [x.name for x in listing.tools]==['evidence_bundle']
   for query in ['медитация','kite']:
    r=await sess.call_tool('evidence_bundle',{'query':query,'k':5,'model':'hash-ngram'}); assert not r.is_error, str(r.content)
    assert r.content[0].type=='text'
    data=json.loads(r.content[0].text); assert data['hits'] and data.get('answer_use')
    for hit in data['hits']: assert 'path' in hit and 'line_start' in hit and 'date_basis' in hit
    results.append({'query':query,'hit_count':len(data['hits']),'provenance_checked':True})
   r=await sess.call_tool('remember',{'text':'must not write'}); assert r.is_error
 assert sha(source)==before
 return {'queries':results,'mutation_rejected':True,'db_unchanged':True}
output['mcp']=asyncio.run(mcpcheck()); output['source_unchanged']=sha(source)==initial
# Check built artifacts, not merely git tracked inventory.
for p in (repo/'dist').iterdir():
 if not (p.name.endswith('.tar.gz') or p.suffix=='.whl'): continue
 if p.suffix=='.whl': names=zipfile.ZipFile(p).namelist()
 else: names=tarfile.open(p).getnames()
 assert not any('/.git/' in x or '/.venv/' in x or x.endswith('.db') or 'rollback' in x or 'receipt' in x for x in names)
 output[p.name]={'entries':len(names),'private_state_excluded':True}
# The public eval fixture, built and scored from the installed package (eval set v1 harness).
from quoth.assets import eval_path
fx=root/'fixture'; invoke('eval','fixture','--out',fx)
eset=eval_path('public')/'set.jsonl'; invoke('eval','validate',eset)
run_out=root/'eval-run.json'; invoke('eval','run',eset,'--fixture-dir',fx,'--out',run_out,'--quiet')
report=json.loads(run_out.read_text()); rows=report['set']['rows']
assert report['status']=='ok' and report['scored']==rows
assert report['metrics']['overall']['stores']['vault']['hit@10']>=0.8, 'regressed from public fixture baseline'
output['golden']={'rows':rows,'report':report,'scope':'synthetic public fixture, not real corpus quality'}
# Claims gold: anchors resolve against the fixture's seeded ledger, none left unresolved.
cset=eval_path('public')/'claims.jsonl'; invoke('eval','validate',cset)
claims_out=root/'eval-claims.json'; invoke('eval','run',cset,'--fixture-dir',fx,'--out',claims_out,'--quiet')
claims=json.loads(claims_out.read_text())
assert claims['status']=='ok' and claims['scored']==claims['set']['rows'] and claims['claims_gold']['unresolved']=={}
output['claims_gold']=claims['claims_gold']
# Box surface from the installed package: plugin skills, memory page, health, nudge.
from quoth import hermes_install
from quoth.assets import memory_page_dir
info=hermes_install.install(root/'hermes-home')
assert all((pathlib.Path(info['skills_dir'])/s/'SKILL.md').is_file() for s in hermes_install.SKILLS)
page=memory_page_dir(); assert all((page/name).is_file() for name in ('index.html','boot.js','control.css'))
if options.require_wheel: assert '/site-packages/' in str(page), 'the memory page must come from the wheel'
invoke('health','--help'); ledger_db=root/'ledger.db'
invoke('ledger','--ledger',ledger_db,'health'); assert invoke('ledger','--ledger',ledger_db,'nudge')==''
output['box_surface']={'skills':list(hermes_install.SKILLS),'memory_page':True,'health_cli':True,'nudge_empty':True}
out=pathlib.Path(options.output); out.parent.mkdir(parents=True,exist_ok=True); out.write_text(json.dumps(output,ensure_ascii=False,indent=2))
print(json.dumps({'cli_ingest_search':True,'source_unchanged':True,'mcp':output['mcp'],'package_inventory_checked':True,'golden_rows':rows},ensure_ascii=False,indent=2))
