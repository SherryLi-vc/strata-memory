import datetime,hashlib,importlib.metadata,json,pathlib,subprocess,sys
root=pathlib.Path(sys.argv[1]);out=pathlib.Path(sys.argv[2]);out.mkdir(exist_ok=False)
head=subprocess.check_output(['git','rev-parse','HEAD'],cwd=root,text=True).strip();assert not subprocess.check_output(['git','status','--porcelain'],cwd=root)
fingerprint=lambda:sorted((d.metadata['Name'],d.version) for d in importlib.metadata.distributions())
before=fingerprint();(out/'dependencies-before.json').write_text(json.dumps(dict(executable=sys.executable,python=sys.version,packages=before),indent=2)+'\n')
files=sys.argv[3:];argv=[sys.executable,'-m','pytest','-q',*files];result=dict(source_sha=head,cwd=str(root),argv=argv,started_at=datetime.datetime.now(datetime.timezone.utc).isoformat())
with (out/'stdout.log').open('wb') as f:
 try:p=subprocess.run(argv,cwd=root,stdout=f,stderr=subprocess.STDOUT,timeout=180);result['exit_code']=p.returncode
 except subprocess.TimeoutExpired:result['exit_code']=124;result['timeout']=True
result['ended_at']=datetime.datetime.now(datetime.timezone.utc).isoformat();after=fingerprint();result['dependency_fingerprint_equal']=before==after;result['source_clean_after']=not subprocess.check_output(['git','status','--porcelain'],cwd=root)
(out/'dependencies-after.json').write_text(json.dumps(dict(executable=sys.executable,python=sys.version,packages=after),indent=2)+'\n');result['files']={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in out.iterdir() if p.is_file()};(out/'result.json').write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result));sys.exit(result['exit_code'])
