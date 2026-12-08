import pathlib,subprocess,os,json,hashlib,datetime,time
r=pathlib.Path(__file__).parent;b=json.loads((r/'binding.json').read_text());py='/Users/vizhangkk/Desktop/strata memory/parallel-development/E03/test-venv/bin/python'
env={'PATH':'/usr/bin:/bin','HOME':str(r),'TMPDIR':str(r),'PYTHONDONTWRITEBYTECODE':'1','PYTEST_DISABLE_PLUGIN_AUTOLOAD':'1','PIP_DISABLE_PIP_VERSION_CHECK':'1','PIP_CONFIG_FILE':'/dev/null'}
def run(name,args):
 cmd=['/usr/bin/sandbox-exec','-f',str(r/'deny-network.sb')]+args
 start=datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).isoformat();t=time.monotonic()
 p=subprocess.run(cmd,cwd=r,env=env,capture_output=True,timeout=60)
 (r/(name+'.stdout.log')).write_bytes(p.stdout);(r/(name+'.stderr.log')).write_bytes(p.stderr)
 (r/(name+'.json')).write_text(json.dumps(dict(command=cmd,cwd=str(r),environment=env,start=start,elapsed=time.monotonic()-t,exit=p.returncode),indent=2))
 print(name,p.returncode,p.stdout.decode(),p.stderr.decode());return p.returncode
assert run('install',[py,'-I','-m','pip','install','--no-index','--no-deps','--no-compile','--target',str(r/'installed'),b['wheel']])==0
for n,h in b['files'].items():assert hashlib.sha256((r/'installed'/n).read_bytes()).hexdigest()==h
(r/'installed-binding.json').write_text(json.dumps({'verified_files':len(b['files']),'all_match':True},indent=2))
raise SystemExit(run('tests',[py,'-I',str(r/'runner.py')]))
