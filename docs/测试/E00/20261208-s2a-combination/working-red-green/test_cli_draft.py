import importlib
import json
import sqlite3
import pytest
from strata_memory.governance.project_access import ProjectAccessRegistry


def test_cli_rejects_missing_experimental_flag_without_opening_bootstrap(tmp_path, capsys):
    try:
        cli=importlib.import_module('strata_memory.control.trust_cli')
    except ModuleNotFoundError:
        pytest.fail('S2 CLI not implemented')
    assert cli.main(['migrate-stage','--bootstrap',str(tmp_path/'missing-secret')])==2
    output=capsys.readouterr()
    assert output.out=='{"status":"unavailable"}\n'
    assert 'missing-secret' not in output.out+output.err
    assert list(tmp_path.iterdir())==[]


@pytest.mark.parametrize('marker',['trust_stage_candidates','trust_stage_audit'])
def test_staging_marker_disallows_legacy_downgrade(tmp_path,marker):
    path=tmp_path/'registry.db';registry=ProjectAccessRegistry(path)
    with sqlite3.connect(path) as connection:connection.execute('CREATE TABLE '+marker+'(id TEXT)')
    with pytest.raises(ValueError,match='Controlled registry'):ProjectAccessRegistry.open_existing(path)
    with pytest.raises(ValueError,match='Controlled registry'):
        with registry._conn():pytest.fail('downgraded staging registry')


def test_cli_input_limit_checked_before_read(tmp_path,monkeypatch):
    from strata_memory.control import trust_cli as cli
    path=tmp_path/'oversized.json';path.write_bytes(b'x'*17)
    def forbidden_read(*args):pytest.fail('oversized input reached read')
    monkeypatch.setattr(cli.os,'read',forbidden_read)
    with pytest.raises(ValueError):cli._read_limited(path,16)


def test_cli_refuses_symbolic_input_and_accepts_bounded_regular_file(tmp_path):
    from strata_memory.control import trust_cli as cli
    path=tmp_path/'source.json';path.write_bytes(b'{}');path.chmod(0o600)
    assert cli._read_limited(path,2)==b'{}'
    alias=tmp_path/'alias.json';alias.symlink_to(path)
    with pytest.raises(OSError):cli._read_limited(alias,2)


def test_cli_unknown_arguments_do_not_echo_private_path(capsys):
    from strata_memory.control import trust_cli as cli
    assert cli.main(['stage','--bootstrap','private-admin','--unknown-secret-argument'])==2
    result=capsys.readouterr()
    assert result.out=='{"status":"unavailable"}\n' and result.err==''


def test_real_admin_cli_migrate_stage_and_read(tmp_path,capsys):
    from test_s2_stage import setup_experiment, declarations
    from strata_memory.control import trust_cli as cli
    _,store,bootstrap,authority=setup_experiment(tmp_path)
    common=['--experimental','--bootstrap',str(bootstrap)]
    assert cli.main(['migrate-stage',*common])==0
    assert json.loads(capsys.readouterr().out)['status']=='migrated'
    config,manifest=declarations()
    config_path=tmp_path/'config.json';config_path.write_text(json.dumps(config))
    manifest_path=tmp_path/'manifest.json';manifest_path.write_text(json.dumps(manifest))
    assert cli.main(['stage',*common,'--config',str(config_path),'--manifest',str(manifest_path),
                     '--expected-activation-id',authority['activation_id'],
                     '--expected-activation-generation',str(authority['activation_generation']),
                     '--request-key','cli-fixture'])==0
    result=json.loads(capsys.readouterr().out)
    assert result['status']=='staged_unverified' and result['decision_authenticated'] is False
    assert cli.main(['read-staged',*common,'--stage-id',result['stage_id']])==0
    stored=json.loads(capsys.readouterr().out)
    assert stored['coverage_evaluated'] is False
    assert json.loads(stored['config_utf8'])==config
    assert json.loads(stored['manifest_utf8'])==manifest
