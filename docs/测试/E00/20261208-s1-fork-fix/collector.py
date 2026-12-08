import datetime,hashlib,importlib.metadata,json,pathlib,subprocess,sys
root=pathlib.Path(sys.argv[1]);out=pathlib.Path(sys.argv[2]);out.mkdir(exist_ok=False)
head=subprocess.check_output(['git','rev-parse','HEAD'],cwd=root,text=True).strip()
assert not subprocess.check_output(['git','status','--porcelain'],cwd=root)
fingerprint=sorted((d.metadata['Name'],d.version) for d in importlib.metadata.distributions())
(out/'dependencies.json').write_text(json.dumps(dict(python=sys.version,executable=sys.executable,packages=fingerprint),indent=2)+'\n')
for name,argv in [('snapshot',[sys.executable,'-m','pytest','-q','tests/control/test_s1_snapshot.py']),('lint',['/Users/vizhangkk/Desktop/strata memory/parallel-development/E06/strata-memory-dev/.venv-e06/bin/python','-m','ruff','check','strata_memory/control/service.py','tests/control/test_s1_snapshot.py'])]:
 r=dict(source_sha=head,argv=argv,cwd=str(root),started_at=datetime.datetime.now(datetime.timezone.utc).isoformat())
 with (out/(name+'.log')).open('wb') as f:p=subprocess.run(argv,cwd=root,stdout=f,stderr=subprocess.STDOUT,timeout=60)
 r.update(exit_code=p.returncode,ended_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),log_sha256=hashlib.sha256((out/(name+'.log')).read_bytes()).hexdigest(),dependencies_unchanged=fingerprint==sorted((d.metadata['Name'],d.version) for d in importlib.metadata.distributions()))
 (out/(name+'.json')).write_text(json.dumps(r,indent=2)+'\n');print(name,p.returncode);assert p.returncode==0
assert not subprocess.check_output(['git','status','--porcelain'],cwd=root)
