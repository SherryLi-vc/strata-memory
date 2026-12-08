"""Static design vectors only; not the proposed production encoder/parser."""
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).parent
scope = dict(tenant_id='', user_id='synthetic-user', binding_id='synthetic-binding',
             project_id='synthetic-project', memory_space_id='synthetic-space', module_id=None)
common = dict(contract_version='strata.decision/1', purpose='synthetic_shadow',
              model=dict(gateway='openrouter', requested_model='typesafe/jev-1.14'),
              scope=scope, authz_snapshot_ref=None, reservation_id=None)
vectors = [
    ('three-types', dict(common, request_id='synthetic-three', state='Synthetic.', questions=[
        dict(id='z_check', type='noul', instructions='Check.'),
        dict(id='a_choice', type='choice', instructions='Choose.', criteria=[
            dict(label='z_last', description='First option'), dict(label='a_first', description='Second option')]),
        dict(id='m_score', type='score', instructions='Rate.', criteria=['Low', 'Medium', 'High'])]),
     b'{"model":"typesafe/jev-1.14","state":"Synthetic.","questions":{"z_check":{"type":"noul","instructions":"Check."},"a_choice":{"type":"choice","instructions":"Choose.","criteria":{"z_last":"First option","a_first":"Second option"}},"m_score":{"type":"score","instructions":"Rate.","criteria":["Low","Medium","High"]}}}'),
    ('unicode-escapes', dict(common, request_id='synthetic-unicode', state='记忆\n"Q"\\path/\t', questions=[
        dict(id='z', type='choice', instructions='选一个。', criteria=[
            dict(label='后', description='先列'), dict(label='前', description='后列')])]),
     '{"model":"typesafe/jev-1.14","state":"记忆\\n\\"Q\\"\\\\path/\\t","questions":{"z":{"type":"choice","instructions":"选一个。","criteria":{"后":"先列","前":"后列"}}}}'.encode('utf-8')),
]
manifest = {'kind': 'static_design_vectors_not_product_test_results', 'wire_version': 'jev-wire/1', 'vectors': []}
for name, request, wire in vectors:
    # Check only JSON syntax and file integrity; no encoder under test is invoked.
    json.loads(wire)
    (ROOT / f'{name}.request.json').write_text(json.dumps(request, ensure_ascii=False, indent=2) + '\n')
    (ROOT / f'{name}.wire.json').write_bytes(wire)
    manifest['vectors'].append(dict(id=name, request_path=f'{name}.request.json',
        wire_path=f'{name}.wire.json', byte_length=len(wire), sha256=hashlib.sha256(wire).hexdigest(),
        trailing_lf=False, synthetic_only=True, product_execution='not_run'))
(ROOT / 'golden-manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n')
