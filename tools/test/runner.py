#!/usr/bin/env python3
"""One private, isolated and auditable test entrypoint."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import tempfile
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path: sys.path.insert(0,str(ROOT))
sys.path[:0] = [str(ROOT / 'packaging'), str(ROOT / 'backend/src')]
from tools.test import environment
from tools.test.manifest import audit,load_manifest,suite_paths
from tools.test.supervisor import Supervisor,alive,reap,write_json

DEFAULT_ROOT = ROOT / 'local_debug'
DETERMINISTIC = ['static','fast','node-fast','integration','native-pi','package','source','system-services']


def source_files(root: Path) -> list[Path]:
    result = subprocess.run(['git','ls-files','--cached','--others','--exclude-standard','-z'],cwd=root,capture_output=True,check=True)
    paths = [Path(os.fsdecode(value)) for value in result.stdout.split(b'\0') if value]
    if any(path.parts[0] == 'local_debug' for path in paths):
        raise RuntimeError('Private local_debug is tracked; refusing source capture')
    return sorted({path for path in paths if (root / path).is_file() and not any(part in {'node_modules','__pycache__','.pytest_cache'} for part in path.parts)})


def digest_source(root: Path, files: list[Path]) -> str:
    digest = hashlib.sha256()
    for relative in files:
        digest.update(str(relative).encode()+b'\0')
        digest.update((root / relative).read_bytes())
    return digest.hexdigest()


def changes(base: str | None) -> list[str]:
    command = ['git','diff','--name-only','-z',base or 'HEAD']
    changed = subprocess.check_output(command,cwd=ROOT).split(b'\0')
    changed += subprocess.check_output(['git','ls-files','--others','--exclude-standard','-z'],cwd=ROOT).split(b'\0')
    return sorted({os.fsdecode(path) for path in changed if path})


def select(args) -> tuple[list[str],list[dict]]:
    if args.command=='phone': return ['phone'],[{'reason':'explicit local Phone contract validation'}]
    if args.command in DETERMINISTIC: return [args.command],[{'reason':'explicit suite'}]
    if args.command=='verify': return DETERMINISTIC.copy(),[{'reason':'full deterministic validation'}]
    if args.command=='release': return ['release'],[{'reason':'accept the specified complete package bytes'}]
    if args.files:
        chosen=[]
        for name in DETERMINISTIC:
            if name == 'source': continue
            owned={str(Path(path).relative_to(ROOT)) for path in suite_paths(name)}
            if any(path in owned or any(value.startswith(path.rstrip('/')+'/') for value in owned) for path in args.files): chosen.append(name)
        if not chosen: raise ValueError('No suite owns the requested files')
        return ['static',*chosen],[{'reason':'explicit files','files':args.files}]
    scopes = [item.strip() for item in args.scope.split(',') if item.strip()] if args.scope else []
    paths = changes(args.base) if args.changed else []
    selected={'static','fast','node-fast'}
    reasons=[]
    path_rules=[
        (('docs/','README','LICENSE'),[], 'documentation'),
        (('backend/src/research_agent/research/',),['integration','native-pi'],'research behavior'),
        (('backend/src/research_agent/jobs/','backend/src/research_agent/artifacts/'),['integration','native-pi'],'scientific lifecycle'),
        (('apps/agent/runtime/','apps/agent/tools/'),['integration','native-pi','source'],'Pi and tool boundary'),
        (('apps/agent/','packages/link/','apps/relay/'),['integration','native-pi','source'],'product integration'),
        (('skills/','packs/','apps/agent/prompts/'),['integration','native-pi'],'resources and execution declarations'),
    ]
    scope_rules={
        'research': (['integration','native-pi'], 'research behavior'),
        'jobs': (['integration','native-pi'], 'scientific lifecycle'),
        'artifacts': (['integration','native-pi'], 'scientific lifecycle'),
        'pi': (['integration','native-pi','source'], 'Pi and tool boundary'),
        'tools': (['integration','native-pi','source'], 'Pi and tool boundary'),
        'host': (['integration','native-pi','source'], 'product integration'),
        'transport': (['integration','native-pi','source'], 'product integration'),
        'terminal': (['integration','native-pi','source'], 'product integration'),
        'skills': (['integration','native-pi'], 'resources and execution declarations'),
    }
    if not paths and not scopes:
        return DETERMINISTIC.copy(),[{'reason':'no bounded change scope; full validation'}]
    for path in paths:
        matches=[(suites,reason) for prefixes,suites,reason in path_rules if path.startswith(prefixes)]
        if matches:
            suites,reason=matches[0]
            selected.update(suites)
        else:
            selected.update(DETERMINISTIC)
            reason='unknown/shared/build/test infrastructure change expands to all deterministic suites'
        reasons.append({'path':path,'reason':reason})
    for scope in scopes:
        if scope in scope_rules:
            suites,reason=scope_rules[scope]
            selected.update(suites)
        else:
            selected.update(DETERMINISTIC)
            reason='unknown/shared/build/test infrastructure scope expands to all deterministic suites'
        reasons.append({'path':scope,'reason':reason})
    return [name for name in DETERMINISTIC if name in selected],reasons


def create_run(root: Path, plan: list[str], reasons: list[dict], replay: Path | None = None, *, seed: int | None = None) -> tuple[Path,dict]:
    capture_started=time.monotonic()
    run_id=time.strftime('%m%d%H%M%S')+'-'+uuid.uuid4().hex[:6]
    run=root / 'runs' / run_id
    for name in ('source','install','workspaces','logs','report','cache','config','config/home','data'):
        (run/name).mkdir(parents=True,exist_ok=True)
    (root/'t').mkdir(exist_ok=True)
    temporary_root=Path(tempfile.mkdtemp(prefix='',dir=root/'t'))
    (run/'tmp').symlink_to(temporary_root,target_is_directory=True)
    (root/'s').mkdir(exist_ok=True)
    while True:
        socket_root=root/'s'/uuid.uuid4().hex[:4]
        try:
            socket_root.mkdir()
            break
        except FileExistsError:
            continue
    if len(str(socket_root).encode())+64>107: raise ValueError('Test root is too long for Pi backend Unix sockets')
    (run/'sockets').symlink_to(socket_root,target_is_directory=True)
    source_root=replay / 'source' if replay else ROOT
    if replay:
        files=[path.relative_to(source_root) for path in source_root.rglob('*') if path.is_file() and not {'node_modules','.git'}.intersection(path.parts)]
    else: files=source_files(ROOT)
    digest=digest_source(source_root,files)
    for relative in files:
        source=source_root/relative
        if source.is_symlink() and not source.resolve().is_relative_to(source_root):
            raise RuntimeError('Source snapshot contains an external symlink')
        target=run/'source'/relative
        target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(source,target)
    if digest_source(source_root,files) != digest: raise RuntimeError('Source changed during capture; retry after edits settle')
    snapshot=run/'source'
    if digest_source(snapshot,files)!=digest: raise RuntimeError('Captured source bytes do not match the recorded source digest')
    for command in (['git','init','--quiet'],['git','add','--all','--force'],['git','-c','user.name=Local Test','-c','user.email=local@test.invalid','-c','commit.gpgsign=false','commit','--quiet','-m','Isolated test snapshot']):
        subprocess.run(command,cwd=snapshot,check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    commit=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
    dirty=bool(subprocess.check_output(['git','status','--porcelain'],cwd=ROOT))
    record={'dirty':dirty,'schema_version':'coragent-test-run/1','run_id':run_id,'socket_root':str(socket_root),'temporary_root':str(temporary_root),'source_sha256':digest,'commit':commit,
            'plan':plan,'selection':reasons,'seed':args_seed() if seed is None else seed,'created':time.time(),'capture_seconds':round(time.monotonic()-capture_started,3),'status':'running',
            'replay_of':replay.name if replay else None,'external':'not-authorized','results':[]}
    write_json(run/'run.json',record)
    return run,record


def args_seed() -> int:
    return int.from_bytes(os.urandom(4),'big')


def child_environment(root: Path, run: Path, dependencies: dict[str,Path]) -> dict[str,str]:
    # Do not inherit provider credentials, user plugins, Python paths or agents.
    tri_root = run / 'data' / 'tri'
    tri_root.mkdir(parents=True, exist_ok=True)
    # Installation tests get an isolated copy of the prepared public catalog;
    # the installer still verifies its pin before using it offline.
    pin = dependencies['pi'] / 'nix/model-catalog.json'
    if pin.is_file():
        revision = json.loads(pin.read_text())['revision']
        if not isinstance(revision, str) or not re.fullmatch(r'sha256-[0-9a-f]{64}', revision):
            raise ValueError('invalid prepared Pi model catalog pin')
        relative = Path('coragent/pi-model-catalog') / (revision + '.json')
        catalog = root / 'cache/xdg' / relative
        if catalog.is_file():
            target = run / 'cache' / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(catalog, target)
    env={name:os.environ[name] for name in ('PATH','LANG','LC_ALL','TERM','CI','GITHUB_ACTIONS','CORAGENT_TEST_CONDA') if name in os.environ}
    env.update({'HOME':str(run/'config/home'),'CORAGENT_HOST_ENV_ROOT':str(run/'install/host-envs'),'PYTHONNOUSERSITE':'1','PYTHONDONTWRITEBYTECODE':'1','PYTHONPATH':str(run/'source/backend/src')+os.pathsep+str(run/'source/packaging')+os.pathsep+str(run/'source'),
        'TMPDIR':str((run/'tmp').resolve()),'XDG_CONFIG_HOME':str(run/'config'),'XDG_CACHE_HOME':str(run/'cache'),
        'XDG_DATA_HOME':str(run/'data'),'XDG_RUNTIME_DIR':str((run/'sockets').resolve()),
        # TRI defaults to ./data when unset; pin its state inside this private
        # run so scheduler smoke tests cannot write into the source checkout.
        'TRI_DATA_DIR':str(tri_root.resolve()),'TRI_DB':str((tri_root/'tri.db').resolve()),
        'CORAGENT_TEST_SOCKET_ROOT':str((run/'sockets').resolve()),
        'CORAGENT_TEST_ENV_ROOT':str(root),'CORAGENT_TEST_ROOT':str((run/'tmp').resolve()),
        'CORAGENT_TEST_RUN_ROOT':str(run),'CORAGENT_TEST_DEPENDENCIES':json.dumps([str(path) for path in dependencies.values() if (path/'.prepared.json').is_file()]),'CORAGENT_PYTHON':str(dependencies['python']/'bin/python'),
        'CORAGENT_TEST_PI_RUNTIME_ROOT':str(dependencies['pi']),'CORAGENT_PI_RUNTIME_ROOT':str(dependencies['pi']),
        'PI_CODING_AGENT_DIR':str(run/'config/pi'),'PI_AGENT_DIR':str(run/'config/pi'),
        'npm_config_cache':str(root/'cache/npm'),'npm_config_offline':'true','PIP_CACHE_DIR':str(root/'cache/pip'),
        'CONDA_PKGS_DIRS':str(root/'cache/conda'),'OPENBLAS_NUM_THREADS':'1','OMP_NUM_THREADS':'1','MKL_NUM_THREADS':'1'})
    env['PATH']=str(root/'deps/toolchains/bin')+os.pathsep+str(dependencies['python']/'bin')+os.pathsep+str(dependencies['node']/'node_modules/.bin')+os.pathsep+env.get('PATH','/usr/bin:/bin')
    return env


def command_for(name: str, run: Path, dependencies: dict[str,Path], extra: list[str], files: list[str], workers: int) -> list[str]:
    source=run/'source'
    selected=load_manifest(source)['suites'][name]
    python=str(dependencies['python']/'bin/python')
    node=shutil.which('node')
    paths=suite_paths(name,source)
    if files: paths=[path for path in paths if any(str(Path(path).relative_to(source)) == value or str(Path(path).relative_to(source)).startswith(value.rstrip('/')+'/') for value in files)]
    kind=selected['kind']
    if kind=='flutter': return [python,str(source/'tools/test/phone.py'),*extra]
    if kind in ('pytest','systemd'):
        return [python,str(source/'tools/test/pytest_lane.py'),'--name',name,'--workers',str(workers),'--files',*paths,'--',*extra]
    if kind in ('node','node-native'):
        imports=['--import',str(dependencies['pi']/'packages/coding-agent/src/experimental/source-resolver.ts')] if kind=='node-native' else []
        return [node,*imports,'--test',f'--test-concurrency={workers}','--test-reporter=tap',*extra,*paths]
    if kind=='pytest-managed':
        return [python,str(source/'tools/test/installed.py'),'--workers',str(workers),'--files',*paths,'--',*extra]
    if kind=='package-check': return [python,str(source/'packaging/coragent_packaging/build/check_package.py'),*extra]
    if kind=='static': return [python,str(source/'tools/test/static.py')]
    if kind=='release':
        artifact=json.loads((run/'run.json').read_text())['artifact']
        return [python,str(source/'tools/test/release.py'),str(run/'install/artifact'/artifact['filename']),*(['--allow-dirty'] if artifact['allow_dirty'] else [])]
    raise ValueError(f'Unsupported deterministic suite {name}')


def root_for(run: Path) -> Path:
    return run.parents[1]


def inspect_case_results(run: Path, result: dict) -> None:
    # Only emit names drawn from the captured public test inventory. Never
    # publish case names/parameters, assertion messages, stdout or tracebacks.
    source = run / 'source'
    paths = {str(Path(path).relative_to(source)): Path(path) for path in suite_paths(result['suite'], source)}
    failed_files = set()
    failure_locations = set()
    # Public production locations also help diagnose failed boundaries without
    # exposing private test values, exception messages or log contents.
    location_paths = {**paths, **{str(relative): source / relative for relative in source_files(source)
                                 if relative.suffix in {'.py', '.mjs', '.js', '.ts'}}}
    def locate(text):
        import re
        for relative, absolute in location_paths.items():
            pattern = r'(?<![\w/.-])(?:file://)?(?:' + re.escape(str(absolute)) + '|' + re.escape(relative) + r'):([1-9]\d*):'
            lines = len(absolute.read_text().splitlines())
            for match in re.finditer(pattern, text):
                line = int(match[1])
                if line <= lines:
                    failure_locations.add(f'{relative}:{line}')
    path=run/'report'/f'{result["suite"]}.xml'
    reports = [path] if path.is_file() else sorted(path.parent.glob(f'{result["suite"]}-*.xml'))
    if reports:
        cases=[case for report in reports for case in ET.parse(report).iter('testcase')]
        skipped=sum(case.find('skipped') is not None for case in cases)
        result['cases']=len(cases)
        result['skipped']=skipped
        result['failures']=sum(case.find('failure') is not None for case in cases)
        result['errors']=sum(case.find('error') is not None for case in cases)
        for case in cases:
            if case.find('failure') is None and case.find('error') is None:
                continue
            for failure in [*case.findall('failure'), *case.findall('error')]:
                locate(failure.text or '')
            classname = case.get('classname', '')
            for relative, absolute in paths.items():
                module = relative.removesuffix('.py').replace('/', '.')
                if classname == module or classname.startswith(module + '.') or case.get('name') in (relative, str(absolute)):
                    failed_files.add(relative)
        if skipped and result['status']=='passed': result['status']='incomplete'
    elif result['suite'] in ('node-fast','native-pi'):
        text=(run/'logs'/f'{result["suite"]}.log').read_text(errors='replace')
        import re
        for key in ('tests','pass','fail','skipped'):
            match=re.search(r'^# '+key+r' (\d+)$',text,re.M)
            if match: result[key]=int(match.group(1))
        for block in re.split(r'^not ok \d+ - ', text, flags=re.M)[1:]:
            locate(block)
            location = re.search(r"^  location: ['\"]?(.+?):\d+:\d+['\"]?$", block, re.M)
            if location:
                for relative, absolute in paths.items():
                    if location[1] in (relative, str(absolute), absolute.as_uri()):
                        failed_files.add(relative)
        if result.get('skipped',0) and result['status']=='passed': result['status']='incomplete'
    if failed_files:
        result['failed_files'] = sorted(failed_files)
    if failure_locations:
        result['failure_locations'] = sorted(failure_locations)


def execution_config(args, previous=None):
    """Persist private invocation details; replay exactly the original shards."""
    if previous is not None:
        if any((
            args.workers is not None, args.seed is not None, args.files, args.extra, args.timeout is not None,
            getattr(args, 'artifact', None) is not None, getattr(args, 'plugins_manifest', None) is not None,
            getattr(args, 'allow_dirty', False), getattr(args, 'scope', None) is not None,
            getattr(args, 'changed', False),
        )):
            raise ValueError('replay does not accept workers, seed, files, extra, timeout, scope, changed or release overrides')
        if 'execution' not in previous:
            raise ValueError('run predates reproducible execution metadata; start a new run with --seed')
        config = previous['execution']
        for name in ('workers', 'files', 'extra', 'timeout'):
            setattr(args, name, config[name])
        args.seed = previous['seed']
    else:
        args.workers = args.workers if args.workers is not None else max(1, min(8, (os.cpu_count() or 2) // 2))
        args.seed = args.seed if args.seed is not None else args_seed()
    if args.workers < 1 or not 0 <= args.seed <= 2**32 - 1:
        raise ValueError('workers must be positive and seed must be an unsigned 32-bit integer')
    if args.timeout is not None and args.timeout < 1:
        raise ValueError('timeout must be a positive integer')
    return {name: getattr(args, name) for name in ('workers', 'files', 'extra', 'timeout')}


def execute(args, root: Path, replay: Path | None = None) -> int:
    previous = None
    if replay:
        previous=json.loads((replay/'run.json').read_text())
        config = execution_config(args, previous)
        plan=[result['suite'] for result in previous['results'] if not args.failed or result['status']!='passed']
        if not plan: raise ValueError('Replay selection is empty')
        reasons=[{'reason':'replay original snapshot and dependencies'}]
    else:
        config = execution_config(args)
        plan,reasons=select(args)
    audit()
    run,record=create_run(root,plan,reasons,replay,seed=args.seed)
    record.update(seed=args.seed, execution=config)
    write_json(run/'run.json',record)
    audit(run/'source')
    if 'phone' in plan:
        from tools.test.phone import capture_phone
        capture_phone(args, root, run, record, replay)
    if 'release' in plan:
        from research_agent.foundation.io import file_sha256
        from tools.test.release_inputs import plugin_archives
        artifact = replay/'install/artifact'/previous['artifact']['filename'] if replay else args.artifact
        plugins_manifest = replay/'install/artifact/coragent-plugins-manifest.json' if replay else args.plugins_manifest
        if (artifact is None or artifact.is_symlink() or not artifact.is_file()
                or plugins_manifest is None or plugins_manifest.is_symlink() or not plugins_manifest.is_file()):
            raise ValueError('release requires regular --artifact and --plugins-manifest files')
        artifact = artifact.resolve()
        plugins_manifest = plugins_manifest.resolve()
        package_manifest = artifact.parent/'coragent-package-release.json'
        if package_manifest.is_symlink() or not package_manifest.is_file():
            raise ValueError('release requires a regular coragent-package-release.json alongside --artifact')
        version = json.loads(package_manifest.read_text())['package']['version']
        plugins = plugin_archives(plugins_manifest, version)
        directory=run/'install/artifact'
        directory.mkdir()
        for item in (artifact, package_manifest, *[Path(entry['path']) for entry in plugins.values()]):
            shutil.copy2(item,directory/item.name)
        shutil.copy2(plugins_manifest,directory/'coragent-plugins-manifest.json')
        plugin_archives(directory/'coragent-plugins-manifest.json', version)
        record['artifact']={'filename':artifact.name,'sha256':file_sha256(artifact),
                            'allow_dirty':previous['artifact']['allow_dirty'] if replay else args.allow_dirty}
        write_json(run/'run.json',record)
    dependencies={name:Path(value) for name,value in previous['dependencies'].items()} if replay else environment.dependency_paths(run/'source',root)
    record['dependencies']={name:str(path) for name,path in dependencies.items()}
    required={dependency for name in plan for dependency in load_manifest(run/'source')['suites'][name].get('requires',[])}
    missing=[name for name in required if not (dependencies[name]/'.prepared.json').is_file()]
    if missing:
        record.update(status='blocked',missing_dependencies=missing)
        write_json(run/'run.json',record)
        print(json.dumps({'run':run.name,'status':'blocked','missing_dependencies':missing}))
        return 2
    for name in sorted(required):
        environment.verify_receipt(run/'source', name, dependencies[name])
    if 'python' in required and not environment.probe(dependencies['python']/'bin/python'):
        raise RuntimeError('The selected managed Python failed its dependency probe')
    if 'pi' in required:
        verification=subprocess.run([sys.executable,str(run/'source/packaging/coragent_packaging/pi/prepare.py'),'--verify',str(dependencies['pi'])],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        if verification.returncode: raise RuntimeError('The selected Pi source failed pin and patch verification')
    record['toolchain']={'node':subprocess.check_output(['node','--version'],text=True).strip(),'python':subprocess.check_output([str(dependencies['python']/'bin/python'),'--version'],text=True).strip() if 'python' in required else None,'platform':sys.platform}
    write_json(run/'run.json',record)
    public = {'run':run.name,'seed':record['seed'],'workers':args.workers,'suites':plan,'toolchain':record['toolchain']}
    if args.files:
        # Only manifest-owned public source identifiers may enter CI output.
        public['files'] = sorted({str(Path(path).relative_to(run/'source')) for name in plan
            for path in suite_paths(name, run/'source')
            if any(str(Path(path).relative_to(run/'source')) == value or str(Path(path).relative_to(run/'source')).startswith(value.rstrip('/')+'/') for value in args.files)})
    print(json.dumps(public),flush=True)
    os.symlink(dependencies['node']/'node_modules',run/'source/node_modules',target_is_directory=True)
    env=child_environment(root,run,dependencies)
    if 'phone' in plan:
        env.update({'CORAGENT_SOURCE':str(run/'source'),
                    'CORAGENT_TEST_FLUTTER_ROOT':record['phone']['flutter'],
                    'PUB_CACHE':record['phone']['pub_cache'],
                    'CI':'true','FLUTTER_SUPPRESS_ANALYTICS':'true','DART_SUPPRESS_ANALYTICS':'true'})
    env['CORAGENT_TEST_SEED']=str(record['seed'])
    env['PYTHONHASHSEED']=str(record['seed'])
    write_json(root/'registry'/f'lease-{run.name}.json',{'run':str(run),'dependencies':record['dependencies']})
    supervisor=Supervisor(run)
    try:
        for name in plan:
            command=command_for(name,run,dependencies,args.extra,args.files,args.workers)
            suite_env = dict(env)
            if 'pi' not in load_manifest(run/'source')['suites'][name].get('requires', []):
                suite_env.pop('CORAGENT_PI_RUNTIME_ROOT', None)
                suite_env.pop('CORAGENT_TEST_PI_RUNTIME_ROOT', None)
            # Linux namespaces cover every descendant, including bash commands.
            if name=='system-services':
                from tools.test.units import prepare_units
                prepare_units(run,suite_env)
                command=['unshare','--user','--map-current-user','--keep-caps','--net','--mount',sys.executable,str(run/'source/tools/test/offline.py'),*command]
            else:
                command=['unshare','--user','--map-root-user','--net','--pid','--fork','--kill-child=KILL','--mount-proc',sys.executable,str(run/'source/tools/test/offline.py'),*command]
            result=supervisor.execute(command,cwd=run/'source',env=suite_env,name=name,timeout=args.timeout or load_manifest(run/'source')['suites'][name].get('timeout',600))
            inspect_case_results(run,result)
            record['results'].append(result)
            write_json(run/'run.json',record)
            public_keys = ('suite','status','seconds','cases','tests','pass','fail','failures','errors','skipped','failed_files','failure_locations')
            print(json.dumps({key:result[key] for key in public_keys if key in result}),flush=True)
            if supervisor.cancelled: break
    finally:
        from tools.test.units import cleanup_units
        units=cleanup_units(run)
        record['cleanup']=supervisor.close()
        record['cleanup']['units']=units
        if units['status']!='passed': record['cleanup']['status']='failed'
        if record['cleanup']['status']=='passed': shutil.rmtree(Path(record['socket_root']))
        record['finished']=time.time()
        record['status']='passed' if len(record['results'])==len(plan) and all(item['status']=='passed' for item in record['results']) and record['cleanup']['status']=='passed' else 'failed'
        record['source_current']=digest_source(ROOT,source_files(ROOT))==record['source_sha256'] if not replay else False
        if 'phone' in plan and not replay:
            phone_source=Path(record['phone']['source'])
            record['phone_source_current']=digest_source(phone_source,source_files(phone_source))==record['phone']['sha256']
            record['source_current'] &= record['phone_source_current']
        if not record['source_current'] and not replay and record['status']=='passed': record['status']='stale'
        write_json(run/'run.json',record)
        write_json(run/'report/result.json',record)
        evidence=root/'evidence'/run.name
        evidence.mkdir()
        shutil.copy2(run/'report/result.json',evidence/'result.json')
        if record['cleanup']['status']=='passed':
            (root/'registry'/f'lease-{run.name}.json').unlink(missing_ok=True)
    print(json.dumps({'run':run.name,'status':record['status'],'cleanup':record['cleanup']['status']}))
    return 0 if record['status']=='passed' else 1


def prepare_toolchain(root: Path) -> None:
    """Own distro-specific executable aliases inside the managed dependency tree."""
    if shutil.which('fd') is not None:
        return
    executable = shutil.which('fdfind')
    if executable is None:
        raise RuntimeError('Install fd or fdfind before preparing test dependencies')
    directory = root / 'deps/toolchains/bin'
    directory.mkdir(parents=True, exist_ok=True)
    link = directory / 'fd'
    if link.is_symlink() and link.resolve() == Path(executable).resolve():
        return
    if link.exists() or link.is_symlink():
        raise RuntimeError('Managed fd alias points at an unexpected executable')
    link.symlink_to(executable)


def doctor(root: Path, components: list[str] | None = None) -> int:
    dependencies=environment.dependency_paths(ROOT,root)
    report={'inventory':audit(),'dependencies':{name:(path/'.prepared.json').is_file() for name,path in dependencies.items() if components is None or name in components},
            'network_isolation':subprocess.run(['unshare','--user','--map-root-user','--net','--pid','--fork','--kill-child=KILL','--mount-proc','true'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode==0}
    report['interrupted_runs']=[]
    cleanup_ok = True
    for run in (root/'runs').iterdir():
        if (run/'services.json').is_file():
            ledger=json.loads((run/'services.json').read_text())
            if not ledger.get('owner') or not alive(ledger['owner']):
                status=reap(run)
                from tools.test.units import cleanup_units
                units=cleanup_units(run)
                if units['status']!='passed': status['status']='failed'
                cleanup_ok = cleanup_ok and status['status'] == 'passed'
                report['interrupted_runs'].append({'run':run.name,**status})
                record_path=run/'run.json'
                if record_path.is_file():
                    record=json.loads(record_path.read_text())
                    if record.get('status')=='running':
                        record.update(status='interrupted',cleanup=status)
                        sockets=Path(record['socket_root'])
                        if status['status']=='passed' and sockets.exists(): shutil.rmtree(sockets)
                        write_json(record_path,record)
                lease=root/'registry'/f'lease-{run.name}.json'
                if status['status']=='passed' and lease.exists(): lease.unlink()
    report['cleanup'] = 'passed' if cleanup_ok else 'failed'
    print(json.dumps(report,sort_keys=True))
    return 0 if cleanup_ok and all(report['dependencies'].values()) and report['network_isolation'] else 2


def _rmtree_writable(root: Path, target: Path) -> None:
    resolved_root = root.resolve()
    if target.is_symlink():
        if not target.parent.resolve().is_relative_to(resolved_root):
            raise RuntimeError(f'Refusing to remove path outside test root: {target}')
        target.unlink()
        return
    resolved_target = target.resolve()
    if not resolved_target.is_relative_to(resolved_root) or resolved_target == resolved_root:
        raise RuntimeError(f'Refusing to remove path outside test root: {target}')
    if target.is_file():
        os.chmod(target, target.lstat().st_mode | stat.S_IWUSR | stat.S_IRUSR)
        target.unlink()
        return
    # Restore owner write/traverse permissions top-down without following links
    # before removal so 0500/0000 release trees delete cleanly across Python versions.
    try:
        os.chmod(target, target.lstat().st_mode | stat.S_IRWXU)
    except OSError:
        pass
    for current, dirs, files in os.walk(target, topdown=True, followlinks=False):
        current_path = Path(current)
        if not current_path.is_symlink():
            try:
                os.chmod(current_path, current_path.lstat().st_mode | stat.S_IRWXU)
            except OSError:
                pass
        for name in dirs:
            child = current_path / name
            if not child.is_symlink():
                try:
                    os.chmod(child, child.lstat().st_mode | stat.S_IRWXU)
                except OSError:
                    pass
    shutil.rmtree(target)


def _safe_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _safe_exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def gc(root: Path, apply: bool) -> int:
    candidates=[]
    now=time.time()
    retained=[]
    retained_names=set()
    live_runs = False
    runs_dir=root/'runs'
    for run in (runs_dir.iterdir() if runs_dir.exists() else ()):
        ledger=json.loads((run/'services.json').read_text()) if _safe_is_file(run/'services.json') else {}
        record=json.loads((run/'run.json').read_text()) if _safe_is_file(run/'run.json') else {}
        active=(ledger.get('owner') and alive(ledger['owner'])) or any(alive(item) for item in ledger.get('processes',[]))
        live_runs = live_runs or bool(active)
        retention=14 if record.get('status')=='passed' else 30
        protected=active or _safe_exists(run/'KEEP') or 'artifact' in record or now-run.lstat().st_mtime < retention*86400
        if protected:
            retained.append(run)
            retained_names.add(run.name)
        else:
            candidates.append(run)
    dependencies=set(environment.dependency_paths(ROOT,root).values())
    wheel_hashes=set()
    for run in retained:
        record=json.loads((run/'run.json').read_text()) if _safe_is_file(run/'run.json') else {}
        dependencies.update(Path(path) for path in record.get('dependencies',{}).values())
        wheel_record=run/'report/wheel.json'
        if _safe_is_file(wheel_record): wheel_hashes.add(json.loads(wheel_record.read_text())['artifact']['sha256'])
    for path in (root/'registry').glob('lease-*.json') if (root/'registry').exists() else ():
        lease=json.loads(path.read_text())
        dependencies.update(Path(value) for value in lease.get('dependencies',{}).values())
    for category in ('python','host','node','pi'):
        directory=root/'deps'/category
        healthy=sorted((path for path in directory.iterdir() if _safe_is_file(path/'.prepared.json')),key=lambda p:p.stat().st_mtime,reverse=True) if directory.exists() else []
        dependencies.update(healthy[:3])
        candidates.extend(path for path in healthy if path not in dependencies and not _safe_exists(path/'KEEP'))
    builds_dir=root/'builds'
    for build in (builds_dir.iterdir() if builds_dir.exists() else ()):
        receipt=build/'wheel.json'
        if _safe_is_file(receipt) and json.loads(receipt.read_text())['sha256'] not in wheel_hashes and now-build.lstat().st_mtime > 14*86400:
            candidates.append(build)
    evidence_dir=root/'evidence'
    for item in (evidence_dir.iterdir() if evidence_dir.exists() else ()):
        if item.name not in retained_names and not _safe_exists(item/'KEEP') and now-item.lstat().st_mtime > 14*86400:
            candidates.append(item)
    # Old runner versions created these two top-level directories. Retire only
    # quiescent, aged trees through the same reviewed GC plan as other state.
    if not live_runs:
        for name in ('tmp', 'toolchains'):
            legacy = root / name
            if legacy.is_dir() and not legacy.is_symlink() and not any(legacy.rglob('KEEP')):
                newest = max([legacy.stat().st_mtime] + [p.lstat().st_mtime for p in legacy.rglob('*')])
                if now - newest > 30 * 86400:
                    candidates.append(legacy)
    plan={'created':now,'paths':[str(path.relative_to(root)) for path in candidates]}
    write_json(root/'registry/gc-plan.json',plan)
    if apply:
        for path in candidates:
            if path.parent==root/'runs':
                if not path.is_symlink():
                    try:
                        os.chmod(path, path.lstat().st_mode | stat.S_IRWXU)
                    except OSError:
                        pass
                for name in ('tmp','sockets'):
                    link=path/name
                    if _safe_exists(link) and link.is_symlink(): _rmtree_writable(root, link.resolve())
            if _safe_exists(path) or path.is_symlink():
                _rmtree_writable(root, path)
    print(json.dumps({'eligible_paths':len(candidates),'applied':apply}))
    return 0


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command',choices=['list','doctor','prepare','plan','check','verify','release','replay','gc',*load_manifest()['suites']])
    parser.add_argument('--env-root',type=Path,default=Path(os.environ.get('CORAGENT_TEST_ENV_ROOT',DEFAULT_ROOT)))
    parser.add_argument('--changed',action='store_true')
    parser.add_argument('--base')
    parser.add_argument('--scope')
    parser.add_argument('--files',nargs='+',default=[])
    parser.add_argument('--workers',type=int)
    parser.add_argument('--seed',type=int)
    parser.add_argument('--timeout',type=int)
    parser.add_argument('--run')
    parser.add_argument('--phone-source',type=Path)
    parser.add_argument('--flutter-root',type=Path)
    parser.add_argument('--pub-cache',type=Path)
    parser.add_argument('--failed',action='store_true')
    parser.add_argument('--artifact',type=Path)
    parser.add_argument('--plugins-manifest',type=Path)
    parser.add_argument('--allow-dirty',action='store_true')
    parser.add_argument('--dry-run',action='store_true')
    parser.add_argument('--apply',action='store_true')
    parser.add_argument('--components',default='python,host,node,pi')
    parser.add_argument('--job-profiles',default='chemical.structure,chemical.wrapper,chemical.path',help='Public Conda profiles to cache during prepare; comma-separated.')
    values=list(sys.argv[1:] if argv is None else argv)
    extra=values[values.index('--')+1:] if '--' in values else []
    if '--' in values: values=values[:values.index('--')]
    args=parser.parse_args(values)
    args.extra=extra
    root=args.env_root.resolve()
    environment.configure_paths(root)
    try:
        if args.command=='list':
            for name,item in load_manifest()['suites'].items(): print(name+': '+item['description'])
            return 0
        if args.command=='prepare':
            components=args.components.split(',')
            expected=environment.dependency_paths(ROOT,root)
            hits={name:(expected[name]/'.prepared.json').is_file() for name in components}
            started=time.monotonic()
            prepare_toolchain(root)
            environment.prepare(ROOT,root,components)
            from tools.test.scientific import prepare as prepare_scientific
            prepare_scientific(ROOT,root,[name for name in args.job_profiles.split(',') if name])
            metric={'status':'prepared','components':components,'cache_hits':hits,'seconds':round(time.monotonic()-started,3)}
            write_json(root/'registry'/('prepare-'+uuid.uuid4().hex[:10]+'.json'),metric)
            print(json.dumps(metric))
            return 0
        if args.command=='doctor': return doctor(root, args.components.split(','))
        if args.command=='plan':
            plan,reasons=select(args)
            print(json.dumps({'suites':plan,'reasons':reasons},indent=2))
            return 0
        if args.command=='gc': return gc(root,args.apply)
        if args.command in load_manifest()['suites'] and load_manifest()['suites'][args.command].get('external'):
            raise ValueError('External test data and destination require separate explicit authorization; private run content cannot be sent')
        replay=root/'runs'/args.run if args.command=='replay' and args.run else None
        if args.command=='replay' and not replay: raise ValueError('replay requires --run')
        return execute(args,root,replay)
    except (OSError,ValueError,RuntimeError,subprocess.CalledProcessError) as error:
        # Keep private logs private, but expose enough safe context for CI
        # failures to identify the failed preparation component immediately.
        payload={'status':'infrastructure-error','category':type(error).__name__}
        if isinstance(error, subprocess.CalledProcessError):
            payload['returncode']=error.returncode
            command=error.cmd if isinstance(error.cmd,list) else [str(error.cmd)]
            payload['command']=Path(str(command[0])).name if command else None
        print(json.dumps(payload))
        with (root/'registry/last-error.log').open('w') as log:
            import traceback
            traceback.print_exc(file=log)
        return 2

if __name__=='__main__': raise SystemExit(main())
