import json
import sqlite3
import httpx
import pytest
from test_project_memory import env, payload
from strata_memory.application.project_memory import ProjectMemoryService
from strata_memory.application.remote_semantic import OfflineRemoteRecallController
from strata_memory.remote.facade import MemoryFacade
from strata_memory.governance.project_access import ProjectAccessRegistry


async def test_none_then_offline_source_and_projection(env):
    service, registry, tokens, _ = env
    with registry._conn() as c:
        before=set(c.execute('SELECT name FROM sqlite_schema').fetchall())
    result=await service.recall(tokens['a'],{'query':'amber'})
    assert result['semantic']['state']=='disabled'
    with registry._conn() as c:
        assert set(c.execute('SELECT name FROM sqlite_schema').fetchall())==before
    def reject(request):
        pytest.fail('No grant must never reach MockTransport')
    controller=OfflineRemoteRecallController.open(registry,transport=httpx.MockTransport(reject),secret_values={})
    facade=MemoryFacade(ProjectMemoryService(registry,remote_semantic=controller))
    remembered=await facade.call(tokens['a'],'strata_remember',payload(source={'kind':'document','ref':'synthetic-private-source'}))
    assert not remembered.isError
    result=await facade.call(tokens['a'],'strata_recall',{'query':'amber'})
    assert not result.isError
    assert json.loads(result.content[0].text)==result.structuredContent
    card=result.structuredContent['memories'][0]
    assert card['source_trust']=='caller_asserted'
    assert result.structuredContent['source_verification']=='not_checked'
    assert set(card['score_breakdown'])=={'ranking_policy','secondary_score'}
    assert card['score_breakdown']['ranking_policy']=='relevance_first_v1'
    assert 'synthetic-private-source' not in result.content[0].text
    assert '_source_claim_present' not in result.content[0].text
    assert not (await facade.call(tokens['b'],'strata_recall',{'query':'amber'})).structuredContent['memories']


@pytest.mark.parametrize('marker',['control_reservations','control_reservation_audit'])
def test_installed_marker_refuses_both_legacy_paths(tmp_path,marker):
    path=tmp_path/'registry.db';old=ProjectAccessRegistry(path)
    with sqlite3.connect(path) as c:c.execute('CREATE TABLE '+marker+'(id TEXT)')
    before=path.read_bytes()
    with pytest.raises(ValueError,match='Controlled registry'):ProjectAccessRegistry.open_existing(path)
    with pytest.raises(ValueError,match='Controlled registry'):
        with old._conn():pytest.fail('must refuse legacy connection')
    assert path.read_bytes()==before


def test_installed_control_capability(tmp_path):
    from test_reservation import setup
    service,store,_,base=setup(tmp_path)
    op=service.prepare(binding_id='b',kind='reserve_delete',payload_digest='a'*64,expected=base,request_key='installed')
    assert op.status=='reserved' and op.execution_capability=='control_prepare_only' and op.business_applied is False
    assert not hasattr(service,'apply')
    end=service.abort_unapplied(binding_id='b',operation_id=op.operation_id,expected_reserved=op.reserved)
    assert end.status=='aborted' and end.reserved==op.reserved and end.business_applied is False
