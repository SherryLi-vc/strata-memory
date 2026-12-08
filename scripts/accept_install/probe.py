"""Exercise the installed distribution from outside the repository, without network."""
import argparse
import asyncio
import importlib.metadata as metadata
import json
import os
from pathlib import Path
import subprocess
import sys

TOOLS = ['strata_init', 'commit_memory', 'promote_session', 'recall_context',
         'expand_memory_detail', 'forget_memory', 'export_memories', 'strata_doctor',
         'strata_rebuild_index', 'strata_stats', 'strata_project', 'strata_digest', 'strata_hygiene']
WRAPPER = "import sys,runpy; assert 'network_guard' in sys.modules; sys.argv=sys.argv[1:]; runpy.run_path(sys.argv[0],run_name='__main__')"


async def stdio(executable, env):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    params = StdioServerParameters(command=sys.executable, args=['-c', WRAPPER, str(executable)], env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            initialized = await session.initialize()
            names = [tool.name for tool in (await session.list_tools()).tools]
            assert names == TOOLS, names
            return {'version': initialized.serverInfo.version, 'tools': names, 'transport': 'real-stdio'}


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--palace', required=True, type=Path)
    parser.add_argument('--profile', choices=['base', 'remote'], default='base')
    args = parser.parse_args()
    # Fail before filesystem or model activity when invoked outside the guarded runner.
    if 'network_guard' not in sys.modules or os.environ.get('E03_GUARD_ACTIVE') != '1':
        parser.error('E03_GUARD_REQUIRED: invoke through accept_install/run.py')
    args.palace.mkdir(exist_ok=False)
    result = {'checks': {}, 'profile': args.profile, 'backend': None}
    def check(name, fn):
        try:
            detail = fn()
            result['checks'][name] = {'status': 'pass', 'detail': detail}
        except Exception as exc:
            result['checks'][name] = {'status': 'fail', 'error': type(exc).__name__+': '+str(exc)}
    import strata_memory
    from strata_memory.config import load_config
    def installed():
        path = Path(strata_memory.__file__).resolve()
        assert path.is_relative_to(Path(sys.prefix).resolve()), path
        assert metadata.version('strata-memory-mcp') == strata_memory.__version__
        assert 'network_guard' in sys.modules
        return {'path': str(path), 'version': strata_memory.__version__}
    check('installed-wheel', installed)
    def dependencies():
        names = {d.metadata['Name'].lower().replace('_','-') for d in metadata.distributions()}
        assert not names & {'torch','tensorflow','onnxruntime','fastembed','sentence-transformers','chromadb'}
        if args.profile == 'remote':
            for name, version in {'mcp':'1.27.2','uvicorn':'0.49.0','starlette':'1.2.1','jsonschema':'4.26.0'}.items():
                assert metadata.version(name) == version
            import strata_memory.remote.server  # noqa: F401
        return sorted(names)
    check('dependencies', dependencies)
    def configurations():
        # Config compatibility is read-only: remove probe provider override temporarily.
        inherited = os.environ.pop('STRATA_EMBEDDING_PROVIDER', None)
        try:
            folder = args.palace/'config-fixtures'
            folder.mkdir()
            assert load_config(str(folder)).embedding.provider == 'local'
            (folder/'config.json').write_text('{"version":"0.2.0","mode":"personal"}')
            assert load_config(str(folder)).embedding.provider == 'siliconflow'
            (folder/'config.json').write_text(json.dumps({'embedding': {
                'provider':'openai_compatible','base_url':'http://127.0.0.1:9999/v1','model':'synthetic'}}))
            cfg = load_config(str(folder))
            assert (cfg.embedding.provider, cfg.embedding.base_url, cfg.embedding.model) == (
                'openai_compatible','http://127.0.0.1:9999/v1','synthetic')
            return ['missing-local', 'legacy-siliconflow', 'explicit-preserved']
        finally:
            if inherited is not None:
                os.environ['STRATA_EMBEDDING_PROVIDER'] = inherited
    check('old-config', configurations)
    from strata_memory.embedding.local import LocalEmbeddingProvider
    provider = LocalEmbeddingProvider(dimension=384)
    try:
        vector = await provider.embed('Synthetic violet endpoint uses port 9019.')
        assert len(vector) == 384 and any(vector)
        assert provider.backend == 'hashing'
        result['backend'] = provider.backend
        result['checks']['hash-embedding'] = {'status':'pass'}
    except Exception as exc:
        result['checks']['hash-embedding'] = {'status':'fail','error':str(exc)}
    executable = Path(sys.executable).parent/'strata-memory-mcp'
    env = dict(os.environ, STRATA_PALACE=str(args.palace/'runtime'))
    def cli(command, arguments=(), input_text=None):
        cp = subprocess.run([sys.executable, '-c', WRAPPER, str(executable), command, *arguments],
                            env=env, input=input_text, capture_output=True, text=True, timeout=30)
        assert cp.returncode == 0, cp.stderr + cp.stdout
        if command == 'doctor':
            assert json.loads(cp.stdout)['healthy'] is True, cp.stdout
        if command == 'export':
            assert json.loads(cp.stdout)['count'] == 0
        return {'exit_code':cp.returncode,'stdout':cp.stdout,'stderr':cp.stderr}
    for cmd, args_, inp in [('--help',(),None), ('init',(),'\n\n'), ('doctor',(),None),
                           ('stats',(),None), ('export',('--user','synthetic'),None)]:
        check('cli-'+cmd, lambda cmd=cmd,args_=args_,inp=inp: cli(cmd,args_,inp))
    if args.profile == 'remote':
        def remote_help():
            cp = subprocess.run([sys.executable, '-c', WRAPPER,
                str(executable.with_name('strata-memory-remote')), '--help'],
                env=env,capture_output=True,text=True,timeout=30)
            assert cp.returncode == 0, cp.stderr
            return cp.stdout
        check('remote-help', remote_help)
    try:
        result['checks']['stdio'] = {'status':'pass','detail':await asyncio.wait_for(stdio(executable, env),30)}
    except Exception as exc:
        result['checks']['stdio'] = {'status':'fail','error':type(exc).__name__+': '+str(exc)}
    args.output.write_text(json.dumps(result,indent=2)+'\n')
    return 1 if any(c['status']=='fail' for c in result['checks'].values()) else 0


if __name__ == '__main__':
    raise SystemExit(asyncio.run(main()))
