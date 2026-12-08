import sys,pathlib,json,hashlib
r=pathlib.Path(__file__).parent
sys.path[:0]=[str(r/'installed'),str(r/'helpers')]
import pytest
code=pytest.main(['-vv','-p','pytest_asyncio.plugin','-p','no:cacheprovider','-c',str(r/'pytest.ini'),'--basetemp',str(r/'temp'),str(r/'test_m1.py'),str(r/'helpers/test_rs1_project_recall.py')+'::test_r2_relevance_primary_retained'])
loaded={}
for name,m in list(sys.modules.items()):
 p=getattr(m,'__file__',None)
 if name.startswith('strata_memory') and p:
  path=pathlib.Path(p).resolve();assert path.is_relative_to(r/'installed'),p
  loaded[name]={'path':str(path),'sha256':hashlib.sha256(path.read_bytes()).hexdigest()}
(r/'loaded.json').write_text(json.dumps(loaded,indent=2))
raise SystemExit(code)
