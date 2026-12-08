import sys,json,importlib
from pathlib import Path
from datetime import datetime,timezone
root=Path(sys.argv[1]).resolve();sys.path.insert(0,str(root))
for name in ['strata_memory.control.service','strata_memory.algorithms.contracts','strata_memory.algorithms.evidence','strata_memory.algorithms.temporal','strata_memory.algorithms.decision_contracts','strata_memory.intelligence.providers.openrouter_jev','strata_memory.intelligence.configuration']:
 m=importlib.import_module(name);assert Path(m.__file__).resolve().is_relative_to(root);print(name,'installed import PASS')
from strata_memory.algorithms import decision_contracts as dto
from strata_memory.intelligence.providers import openrouter_jev as parser
req=dto.parse_decision_request(Path(sys.argv[2]).read_bytes())
result=parser.parse_jev_response(req,Path(sys.argv[3]).read_bytes(),observed_at=datetime(2026,12,8,tzinfo=timezone.utc))
assert type(result) is dto.DecisionParseResult and result.response.status=='ok'
assert result.response.request_id==req.request_id
print('E07 real E05 DTO installed roundtrip PASS')
from strata_memory.intelligence import configuration as config
for name in ['lite','standard','intelligent','predictive-research','openrouter-decision']:
 p=config.parse_settings(config.read_profile(name));assert p.valid
 assert all(not getattr(p.settings,c).capability.enabled for c in ['reranker','decision','llm','prediction'])
 print(name,'installed profile disabled PASS')
