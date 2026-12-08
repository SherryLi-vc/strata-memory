import sys,json,importlib
from pathlib import Path
from datetime import datetime,timezone
root=Path(sys.argv[1]).resolve();sys.path.insert(0,str(root))
for name in ['strata_memory.algorithms.evidence_reference','strata_memory.pipeline.recall','strata_memory.remote.facade','strata_memory.control.trust_stage','strata_memory.control.trust_cli','strata_memory.algorithms.budget_contracts','strata_memory.algorithms.graph','strata_memory.algorithms.recovery_optimizer','strata_memory.control.service','strata_memory.algorithms.contracts','strata_memory.algorithms.evidence','strata_memory.algorithms.temporal','strata_memory.algorithms.decision_contracts','strata_memory.intelligence.providers.openrouter_jev','strata_memory.intelligence.configuration']:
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
ranking=runpy.run_path(str(Path(sys.argv[4]).parents[1]/'test_recall_ranking_r2.py'))
with tempfile.TemporaryDirectory(prefix='r2-installed-') as temporary, pytest.MonkeyPatch.context() as mp:
 env=ranking['env'].__wrapped__(Path(temporary).resolve(),mp)
 ranking['test_real_relevance_priority_serialization_and_touch'](env,'shallow')
 print('installed R2 real SQLite ordering/serialization/touch PASS')
from strata_memory.intelligence import configuration as config
for name in ['lite','standard','intelligent','predictive-research','openrouter-decision']:
 p=config.parse_settings(config.read_profile(name));assert p.valid
 assert all(not getattr(p.settings,c).capability.enabled for c in ['reranker','decision','llm','prediction'])
 print(name,'installed profile disabled PASS')
