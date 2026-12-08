"""Build and install a wheel in independent venvs, with attributable evidence."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import signal
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def result_code(statuses):
    statuses = list(statuses)
    if 'fail' in statuses:
        return 1
    return 0 if statuses and all(s == 'pass' for s in statuses) else 2


def clean_env(output):
    # Allowlist avoids cloud keys, proxy settings, user Python config, and pip config.
    env = {k: os.environ[k] for k in ('PATH', 'SYSTEMROOT', 'TMPDIR', 'LANG') if k in os.environ}
    env.update(PYTHONNOUSERSITE='1', PIP_CONFIG_FILE=os.devnull,
               PIP_DISABLE_PIP_VERSION_CHECK='1', PIP_NO_CACHE_DIR='1',
               XDG_CACHE_HOME=str(output / 'cache'))
    return env


def guarded_env(output, events):
    guard = output / 'guard'
    guard.mkdir(exist_ok=True)
    shutil.copyfile(HERE / 'network_guard.py', guard / 'network_guard.py')
    (guard / 'sitecustomize.py').write_text('from network_guard import install\ninstall()\n')
    env = clean_env(output)
    env.update(PYTHONPATH=str(guard), E03_NETWORK_EVENTS=str(events),
               STRATA_EMBEDDING_PROVIDER='local', STRATA_LOCAL_EMBED_BACKEND='hash',
               HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1')
    return env


def command(argv, *, cwd, env, log, timeout=180, input_text=None):
    with log.open('w') as stream:
        proc = subprocess.Popen([str(a) for a in argv], cwd=cwd, env=env,
            stdin=subprocess.PIPE, stdout=stream, stderr=subprocess.STDOUT,
            text=True, start_new_session=True)
        try:
            proc.communicate(input_text, timeout=timeout)
            code = proc.returncode
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            stream.write('\nE03_TIMEOUT\n')
            code = 124
    return {'argv': [str(a) for a in argv], 'exit_code': code, 'log': log.name,
            'status': 'pass' if code == 0 else 'fail'}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--python', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--wheelhouse', type=Path)
    args = parser.parse_args(argv)
    out = args.output.absolute()
    try:
        out.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        parser.error('OUTPUT_EXISTS: choose a new directory')
    env = clean_env(out)
    report = dict(schema_version=1, source_sha=subprocess.check_output(
        ['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
        dirty=bool(subprocess.check_output(['git', 'status', '--porcelain'], cwd=ROOT)),
        started_at=datetime.now(timezone.utc).isoformat(), os=platform.platform(),
        arch=platform.machine(), commands=[], checks={},
        inputs={str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(HERE.glob('*.py'))})
    def run(name, argv, **kwargs):
        row = command(argv, cwd=out, env=kwargs.pop('env', env), log=out / (name+'.log'), **kwargs)
        report['commands'].append(row)
        return row['exit_code'] == 0
    index = ['--no-index', '--find-links', str(args.wheelhouse.absolute())] if args.wheelhouse else []
    try:
        if not run('python', [args.python, '-c',
                'import sys;print(sys.version);assert sys.version_info >= (3,11)']):
            report['checks']['python'] = 'fail'
        else:
            report['python'] = (out/'python.log').read_text().strip()
            build = out/'build-env/bin/python'
            built = (run('build-venv', [args.python, '-m', 'venv', out/'build-env'])
                and run('build-deps', [build, '-m', 'pip', 'install', *index, 'setuptools>=68', 'wheel'])
                and run('wheel', [build, '-m', 'pip', 'wheel', '--no-deps', '--no-build-isolation',
                                 '--wheel-dir', out/'wheels', ROOT]))
            report['checks']['build'] = 'pass' if built else 'fail'
            if built:
                wheel, = (out/'wheels').glob('strata_memory_mcp-*.whl')
                report['wheel'] = {'file': wheel.name, 'sha256': hashlib.sha256(wheel.read_bytes()).hexdigest()}
                for profile in ('base', 'remote'):
                    py = out/f'{profile}-env/bin/python'
                    installed = (run(profile+'-venv', [args.python, '-m', 'venv', py.parents[1]])
                        and run(profile+'-install', [py, '-m', 'pip', 'install', *index,
                            str(wheel) + ('[remote]' if profile == 'remote' else '')])
                        and run(profile+'-check', [py, '-m', 'pip', 'check']))
                    report['checks'][profile+'-install'] = 'pass' if installed else 'fail'
                    if not installed:
                        continue
                    run(profile+'-freeze', [py, '-m', 'pip', 'freeze', '--all'])
                    events = out / (profile+'-events.jsonl')
                    probe_env = guarded_env(out, events)
                    # Separate negative self-test evidence from workload event count.
                    self_env = dict(probe_env, E03_NETWORK_EVENTS=str(out/(profile+'-selftest.jsonl')))
                    check = run(profile+'-guard-selftest', [py, '-c',
                        "import socket; socket.create_connection(('example.invalid',443))"], env=self_env)
                    self_log = out/(profile+'-selftest.jsonl')
                    guard_ok = not check and self_log.exists() and 'E03_NETWORK_BLOCKED' in (
                        out/(profile+'-guard-selftest.log')).read_text()
                    report['commands'][-1]['expected_exit_code'] = 1
                    report['commands'][-1]['status'] = 'pass' if guard_ok else 'fail'
                    ok = run(profile+'-probe', [py, HERE/'probe.py', '--output', out/(profile+'-probe.json'),
                              '--palace', out/(profile+'-palace'), '--profile', profile], env=probe_env)
                    no_events = not events.exists() or not events.read_text().strip()
                    report['checks'][profile+'-probe'] = 'pass' if ok and guard_ok and no_events else 'fail'
                    report['checks'][profile+'-network'] = 'pass' if guard_ok and no_events and ok else 'fail'
    except Exception as exc:
        report['checks']['runner'] = 'fail'
        report['error'] = type(exc).__name__ + ': ' + str(exc)
    report['checks']['semantic-local-no-egress'] = 'blocked'
    report['limitations'] = ['No semantic weights or native-network isolation supplied; hashing is not semantic acceptance.',
                             'No real HTTP/Gateway test; no historical release binary tested.']
    report['finished_at'] = datetime.now(timezone.utc).isoformat()
    code = result_code([*report['checks'].values(), *(r['status'] for r in report['commands'])])
    report['exit_code'] = code
    (out/'report.json').write_text(json.dumps(report, indent=2)+'\n')
    print(json.dumps({'report': str(out/'report.json'), 'exit_code': code}))
    return code


if __name__ == '__main__':
    raise SystemExit(main())
