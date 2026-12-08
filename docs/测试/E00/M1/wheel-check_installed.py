import sys, pathlib, json, importlib, pytest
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
