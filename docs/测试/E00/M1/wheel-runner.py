import ast, datetime, hashlib, json, os, pathlib, subprocess, zipfile
root=pathlib.Path('/Users/vizhangkk/Desktop/strata memory/parallel-development/E00/candidates/20261208-10-m1/strata-memory-dev')
out=root.parent/'verification-wheel-01';out.mkdir(exist_ok=False)
python='/Users/vizhangkk/Desktop/strata memory/parallel-development/E06/strata-memory-dev/.venv-e06/bin/python'
source=subprocess.check_output(['git','rev-parse','HEAD'],cwd=root,text=True).strip()
def run(name,argv,cwd):
 r=dict(source_sha=source,argv=argv,cwd=str(cwd),started_at=datetime.datetime.now(datetime.timezone.utc).isoformat())
 with (out/(name+'.log')).open('wb') as f:p=subprocess.run(argv,cwd=cwd,stdout=f,stderr=subprocess.STDOUT,timeout=120)
 r.update(ended_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),exit_code=p.returncode)
 (out/(name+'.json')).write_text(json.dumps(r,indent=2)+'\n');assert p.returncode==0,(name,p.returncode)
run('build',[python,'-m','pip','wheel','--no-index','--no-deps','--no-build-isolation','--wheel-dir',str(out/'wheel'),str(root)],out)
wheel=next((out/'wheel').glob('*.whl'));target=out/'installed'
run('install',[python,'-m','pip','install','--no-index','--no-deps','--target',str(target),str(wheel)],out)
with zipfile.ZipFile(wheel) as z:
 files={n:hashlib.sha256(z.read(n)).hexdigest() for n in z.namelist() if n.startswith('strata_memory/') and n.endswith(('.py','.json'))}
 for name,h in files.items():assert hashlib.sha256((root/name).read_bytes()).hexdigest()==h
 required=['strata_memory/control/reservation.py','strata_memory/governance/remote_recall.py','strata_memory/application/remote_semantic.py','strata_memory/control/trust_config.py','strata_memory/algorithms/evidence_binding.py','strata_memory/algorithms/evidence_assessment.py','strata_memory/embedding/siliconflow_semantic.py','strata_memory/intelligence/providers/remote_semantic.py','strata_memory/algorithms/evidence_reference.py','strata_memory/pipeline/recall.py','strata_memory/pipeline/scoring_signals.py','strata_memory/remote/facade.py','strata_memory/control/trust_stage.py','strata_memory/control/trust_cli.py','strata_memory/algorithms/budget_contracts.py','strata_memory/algorithms/graph.py','strata_memory/algorithms/recovery_optimizer.py','strata_memory/control/service.py','strata_memory/algorithms/contracts.py','strata_memory/algorithms/decision_contracts.py','strata_memory/algorithms/evidence.py','strata_memory/algorithms/temporal.py','strata_memory/intelligence/providers/openrouter_jev.py']
 assert all(n in files for n in required)
 assert len([n for n in files if n.startswith('strata_memory/intelligence/profiles/')])==5
(out/'wheel-manifest.json').write_text(json.dumps(dict(source_sha=source,wheel_sha256=hashlib.sha256(wheel.read_bytes()).hexdigest(),files=files),indent=2)+'\n')

import shutil
shutil.copytree(root/'tests',out/'tests',ignore=shutil.ignore_patterns('__pycache__'))
(out/'pytest.ini').write_text('[pytest]\nasyncio_mode = auto\n')
check="""import sys, pathlib, json, importlib, pytest
out=pathlib.Path(__file__).parent
sys.path.insert(0,str(out/'installed'))
sys.path.insert(1,str(out))
for name in ['strata_memory.control.reservation','strata_memory.governance.remote_recall','strata_memory.application.remote_semantic','strata_memory.application.project_memory']:
 m=importlib.import_module(name)
 assert pathlib.Path(m.__file__).resolve().is_relative_to(out/'installed')
 print(name,'installed source PASS')
result=pytest.main(['-q','-c',str(out/'pytest.ini'),str(out/'tests/test_rs1_project_recall.py')+'::test_real_entry_final_wire_digest_and_one_touch',str(out/'tests/test_rs1_project_recall.py')+'::test_default_none_does_not_migrate',str(out/'tests/test_remote_source_presence.py'),str(out/'tests/control/test_reservation.py')+'::test_prepare_replay_abort_and_other_pending',str(out/'tests/control/test_reservation.py')+'::test_reservation_markers_block_legacy'])
modules={name:str(pathlib.Path(m.__file__).resolve()) for name,m in sys.modules.items() if name.startswith('strata_memory') and getattr(m,'__file__',None)}
assert all(pathlib.Path(p).is_relative_to(out/'installed') for p in modules.values())
(out/'import-origins.json').write_text(json.dumps(modules,indent=2)+'\n')
raise SystemExit(result)
"""
(out/'check_installed.py').write_text(check)
run('installed-smoke',['/tmp/strata-explore-venv/bin/python',str(out/'check_installed.py')],out)
print(json.dumps(dict(source_sha=source,wheel_sha256=hashlib.sha256(wheel.read_bytes()).hexdigest(),result='pass')))
