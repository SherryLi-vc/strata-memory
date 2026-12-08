import ast, datetime, hashlib, json, os, pathlib, subprocess, zipfile
root=pathlib.Path('/Users/vizhangkk/Desktop/strata memory/parallel-development/E00/candidates/20261208-08-next-combined/strata-memory-dev')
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
 required=['strata_memory/control/trust_config.py','strata_memory/algorithms/evidence_binding.py','strata_memory/algorithms/evidence_assessment.py','strata_memory/embedding/siliconflow_semantic.py','strata_memory/intelligence/providers/remote_semantic.py','strata_memory/algorithms/evidence_reference.py','strata_memory/pipeline/recall.py','strata_memory/pipeline/scoring_signals.py','strata_memory/remote/facade.py','strata_memory/control/trust_stage.py','strata_memory/control/trust_cli.py','strata_memory/algorithms/budget_contracts.py','strata_memory/algorithms/graph.py','strata_memory/algorithms/recovery_optimizer.py','strata_memory/control/service.py','strata_memory/algorithms/contracts.py','strata_memory/algorithms/decision_contracts.py','strata_memory/algorithms/evidence.py','strata_memory/algorithms/temporal.py','strata_memory/intelligence/providers/openrouter_jev.py']
 assert all(n in files for n in required)
 assert len([n for n in files if n.startswith('strata_memory/intelligence/profiles/')])==5
(out/'wheel-manifest.json').write_text(json.dumps(dict(source_sha=source,wheel_sha256=hashlib.sha256(wheel.read_bytes()).hexdigest(),files=files),indent=2)+'\n')
request=root/'docs/设计/E05/decision-profile-01/three-types.request.json'
valid=next(ast.literal_eval(n.value) for n in ast.parse((root/'tests/test_openrouter_jev.py').read_text()).body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='VALID' for t in n.targets))
(out/'response.json').write_bytes(valid)
check='''import sys,json,importlib
from pathlib import Path
from datetime import datetime,timezone
root=Path(sys.argv[1]).resolve();sys.path.insert(0,str(root))
for name in ['strata_memory.control.trust_config','strata_memory.algorithms.evidence_binding','strata_memory.algorithms.evidence_assessment','strata_memory.embedding.siliconflow_semantic','strata_memory.intelligence.providers.remote_semantic','strata_memory.algorithms.evidence_reference','strata_memory.pipeline.recall','strata_memory.remote.facade','strata_memory.control.trust_stage','strata_memory.control.trust_cli','strata_memory.algorithms.budget_contracts','strata_memory.algorithms.graph','strata_memory.algorithms.recovery_optimizer','strata_memory.control.service','strata_memory.algorithms.contracts','strata_memory.algorithms.evidence','strata_memory.algorithms.temporal','strata_memory.algorithms.decision_contracts','strata_memory.intelligence.providers.openrouter_jev','strata_memory.intelligence.configuration']:
 m=importlib.import_module(name);assert Path(m.__file__).resolve().is_relative_to(root);print(name,'installed import PASS')
from strata_memory.algorithms import decision_contracts as dto
from strata_memory.intelligence.providers import openrouter_jev as parser
req=dto.parse_decision_request(Path(sys.argv[2]).read_bytes())
result=parser.parse_jev_response(req,Path(sys.argv[3]).read_bytes(),observed_at=datetime(2026,12,8,tzinfo=timezone.utc))
assert type(result) is dto.DecisionParseResult and result.response.status=='ok'
assert result.response.request_id==req.request_id
print('E07 real E05 DTO installed roundtrip PASS')
import tempfile,runpy
namespace=runpy.run_path(sys.argv[4])
with tempfile.TemporaryDirectory(prefix='s2-installed-') as temporary:
 service,store,bootstrap,authority=namespace['setup_experiment'](Path(temporary).resolve())
 assert service.migrate_stage().status=='migrated'
 config,manifest=namespace['declarations']()
 staged=namespace['stage'](service,authority,config,manifest)
 assert staged.status=='staged_unverified' and not staged.decision_authenticated and not staged.coverage_evaluated
 assert service.read_staged(stage_id=staged.stage_id).status=='stored_unverified'
 print('installed S2-A isolated stage/read remains unverified PASS')
import pytest
# Only test-helper directory is added: product imports have been verified under installed target.
sys.path.insert(0,str(Path(sys.argv[4]).parent))
config_tests=runpy.run_path(str(Path(sys.argv[4]).parent/'test_s2_config.py'))
with tempfile.TemporaryDirectory(prefix='b1-installed-') as temporary:
 service,stages,store,bootstrap,authority,created,_,_=config_tests['setup_config'](Path(temporary).resolve())
 assert service.migrate_config().status=='migrated'
 published=config_tests['publish'](service,authority,created)
 assert published.trust_state=='configured' and published.release_available is False
 assert service.read_current_config(binding_id='b').authentication=='local_admin_policy'
 print('installed B1 actual isolated publication/read configured only PASS')
from strata_memory.intelligence.providers.remote_semantic import unit_vector,rank_vectors
vector=[1.0]+[0.0]*1023
assert unit_vector(vector)==vector and rank_vectors(vector,[('fixture',vector)],1)==[('fixture',1.0)]
print('installed RS1 private math PASS; provider not instantiated, no secret/network')
ranking=runpy.run_path(str(Path(sys.argv[4]).parents[1]/'test_recall_ranking_r2.py'))
with tempfile.TemporaryDirectory(prefix='r2-installed-') as temporary, pytest.MonkeyPatch.context() as mp:
 env=ranking['env'].__wrapped__(Path(temporary).resolve(),mp)
 ranking['test_real_relevance_priority_serialization_and_touch'](env,'shallow')
 print('installed R2 real SQLite ordering/serialization/touch PASS')
from strata_memory.algorithms import evidence_assessment as assessment, evidence as evidence_module
vectors=Path(sys.argv[4]).parents[2]/'docs/设计/E05/evidence-matrix-03'
receipt=assessment.parse_verification_receipt((vectors/'receipt.canonical.json').read_bytes())
eligibility=assessment.parse_eligibility((vectors/'eligibility.canonical.json').read_bytes(),receipt=receipt)
assert evidence_module._match_declared_formal_use(expected_binding=receipt.binding,receipt=receipt,eligibility=eligibility) is evidence_module._DeclarationMatch.MATCH
print('installed Binding/Assessment/E08 real DTO declaration matching PASS; not trusted eligibility')
from strata_memory.intelligence import configuration as config
for name in ['lite','standard','intelligent','predictive-research','openrouter-decision']:
 p=config.parse_settings(config.read_profile(name));assert p.valid
 assert all(not getattr(p.settings,c).capability.enabled for c in ['reranker','decision','llm','prediction'])
 print(name,'installed profile disabled PASS')
'''
(out/'check_installed.py').write_text(check)
run('installed-smoke',['/tmp/strata-explore-venv/bin/python',str(out/'check_installed.py'),str(target),str(request),str(out/'response.json'),str(root/'tests/control/test_s2_stage.py')],out)
print(json.dumps(dict(source_sha=source,wheel_sha256=hashlib.sha256(wheel.read_bytes()).hexdigest(),result='pass')))
