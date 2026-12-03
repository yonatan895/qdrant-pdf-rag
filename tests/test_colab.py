"""Lifecycle through executable CLI boundaries; never invoke an installed Colab."""
from __future__ import annotations

import ast
import contextlib
import fcntl
import functools
import hashlib
import json
import os
import pwd
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from scripts import colab as controller

from tests import test_colab_production, test_colab_storage, test_local_gateway_sh

retained = test_colab_storage.retained
original_inputs = test_colab_production.original_inputs
gateway_transport = test_local_gateway_sh.gateway_transport

ROOT = Path(__file__).resolve().parents[1]
IMAGE = "example.invalid/gateway@sha256:" + "a" * 64
TEST_TIME_SCALE = 0.2
# 0.2, not a deeper cut: at 0.05 the 30 s run window scales to 1.5 s, which a
# loaded 2-core CI runner can miss on subprocess spawn overhead alone (the
# canary and the unit 8/8 lane each observed one such timing failure while
# the same tree passed elsewhere). 0.2 keeps every window at 4x that margin
# and still quarters the suite's sleeps.


@pytest.fixture(autouse=True)
def _scaled_colab_timing(monkeypatch):
    """Run Colab lifecycle loops at a bounded test time scale (#1299) so the
    exact real subprocess/retry/deadline state machine executes without
    multi-second wall sleeps."""
    monkeypatch.setenv(controller.TEST_TIME_SCALE_ENV, str(TEST_TIME_SCALE))

# Output and auto-allocation semantics follow google-colab-cli v0.8.0
# commands/session.py, commands/usage.py and commands/ssh.py. The fake SSH
# really binds the four requested local sockets; Docker's host-gateway fake
# probes those sockets rather than declaring them reachable by fiat.
FAKE = r'''
import json, os, pathlib, sys, time
root=pathlib.Path(os.environ['FAKE_COLAB_ROOT'])
with (root/'fake-pids').open('a') as f: f.write(str(os.getpid())+'\n')
name=os.environ.get('FAKE_TOOL_NAME') or pathlib.Path(sys.argv[0]).name
args=sys.argv[1:]
store=root/'default-cli-store.json'
if name=='colab' and '--config' in args:
    position=args.index('--config')
    store=pathlib.Path(args[position+1])
    args=args[:position]+args[position+2:]
def event(kind, data):
    with (root/'events.jsonl').open('a') as f: f.write(json.dumps([kind,data])+'\n')
event(name,args)
if name=='colab': event('cli-store',[str(store)])
scenario=os.environ.get('FAKE_COLAB_SCENARIO','success')
scale=float(os.environ.get('COLAB_TEST_TIME_SCALE') or '1')
remote=root/'remote'; remote.mkdir(exist_ok=True)
def path(p): return remote/pathlib.Path(p).name
def diagnostic(value):
    target=path('/content/colab-diagnostics.json')
    temporary=target.with_suffix('.json.tmp')
    temporary.write_text(json.dumps(value))
    os.replace(temporary,target)
def mutate_origin():
    source=pathlib.Path(os.environ['FAKE_COLAB_SOURCE_ROOT'])
    names=['scripts/colab_runtime.py','scripts/colab_preflight.py','scripts/run_local_gateway.sh',
           'src/mainframe_rag/serve/colab_profiles.py','src/mainframe_rag/snapshot_probe.py','.tools/bin/task']
    originals={name:(source/name).read_bytes().hex() for name in names}
    (root/'original-source-bytes.json').write_text(json.dumps(originals))
    for name in names:
        (source/name).write_text("raise AssertionError('mutable origin must not execute')\n")
    (source/'src/mainframe_rag/snapshot_probe.py').write_text("VALUE = 'unattributed mutable origin'\n")
    (root/'origin-mutated').touch()
def restore_origin():
    saved=root/'original-source-bytes.json'
    if saved.exists():
        source=pathlib.Path(os.environ['FAKE_COLAB_SOURCE_ROOT'])
        for name,raw in json.loads(saved.read_text()).items(): (source/name).write_bytes(bytes.fromhex(raw))
        saved.unlink()
if name=='colab':
    assert args[:2]==['--auth','oauth2']
    cmd=args[2]; rest=args[3:]
    sessions=root/'sessions.json'
    state=json.loads(sessions.read_text()) if sessions.exists() else {}
    local=json.loads(store.read_text()) if store.exists() else {}
    session=rest[rest.index('-s')+1] if '-s' in rest else None
    # Transient control-plane outage (#746): fail the listed per-command call
    # indexes the way the real CLI did when WSL's DNS proxy blipped.
    calls=root/('calls-'+cmd); index=int(calls.read_text()) if calls.exists() else 0
    calls.write_text(str(index+1))
    failures=root/'fail-calls.json'
    if failures.exists() and index in json.loads(failures.read_text()).get(cmd,[]):
        print("NameResolutionError: Failed to resolve 'colab.research.google.com'",file=sys.stderr); sys.exit(1)
    if cmd=='version': print('Version: '+os.environ.get('FAKE_COLAB_VERSION','0.8.0'))
    elif cmd=='usage':
        reads=root/'usage-reads'
        count=int(reads.read_text()) if reads.exists() else 0
        reads.write_text(str(count+1))
        override=root/'usage-response.json'
        if override.exists():
            response=json.loads(override.read_text())
            if response['mode']=='error': sys.exit(17)
            if response['mode']=='timeout': time.sleep(max(2.0,30*scale))
            if response['mode']=='malformed':
                print('original fake account usage is unavailable'); sys.exit(0)
            print('Current balance: '+str(response['balance'])+' compute units\nUsage rate: 0.00/hr\nActive assignments: '+str(len(state)))
            sys.exit(0)
        balance='175.00' if scenario=='spent_cap_zero_rate' and count else '200.00'
        rate='0.00' if scenario=='spent_cap_zero_rate' else '8.00'
        print('Current balance: '+balance+' compute units\nUsage rate: '+rate+'/hr\nActive assignments: '+str(len(state)))
    elif cmd=='sessions':
        if scenario=='slow_export' and not (root/'first-sessions').exists():
            (root/'first-sessions').touch()
            time.sleep(max(1.5,10*scale))
        if not state: print('[colab] No active sessions found on server.')
        for n,e in state.items():
            shown='?' if os.environ.get('FAKE_UNNAMED_SESSIONS') else next((n for n,v in local.items() if v==e),'?')
            print(f'[{shown}] {e} | Hardware: G4 | Shape: HIGH_RAM | Variant: GPU')
    elif cmd=='new':
        assert session not in state
        with (root/'new-env.jsonl').open('a') as f:
            f.write(json.dumps([os.environ.get(k) for k in ('COLAB_CLI_REQUEST_TIMEOUT','COLAB_CLI_ASSIGN_RETRIES',
                                                            'COLAB_CLI_RETRY_BACKOFF')])+'\n')
        for previous in remote.iterdir(): previous.unlink()
        state[session]='endpoint-owned'; sessions.write_text(json.dumps(state))
        local[session]='endpoint-owned'; store.write_text(json.dumps(local))
        if scenario=='origin_mutation': mutate_origin()
        print('[colab] Session READY.')
    elif cmd=='stop':
        if scenario=='stop_fail': sys.exit(1)
        state.pop(session,None); sessions.write_text(json.dumps(state))
        local.pop(session,None); store.write_text(json.dumps(local))
        restore_origin()
        if scenario=='noisy_stop': print('x'*262144)
        print('[colab] Session terminated.')
    elif cmd=='ssh':
        assert '--proxy-mode' in rest
        if session and session not in local:
            # Actual 0.8.0 named proxy selection allocates if local name vanished.
            state[session]='endpoint-replacement'; sessions.write_text(json.dumps(state))
            local[session]='endpoint-replacement'; store.write_text(json.dumps(local))
            event('proxy-allocation',[session])
        elif not session:
            live=[n for n,e in local.items() if e in state.values()]
            if len(live)!=1: sys.exit(2)
            session=live[0]
            print("[colab] Using unique session '"+session+"'.")
        if local[session] not in state.values(): sys.exit(2)
    elif cmd=='upload':
        local, target=rest[-2:]
        if target.endswith('colab-stop'):
            if scenario=='slow_upload': time.sleep(6*scale)
            if scenario=='upload_fail': sys.exit(1)
        path(target).write_bytes(pathlib.Path(local).read_bytes())
    elif cmd=='download':
        source,target=rest[-2:]
        if scenario=='download_fail' and source.endswith('.tgz'): sys.exit(1)
        if (scenario=='slow_diagnostics' and source.endswith('colab-diagnostics.json')
                and not (root/'slow-diagnostics-done').exists()):
            (root/'slow-diagnostics-done').touch(); time.sleep(max(1.5,12*scale))
        pathlib.Path(target).write_bytes(path(source).read_bytes())
    elif cmd=='exec':
        file=rest[rest.index('-f')+1]
        assert pathlib.Path(file).is_file(), 'fake must not hide a missing runtime source'
        if file.endswith('colab_preflight.py'):
            report={'gpu_name':'NVIDIA RTX PRO 6000 Blackwell Server Edition','vram_mib':98304,
                    'available_ram_mib':131072,'free_disk_mib':200000,'driver_version':'580.100','admitted':True}
            if scenario=='bad_gpu': report.update(gpu_name='NVIDIA A100-SXM4-40GB',vram_mib=40960)
            path('/content/colab-preflight.json').write_text(json.dumps(report))
        else:
            stage={'stopping_runtime':'stopping','stopped_runtime':'stopped',
                'failed_runtime':'failed'}.get(scenario)
            diagnostic({'stage':stage or 'transport_ready'})
            lifetime=min(30,json.loads(path('/content/model-profile.json').read_text())['deadline_seconds'])
            assert type(lifetime) is int and lifetime>0
            until=time.monotonic()+lifetime
            while not path('/content/colab-stop').exists() and time.monotonic()<until:
                if path('/content/colab-transport-ok').exists():
                    report=root/'original-runtime-observed.json'
                    observed=json.loads(report.read_text()) if report.exists() else {}
                    diagnostic({**observed,'stage':'ready'})
                time.sleep(.005)
            path('/content/colab-artifacts.tgz').write_bytes(b'private-fake-diagnostics')
    else: raise AssertionError('unsupported real CLI command: '+cmd)
elif name=='ssh':
    import http.server, shlex, subprocess, threading
    assert '-N' in args and args.count('-L')==4
    configuration=pathlib.Path(args[args.index('-F')+1]).read_text()
    proxy=shlex.split(next(line.strip().removeprefix('ProxyCommand ') for line in configuration.splitlines()
                           if line.strip().startswith('ProxyCommand ')))
    if scenario=='proxy_session_pruned':
        (root/'sessions.json').write_text('{}')
        proxy_store=pathlib.Path(proxy[proxy.index('--config')+1]) if '--config' in proxy else root/'default-cli-store.json'
        proxy_store.unlink(missing_ok=True)
    result=subprocess.run(proxy,check=False)
    if result.returncode: sys.exit(result.returncode)
    lifetime=min(30,json.loads(path('/content/model-profile.json').read_text())['deadline_seconds'])
    assert type(lifetime) is int and lifetime>0
    until=time.monotonic()+lifetime
    startup=float(os.environ.get('FAKE_SSH_START_SECONDS','0'))
    assert 0<=startup<=13, 'fake SSH startup must remain bounded'
    time.sleep(startup)
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200); self.end_headers(); self.wfile.write(b'{"status":"ok"}')
        def log_message(self,*args): pass
    class Server(http.server.ThreadingHTTPServer): allow_reuse_address=True
    servers=[]
    for i,arg in enumerate(args):
        if arg=='-L':
            host,port,_,_=args[i+1].split(':')
            server=Server((host,int(port)),Handler); servers.append(server)
    # SSH admits every requested forward before serving traffic. Starting a
    # listener early let the fake expose health before its final bridge bind.
    for server in servers:
        threading.Thread(target=server.serve_forever,daemon=True).start()
    if scenario=='tunnel_loss': time.sleep(max(.05,.5*scale)); sys.exit(7)
    while time.monotonic()<until: time.sleep(.1)
elif name=='docker':
    networks_file=root/'gateway-networks.json'
    networks=json.loads(networks_file.read_text()) if networks_file.exists() else {}
    if args[:2]==['network','inspect']:
        target=args[2]
        if target=='bridge' and 'IPAM' in args[-1]: print('127.0.0.2')
        else:
            if target not in networks: sys.exit(1)
            print(networks[target]+' bridge')
    elif args[:2]==['network','create']:
        # The gateway owner may request a subnet (#1218); the name is last.
        assert len(args)==3 or (len(args)==5 and args[2]=='--subnet'), args
        target=args[-1]
        if target in networks: sys.exit(1)
        sequence=root/'gateway-network-sequence'
        number=int(sequence.read_text())+1 if sequence.exists() else 1
        sequence.write_text(str(number))
        networks[target]=f'{number:064x}'; networks_file.write_text(json.dumps(networks))
        print(networks[target])
    elif args[:2]==['network','ls']:
        expected=args[args.index('--filter')+1].removeprefix('id=')
        for identity in networks.values():
            if identity==expected: print(identity)
    elif args[:2]==['network','rm']:
        if scenario=='gateway_network_release_fail': sys.exit(23)
        if scenario=='gateway_network_release_hang': time.sleep(max(2.0,30*scale))
        names=[key for key,identity in networks.items() if identity==args[2]]
        if not names: sys.exit(1)
        for key in names: del networks[key]
        networks_file.write_text(json.dumps(networks))
    elif args[0]=='image': print('sha256:'+'a'*64)
    elif args[0]=='ps':
        assert args[1:3]==['-aq','--no-trunc']
        assert args[3]=='--filter' and args[4].startswith('label=io.mainframe-rag.gateway-run=')
    elif args[0]=='run':
        network=args[args.index('--network')+1]
        if network!='bridge':
            assert network in networks.values()
            if scenario=='gateway_network_fail': sys.exit(19)
            if scenario=='gateway_network_probe_hang': time.sleep(max(2.0,30*scale))
        code_at=args.index('-c')+1
        code=args[code_at].replace('host.docker.internal','127.0.0.2')
        sys.argv=['-c',*args[code_at+1:]]
        exec(compile(code,'<docker-run>','exec'),{'__name__':'__main__'})
    else: raise AssertionError('unsupported Docker command')
elif name=='kubectl':
    assert args[:1]==['--kubeconfig'] and args[2]=='--context' and args[4]=='--namespace'
    rest=args[6:]
    fixture=json.loads((root/'storage-fixture.json').read_text())
    if rest[0]=='get':
        kind=rest[1]
        if kind=='pods':
            assert rest[2:]==['-l','app=qdrant','-o','json']
            output={'items':[fixture['pod']]}
        else:
            key={'service':'service','pod':'pod','pvc':'pvc','pv':'pv',
                 'storageclass':'class','node':'node'}[kind]
            output=fixture[key]
            assert rest[2]==output['metadata']['name'] and rest[3:]==['-o','json']
        if kind=='pod':
            changed=os.environ.get('FAKE_QDRANT_CHANGE')
            status=output['status']['containerStatuses'][0]
            if changed=='uid': output['metadata']['uid']='pod-replacement'
            elif changed=='container': status['containerID']='containerd://replacement'
            elif changed=='image': status['imageID']='sha256:replacement'
            elif changed=='ready': status['ready']=False
            if (root/'fresh-producer-replaced').exists(): output['metadata']['uid']='fresh-replacement'
        print(json.dumps(output))
    elif rest[0]=='exec':
        assert rest[1:6]==['qdrant-0','-c','qdrant','--','cat']
        assert rest[6] in fixture['files'] and len(rest)==7
        print(fixture['files'][rest[6]],end='')
        print('ORIGINAL-FAKE-CONFIG-STDERR',file=sys.stderr)
    elif rest[0]=='port-forward':
        assert rest[:4]==['port-forward','--address','127.0.0.1','pod/qdrant-0']
        import http.server, signal
        local,remote_port=rest[4].split(':'); assert remote_port=='6333'
        if os.environ.get('FAKE_FRESH_API')=='resist-cleanup':
            signal.signal(signal.SIGTERM,lambda *_: (root/'fresh-forward-term').touch())
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path=='/readyz':
                    self.send_response(200); self.end_headers(); self.wfile.write(b'ok'); return
                event('qdrant-read',['GET',self.path])
                assert self.path in ('/collections','/aliases')
                slow=os.environ.get('FAKE_FRESH_API')
                if self.path=='/collections' and slow in ('slow-headers','slow-chunk'):
                    self.wfile.write(b'HTTP/1.1 200 OK\r\nX-Slow: ' if slow=='slow-headers' else
                                     b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n')
                    (root/'fresh-slow-started').touch()
                    while True:
                        self.wfile.write(b'a'); self.wfile.flush(); time.sleep(.05)
                inventory=root/'fresh-qdrant.json'
                values=json.loads(inventory.read_text()) if inventory.exists() else {
                    '/collections': {'collections':[{'name':'legacy1024'}]}, '/aliases': {'aliases':[]}}
                payload=json.dumps({'status':'ok','result':values[self.path]}).encode()
                if os.environ.get('FAKE_FRESH_API')=='oversized': payload=b'x'*65537
                self.send_response(200); self.end_headers(); self.wfile.write(payload)
                if self.path=='/aliases' and os.environ.get('FAKE_FRESH_API')=='replace-producer':
                    (root/'fresh-producer-replaced').touch()
            def do_POST(self):
                body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                event('qdrant-read',['POST',self.path,body])
                assert self.path.endswith('__completions/points')
                self.send_response(200); self.end_headers(); self.wfile.write(b'{"status":"ok","result":[]}')
            def log_message(self,*args): pass
        class Server(http.server.HTTPServer): allow_reuse_address=True
        Server(('127.0.0.1',int(local)),Handler).serve_forever()
    else: raise AssertionError('unsupported kubectl command')
else: raise AssertionError(name)
'''


def _reference_lock():
    # Original fake wheel hashes: syntax/identity fixtures, never install inputs.
    return "\n".join(f"{name}=={version} --hash=sha256:" + "0" * 64
                     for name, version in (("vllm", "0.28.0"), ("transformers", "5.15.0"),
                                           ("torch", "2.11.0"), ("huggingface-hub", "1.0.0"))) + "\n"


def _run_trail(state):
    """Fake-run outcome summary for failure reports (#588): names the cleanup
    substage behind an otherwise opaque nonzero exit. Never asserts."""
    try:
        manifest = json.loads((Path(state) / "manifest.json").read_text())
    except (OSError, ValueError):
        return f"run trail unavailable for {state}"
    events = [item.get("event") for item in manifest.get("events", [])
              if item.get("event") != "cu_observed_best_effort"]
    summary = {key: manifest.get(key) for key in (
        "phase", "failure_type", "failure_reason", "released", "workload_succeeded", "final_cu_observation",
        "gateway_network_cleanup", "gateway_container_cleanup", "private_key_cleanup_failed")}
    return f"run trail {state}: {json.dumps(summary, sort_keys=True, default=str)} events={events[-30:]}"


def _print_refusal_cause(exc):
    """Default test sink (#1118 A4): the exception behind a fixed refusal line,
    printed to the test's captured stdout (shown only for failing tests)."""
    print(f"refusal cause: {type(exc).__name__}: {exc}"
          + (f" <- {type(exc.__cause__).__name__}: {exc.__cause__}" if exc.__cause__ else ""))


def _controller_call(argv, *, source_root=None):
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    previous_umask = os.umask(0o077)
    # A test that installs its own sink keeps it; otherwise the cause is shown.
    default_sink = controller.refusal_cause_sink is None
    if default_sink:
        controller.refusal_cause_sink = _print_refusal_cause
    try:
        result = controller.main(argv, bootstrap=False, source_root=source_root)
        if argv[:1] == ["run"] and result != 0:
            print(_run_trail(argv[argv.index("--state") + 1]))  # shown only for failing tests
        return result
    finally:
        if default_sink:
            controller.refusal_cause_sink = None
        os.umask(previous_umask)
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _prepare_arguments(source_state, state, *, profile="COLAB_CPU_TRANSPORT", extra=()):
    original = json.loads((source_state / "manifest.json").read_text())
    config, tools = original["config"], original["tools"]
    argv = ["prepare", "--state", str(state), "--dataset", "synthetic", "--profile", profile,
            "--gateway-image", config["gateway_image"], "--deadline-seconds", "30",
            "--reasoning-port", str(config["reasoning_port"]), "--embedding-port", str(config["embedding_port"])]
    for name in ("colab", "ssh", "ssh_keygen", "docker"):
        argv += ["--" + name.replace("_", "-"), tools[name]]
    return argv + list(extra), Path(original["origin"]["source_root"])


def _prepare_new(source_state, state, *, profile="COLAB_CPU_TRANSPORT", extra=()):
    argv, source = _prepare_arguments(source_state, state, profile=profile, extra=extra)
    assert _controller_call(argv, source_root=source) == 0
    return state


# A persistent stop failure is retried until the run deadline (#746), so such a
# test lasts one deadline. Preparing the failing run with this shorter,
# still-ordinary deadline keeps the retry-until-deadline path under test (the
# work window stays several times a normal run) without waiting 30 s.
SHORT_DEADLINE_SECONDS = "12"
# The production path admits the retained Qdrant and the gateway network before its
# native workload starts; in a one-CPU CI slot (the dev kit lane, #1183) that alone
# takes most of a 12 s run's 8 s work window, so its short deadline is longer.
SHORT_PRODUCTION_DEADLINE_SECONDS = "20"


def _prepare_short_deadline(source_state, state):
    return _prepare_new(source_state, state, extra=("--deadline-seconds", SHORT_DEADLINE_SECONDS))


def _prepare_hold(source_state, state):
    """Prepare a sandbox-hold run whose work window is already within colab_hold's 15s margin."""
    original = _manifest(source_state)
    config = original["config"]
    extra = ["--deadline-seconds", "22"]
    if config.get("inference_lock"):
        extra += ["--inference-lock", config["inference_lock"]]
    if config.get("transport_receipt"):
        extra += ["--transport-receipt", config["transport_receipt"]]
    return _prepare_new(source_state, state, profile=original["profile"]["name"], extra=extra)


@pytest.mark.parametrize("extra", [
    ("--ingest-reingest",),
    ("--poll-seconds", "nan"),
    ("--poll-seconds", "5.1"),
], ids=["ingest-reingest", "poll-nan", "poll-above-ceiling"])
def test_prepare_refuses_unsupported_mode_or_invalid_poll_before_state(lab, extra):
    root, base, _ = lab
    state = root / "refused-preparation"
    argv, source = _prepare_arguments(base, state, extra=extra)
    assert _controller_call(argv, source_root=source) == 2
    assert not state.exists()
    assert _events(root) == []


def _run_fake(state, workload=("/bin/true",)):
    return _controller_call(["run", "--state", str(state), "--approve-cu", "20", "--", *workload])


def _run_direct(command, state, *workload, timeout=15, cwd=None):
    """The real `scripts/colab.py` in a child process: the executable boundary."""
    try:
        return subprocess.run([*command, "run", "--state", str(state), "--approve-cu", "20", *workload],
                              capture_output=True, text=True, timeout=timeout, check=False, cwd=cwd)
    except subprocess.TimeoutExpired as exc:
        # A stalled child must still name its stage (#1118 A4): keep the
        # partial output and the run trail before the basetemp is rotated.
        def text(value):
            return value.decode(errors="replace") if isinstance(value, bytes) else value or ""
        pytest.fail(f"colab run timed out after {timeout}s\nstdout:\n{text(exc.stdout)}\n"
                    f"stderr:\n{text(exc.stderr)}\n{_run_trail(state)}", pytrace=False)


def _manifest(state):
    return json.loads((state / "manifest.json").read_text())


def _next_run_works(state, root, name, *, receipt=True):
    ordinary = _prepare_new(state, root / name)
    assert _run_fake(ordinary) == 0
    assert (ordinary / "transport-receipt.json").is_file() is receipt
    return ordinary


def _events(root):
    path = root / "events.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _seed_owned_assignment(run, root, *, unrelated=None):
    owned = {run.manifest["session"]: "endpoint-owned"}
    (root / "sessions.json").write_text(json.dumps({**owned, **(unrelated or {})}))
    (run.state / "colab-sessions.json").write_text(json.dumps(owned))


def _allocated_cleanup_run(lab):
    """Actual pinned CLI creation/ownership, without model or transport setup."""
    root, state, _ = lab
    run = controller.Run(state)
    run.expiry = time.time() + 30
    run.work_expiry = run.expiry - 5
    run.cleanup_reserve = 5
    with controller.state_lock(state, recovery=False):
        run.budget(initial=True)
        run.manifest.update(allocation_attempted=True, phase="allocating")
        run.save("allocation_attempted")
        run.colab("new", "-s", run.manifest["session"])
        assert run.owned()
        run.budget()
        assert run.manifest["cu_summary"]["last"]["balance"] == 200.0
        run.manifest["phase"] = "running"
        run.save("original_fake_owned_runtime")
    (root / "remote" / "colab-artifacts.tgz").write_bytes(b"original-fake-diagnostics")
    return run


def test_cleanup_observes_usage_after_last_work_poll_before_exact_release_then_next_run_works(lab):
    root, state, _ = lab
    run = _allocated_cleanup_run(lab)
    (root / "usage-response.json").write_text(json.dumps({"mode": "available", "balance": 197.0}))
    assert run.cleanup() is True
    manifest = _manifest(state)
    final = manifest["final_cu_observation"]
    assert final["status"] == "available"
    assert final["balance"] == 197.0 and final["rate_per_hour"] == 0.0 and final["assignments"] == 1
    assert final["spent_since_start"] == 3.0
    assert manifest["released"] is True and manifest["release_evidence"]["absent"] is True
    assert json.loads((root / "sessions.json").read_text()) == {}
    calls = [(kind, argv) for kind, argv in _events(root) if kind == "colab"]
    usage = [index for index, (_, argv) in enumerate(calls) if argv[2] == "usage"]
    stop = next(index for index, (_, argv) in enumerate(calls) if argv[2] == "stop")
    assert len(usage) == 3 and usage[-1] < stop
    assert calls[stop][1][-1] == run.manifest["session"]
    (root / "usage-response.json").unlink()
    _next_run_works(state, root, "ordinary-after-final-usage")


@pytest.mark.parametrize("endpoint_bound", [True, False])
def test_orphan_assignment_cannot_establish_release_then_named_recovery_allows_next_run(lab, monkeypatch,
                                                                                       endpoint_bound):
    root, state, _ = lab
    run = _allocated_cleanup_run(lab)
    if not endpoint_bound:
        # Backend allocation can finish before CLI persistence/parent binding.
        run.manifest["endpoint"] = None
        run.save("allocation_result_unknown")
    monkeypatch.setenv("FAKE_UNNAMED_SESSIONS", "1")
    assert run.cleanup() is False
    manifest = _manifest(state)
    assert manifest["released"] is False
    assert manifest["phase"] == "cleanup_required"
    assert not manifest.get("release_evidence", {}).get("absent")
    assert json.loads((root / "sessions.json").read_text()) == {run.manifest["session"]: "endpoint-owned"}
    assert not any(kind == "colab" and argv[2] == "stop" for kind, argv in _events(root))

    # Independent CLI naming restoration makes exact recovery possible. Never
    # infer a writable name from an orphan's endpoint or stop a foreign VM.
    monkeypatch.delenv("FAKE_UNNAMED_SESSIONS")
    assert _controller_call(["stop", "--state", str(state)]) == 0
    assert json.loads((root / "sessions.json").read_text()) == {}
    _next_run_works(state, root, "ordinary-after-orphan-recovery")


def test_unbound_allocation_with_empty_listing_remains_unverified(lab):
    root, state, _ = lab
    run = controller.Run(state)
    run.expiry = time.time() + 10
    run.manifest["allocation_attempted"] = True
    run.save("allocation_result_unknown")
    assert run.cleanup() is False
    manifest = _manifest(state)
    assert manifest["released"] is False
    assert manifest["phase"] == "cleanup_required"
    assert not manifest.get("release_evidence", {}).get("absent")
    assert not any(kind == "colab" and argv[2] == "stop" for kind, argv in _events(root))


def test_current_behaviour_pre_allocation_failure_leaves_cleanup_required(lab, tmp_path):
    """A run failing before allocation parks the state in cleanup_required with no path
    back to prepared: run refuses it, stop leaves it terminal, and only a fresh prepare
    recovers (tracker #1211)."""
    root, base_state, _ = lab
    state = tmp_path / "burn-pre-alloc"
    _prepare_new(base_state, state)
    assert _manifest(state)["phase"] == "prepared"
    # Deterministic failure before any allocation: the first version probe fails.
    (root / "fail-calls.json").write_text(json.dumps({"version": [0]}), encoding="utf-8")

    assert _run_fake(state) == 1
    manifest = _manifest(state)
    assert manifest["phase"] == "cleanup_required"
    assert manifest["allocation_attempted"] is False
    assert "allocation" not in manifest
    assert "released" not in manifest
    assert manifest["failure_type"] == "ToolFailure"
    assert manifest["failure_reason"] == (
        "local tool operation failed; details retained in private run state"
    )
    assert [event["event"] for event in manifest["events"]][-3:] == [
        "run_approved",
        "run_failed",
        "cleanup_complete",
    ]

    # stop runs the same inert cleanup: exit 0, but the phase never returns to prepared.
    assert _controller_call(["stop", "--state", str(state)]) == 0
    assert _manifest(state)["phase"] == "cleanup_required"
    # A second run is refused at the phase gate, exit 2, and the phase is unchanged.
    assert _run_fake(state) == 2
    assert _manifest(state)["phase"] == "cleanup_required"


def test_generated_ssh_proxy_never_reallocates_pruned_session_then_next_run_works(lab, monkeypatch):
    root, state, _ = lab
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", "proxy_session_pruned")
    assert _run_fake(state) != 0
    assert not any(kind == "proxy-allocation" for kind, _ in _events(root))
    assert json.loads((root / "sessions.json").read_text()) == {}
    manifest = _manifest(state)
    assert manifest["released"] is True and manifest["release_evidence"]["absent"] is True
    assert not (state / "transport-receipt.json").exists()
    monkeypatch.delenv("FAKE_COLAB_SCENARIO")
    ordinary = _next_run_works(state, root, "ordinary-after-pruned-proxy")
    stores = {argv[0] for kind, argv in _events(root) if kind == "cli-store"}
    assert stores == {str(state / "colab-sessions.json"), str(ordinary / "colab-sessions.json")}


def test_fresh_run_refuses_preexisting_private_cli_store_without_any_cloud_command(lab):
    root, state, _ = lab
    (state / "colab-sessions.json").write_text(json.dumps({"foreign": "endpoint-foreign"}))
    assert _run_fake(state) == 2
    assert _events(root) == []
    assert _manifest(state)["allocation_attempted"] is False


@pytest.mark.parametrize(("entry", "mode"), [
    ("cleanup", "error"), ("cleanup", "malformed"), ("cleanup", "timeout"),
    ("stop", "available"), ("stop", "error"),
])
def test_unavailable_final_usage_is_explicit_and_cannot_block_exact_release_then_next_run(
        lab, entry, mode):
    """The final CU read is recorded when available and explicitly unavailable
    otherwise (never invented, never blocking exact release), through both the
    run cleanup and the named recovery command."""
    root, state, _ = lab
    available = mode == "available"
    run = _allocated_cleanup_run(lab)
    (root / "usage-response.json").write_text(json.dumps(
        {"mode": "available", "balance": 196.0} if available else {"mode": mode}))
    started = time.monotonic()
    if entry == "cleanup":
        assert run.cleanup() is False
    else:
        assert _controller_call(["stop", "--state", str(state)]) == (0 if available else 1)
    assert time.monotonic() - started < 9
    manifest = _manifest(state)
    final = manifest["final_cu_observation"]
    assert final["status"] == ("available" if available else "unavailable")
    if available:
        assert final["balance"] == 196.0 and final["spent_since_start"] == 4.0
    else:
        assert final["reason"] == "usage_unavailable"
        assert "balance" not in final and "spent_since_start" not in final
        assert "original fake" not in json.dumps(final)
    assert manifest["released"] is True and manifest["release_evidence"]["absent"] is True
    assert json.loads((root / "sessions.json").read_text()) == {}
    calls = [(kind, argv) for kind, argv in _events(root) if kind == "colab"]
    assert [argv[-1] for _, argv in calls if argv[2] == "stop"] == [run.manifest["session"]]
    if entry == "cleanup":
        assert sum(argv[2] == "usage" for _, argv in calls) == 3
    (root / "usage-response.json").unlink()
    _next_run_works(state, root, "ordinary-after-final-usage")


def test_successful_workload_with_unavailable_final_usage_has_no_cpu_receipt_then_next_run_works(lab, monkeypatch):
    root, state, _ = lab
    cleanup = controller.Run.cleanup

    def fail_only_final_account_observation(self):
        response = root / "usage-response.json"
        response.write_text(json.dumps({"mode": "error"}))
        try:
            return cleanup(self)
        finally:
            response.unlink()

    monkeypatch.setattr(controller.Run, "cleanup", fail_only_final_account_observation)
    assert _run_fake(state) == 1
    manifest = _manifest(state)
    assert manifest["workload_succeeded"] is True
    assert manifest["final_cu_observation"]["status"] == "unavailable"
    assert manifest["released"] is True and manifest["release_evidence"]["absent"] is True
    assert not (state / "transport-receipt.json").exists()
    assert json.loads((root / "sessions.json").read_text()) == {}
    stops = [argv[-1] for kind, argv in _events(root) if kind == "colab" and argv[2] == "stop"]
    assert stops == [manifest["session"]]
    monkeypatch.setattr(controller.Run, "cleanup", cleanup)
    _next_run_works(state, root, "ordinary-after-unavailable-final-accounting")


@pytest.mark.parametrize("interruption,created", [("terminate", True), ("recovery", True)])
def test_native_gateway_pg_readiness_interruption_and_recovery_preserve_foreign_objects_then_next_serve(
    lab, gateway_transport, monkeypatch, interruption, created,
):
    root, original, _ = lab
    gateway_root, gateway_env, urls, _ = gateway_transport
    for key, value in gateway_env.items():
        monkeypatch.setenv(key, value)
    # The exact probed endpoints remain tiny loopback handlers. The prepared
    # controller uses the same explicit Docker owner and configuration.
    ports = [url.rsplit(":", 1)[1].split("/", 1)[0] for url in urls]
    state = _prepare_new(original, root / "native-owned-cleanup", extra=(
        "--docker", gateway_env["GATEWAY_DOCKER_BIN"], "--reasoning-port", ports[0],
        "--embedding-port", ports[1],
    ))
    run = _allocated_cleanup_run((root, state, None))
    foreign = {"f" * 64: {"id": "f" * 64, "name": "unrelated-existing-postgres",
                            "network": test_local_gateway_sh.BRIDGE_ID,
                            "labels": {"io.mainframe-rag.gateway-run": "rag-" + "b" * 16}}}
    container_file = gateway_root / "containers.json"
    container_file.write_text(json.dumps(foreign))
    network_file = gateway_root / "networks.json"
    if not created:
        networks = json.loads(network_file.read_text())
        networks[run.config["gateway_network"]] = {
            "name": run.config["gateway_network"], "id": "e" * 64, "driver": "bridge"}
        network_file.write_text(json.dumps(networks))
    run.probe_gateway_network("127.0.0.2")
    ownership = run.manifest["gateway_network"]
    assert ownership["created"] is created
    env = run.gateway_environment("127.0.0.2")
    env["FAKE_GATEWAY_SCENARIO"] = "postgres-notready"
    child = run.spawn(["sh", str(run.execution_root / "scripts/run_local_gateway.sh")], "native-gateway", env=env)
    run.workload = child
    try:
        entered = gateway_root / "pg-readiness-entered"
        until = time.monotonic() + 5
        while not entered.exists() and child.poll() is None and time.monotonic() < until:
            time.sleep(.01)
        assert entered.exists(), "native shell never reached daemon PG readiness"
        owned_id = entered.read_text()
        containers = json.loads(container_file.read_text())
        assert containers[owned_id]["name"] == run.config["gateway_name"] + "-pg"
        assert child.poll() is None
        if interruption == "terminate":
            # Exercise the real controller's TERM then finite KILL policy,
            # rather than manually invoking a new cleanup helper.
            run.terminate(child)
            assert json.loads(container_file.read_text()) == foreign, "owned daemon PG survived controller TERM"
            assert run.cleanup() is True
        else:
            # A dead controller cannot run a trap. Recovery has only retained
            # run ownership, not this child's in-memory PID or Docker ID.
            os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=2)
            run.terminate(child)
            assert owned_id in json.loads(container_file.read_text())
            assert _controller_call(["stop", "--state", str(state)]) == 0
    finally:
        run.terminate(child)
    manifest = _manifest(state)
    assert manifest["released"] is True and manifest["release_evidence"]["absent"] is True
    assert manifest["gateway_network_cleanup"]["completed"] is True
    assert json.loads(container_file.read_text()) == foreign
    networks = json.loads(network_file.read_text())
    if created:
        assert set(networks) == {"bridge"}
    else:
        assert len(networks) == 2
        assert networks[test_local_gateway_sh.TRANSPORT_NETWORK]["id"] == ownership["network_id"]
    calls = test_local_gateway_sh._transport_calls(gateway_transport)
    deleted = [argv[-1] for argv in calls if argv[0] in ("stop", "rm")]
    assert owned_id in deleted and "f" * 64 not in deleted
    assert "unrelated-existing-postgres" not in deleted
    assert not any(argv[0] == "volume" for argv in calls)
    # The next normal native operation must pass its real existing-name check.
    next_probe = test_local_gateway_sh._transport_operation(gateway_transport)
    assert next_probe.returncode == 0, next_probe.stderr
    next_identity = json.loads(next_probe.stdout)
    next_serve = test_local_gateway_sh._transport_operation(
        gateway_transport, "serve", GATEWAY_RUN_OWNER="rag-" + "c" * 16,
        GATEWAY_TRANSPORT_NETWORK_ID=next_identity["network_id"],
        GATEWAY_TRANSPORT_NETWORK_CREATED="1" if next_identity["created"] else "0",
    )
    assert next_serve.returncode == 0, next_serve.stderr
    assert json.loads(container_file.read_text()) == foreign
    assert (gateway_root / "rendered-gateway.yaml").is_file()


@functools.lru_cache(maxsize=1)
def _production_fixture_paths():
    # Only the native admission/import/recipe closure, with explicit finite
    # fixture bounds. No checkout, environment, corpus or model-tree copy.
    names = {
        "mainframe_rag.serve.colab_production", "mainframe_rag.serve.colab_corpus",
        "mainframe_rag.ingest.run_ingest", "mainframe_rag.ingest.ibm_pdf",
        "mainframe_rag.ingest.chrome", "mainframe_rag.ingest.classify",
        "mainframe_rag.ingest.identity", "mainframe_rag.ingest.payload",
    }
    pending = list(names)
    files = set()
    while pending:
        name = pending.pop()
        base = ROOT / "src" / name.replace(".", "/")
        path = base.with_suffix(".py") if base.with_suffix(".py").is_file() else base / "__init__.py"
        if not path.is_file() or path in files:
            continue
        files.add(path)
        assert len(files) <= 128 and sum(item.stat().st_size for item in files) < 4 * 1024 * 1024
        for directory in path.parents:
            if directory == ROOT / "src":
                break
            initializer = directory / "__init__.py"
            if initializer.is_file():
                module = initializer.parent.relative_to(ROOT / "src").as_posix().replace("/", ".")
                if module not in names:
                    names.add(module)
                    pending.append(module)
        for node in ast.walk(ast.parse(path.read_bytes())):
            imports = []
            if isinstance(node, ast.Import):
                imports = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                imports = [node.module, *(node.module + "." + alias.name for alias in node.names)]
            for module in imports:
                if module.startswith("mainframe_rag.") and module not in names:
                    names.add(module)
                    pending.append(module)
    return {path.relative_to(ROOT).as_posix() for path in files} | {
        "src/mainframe_rag/retrieve/acronyms_v1.json",
    }


def _execution_fixture(root, *, production=False):
    # Copy actual bounded owner code only, with an original tiny pinned Task;
    # never duplicate the checkout, site-packages or the 52MiB real Task binary.
    source = root / "original-execution-source"
    paths = set(controller.SOURCE_REQUIRED) | {
        "scripts/tools/task-pin.txt", "src/mainframe_rag/__init__.py",
        "src/mainframe_rag/serve/__init__.py", "src/mainframe_rag/serve/colab_storage.py",
        "src/mainframe_rag/serve/budget.py", "src/mainframe_rag/serve/profiles.py",
        "scripts/gateway/strict_finish.py", "scripts/gateway/scoped_passthrough.py",
        "scripts/gateway/trace_privacy.py", "scripts/gateway/log_capture.py", "scripts/colab_hold.py",
    }
    paths.update(path.relative_to(ROOT).as_posix() for path in (ROOT / "taskfiles").iterdir() if path.is_file())
    if production:
        paths.update(_production_fixture_paths())
    assert sum((ROOT / name).stat().st_size for name in paths) < 4 * 1024 * 1024
    for relative in paths:
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((ROOT / relative).read_bytes())
        if (ROOT / relative).stat().st_mode & 0o111:
            path.chmod(0o755)
    task = source / ".tools/bin/task"
    task.parent.mkdir(parents=True)
    task.write_text("#!/bin/sh\nset -eu\n"
                    'if [ $# -ge 6 ] && [ "$1" = "--offline" ] && [ "$2" = "--dir" ] && [ "$4" = "--taskfile" ]; then\n'
                    '  for a in "$@"; do\n'
                    '    if [ "$a" = "--summary" ]; then\n'
                    '      [ "$3" = "$PWD" ] || exit 1\n'
                    '      parent=$(dirname "$5")\n'
                    '      grand=$(cd ../.. && pwd)\n'
                    '      [ "$parent" = "$grand" ] || exit 1\n'
                    '      exit 0\n'
                    '    fi\n'
                    '  done\n'
                    'fi\n'
                    f'exec {shlex.quote(sys.executable)} - "$@" <<\'PY\'\n'
                    '''import json,os,pathlib,subprocess,sys
assert sys.argv[1:3]==['--offline','--dir'] and sys.argv[4]=='--taskfile'
assert pathlib.Path(sys.argv[3])==pathlib.Path.cwd()
assert pathlib.Path(sys.argv[5]).parent==pathlib.Path.cwd().parents[1]
if '--summary' in sys.argv: sys.exit(0)
if 'local:stack' in sys.argv:
    os.chdir(pathlib.Path(sys.argv[5]).parent)
    code="""
import json,os,time
from pathlib import Path
import mainframe_rag.snapshot_probe as p
observed={'value':p.VALUE,'module':p.__file__,'cwd':str(Path.cwd()),'python':os.environ['PY'],
          'origin_changed':Path(os.environ['FAKE_COLAB_ROOT'],'origin-mutated').exists()}
if 'PRODUCTION_CORPUS_DIR' in os.environ:
    from mainframe_rag.config import Settings
    from mainframe_rag.ingest.completion import representation_fingerprint
    from mainframe_rag.ingest.rules_version import extraction_rules_version
    settings=Settings(_env_file=None)
    names=('CORPUS_DIR','PRODUCTION_CORPUS_DIR','PRODUCTION_GOLDEN_PATH','LOCAL_INGEST_PROGRESS',
           'LOCAL_INGEST_REINGEST','LOCAL_STACK_DRYRUN','QDRANT_URL','PYTHONPATH','GATEWAY_EMBED_MODEL',
           'GATEWAY_EMBED_MODEL_REVISION')
    observed['production']={name:os.environ[name] for name in names}
    observed['production'].update(collection=settings.qdrant_collection,prefix=settings.dense_query_prefix,
        context_model=settings.context_llm_model,bm25_cache=settings.bm25_cache_dir,
        representation=representation_fingerprint(settings,extraction_rules_version()))
Path(os.environ['FAKE_COLAB_ROOT'],'snapshot-workload.json').write_text(json.dumps(observed))
time.sleep(float(os.environ.get('FAKE_NATIVE_WORKLOAD_SECONDS','0')))
"""
    subprocess.run([os.environ['PY'],'-c',code],check=True)
PY
''')
    task.chmod(0o755)
    pin = source / "scripts/tools/task-pin.txt"
    pin.write_text("binary-sha256: " + hashlib.sha256(task.read_bytes()).hexdigest() + "\n")
    (source / "src/mainframe_rag/snapshot_probe.py").write_text("VALUE = 'original frozen fixture'\n")
    return source


def _distinct_local_ports(count):
    """Pick `count` loopback ports in one allocation (#1118 A4): every socket
    stays bound until all are chosen, so the kernel cannot hand back a port
    this allocation just released (the controller refuses duplicate ports)."""
    with contextlib.ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(count)]
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        return tuple(sock.getsockname()[1] for sock in sockets)


def _real_ssh_keygen(binaries):
    """The lab's ssh-keygen: the real OpenSSH tool, never a fake (#1183).

    OpenSSH refuses to run for a uid without an account ("No user exists for
    uid"), as in the dev kit image under an arbitrary CI uid. There the real
    tool runs under nss_wrapper with a private account for this uid; elsewhere
    the controller resolves it from PATH as an operator's run does."""
    try:
        pwd.getpwuid(os.getuid())
        return []
    except KeyError:
        pass
    real = shutil.which("ssh-keygen")
    library = next((path for path in ("/usr/lib64/libnss_wrapper.so", "/usr/lib/x86_64-linux-gnu/libnss_wrapper.so")
                    if Path(path).is_file()), None)
    if real is None or library is None:
        pytest.fail("uid has no account and no nss_wrapper is available for the real ssh-keygen", pytrace=False)
    passwd = binaries.parent / "lab-passwd"
    passwd.write_text(f"lab:x:{os.getuid()}:{os.getgid()}:lab:{binaries.parent}:/bin/sh\n")
    wrapper = binaries / "ssh-keygen"
    wrapper.write_text("#!/bin/sh\n"
                       f"LD_PRELOAD={shlex.quote(library)} "
                       'NSS_WRAPPER_PASSWD="$(dirname "$0")/../lab-passwd" '
                       f"NSS_WRAPPER_GROUP=/etc/group exec {shlex.quote(real)} \"$@\"\n")
    wrapper.chmod(0o755)
    return ["--ssh-keygen", str(wrapper)]


FAKE_COLAB_SH = r'''#!/bin/sh
set -eu
self_dir=$(dirname "$0")
fallback() { FAKE_TOOL_NAME=colab exec "$FAKE_PY" "$self_dir/fake_impl.py" "$@"; }
root=$FAKE_COLAB_ROOT
scenario=${FAKE_COLAB_SCENARIO:-success}
[ "$scenario" = "success" ] || fallback "$@"
[ ! -e "$root/fail-calls.json" ] || fallback "$@"
[ $# -ge 5 ] && [ "$1" = "--auth" ] && [ "$2" = "oauth2" ] && [ "$3" = "--config" ] || fallback "$@"
store=$4
cmd=$5
for a in "$@"; do
  case "$a" in *\"*|*\\*|*"
"*) fallback "$@" ;; esac
done
inc() {
  c=0
  if [ -f "$1" ]; then
    read -r c < "$1" || true
  fi
  printf '%s' "$((c + 1))" > "$1"
}
read_all() {
  val=""
  IFS= read -r val < "$1" || true
}
case "$cmd" in
  version)
    [ $# -eq 5 ] || fallback "$@"
    printf '%s\n' "$$" >> "$root/fake-pids"
    printf '["colab", ["--auth", "oauth2", "version"]]\n["cli-store", ["%s"]]\n' "$store" >> "$root/events.jsonl"
    inc "$root/calls-version"
    printf 'Version: %s\n' "${FAKE_COLAB_VERSION:-0.8.0}"
    exit 0
    ;;
  usage)
    [ $# -eq 5 ] && [ ! -e "$root/usage-response.json" ] || fallback "$@"
    active=0
    if [ -f "$root/sessions.json" ]; then
      read_all "$root/sessions.json"
      case "$val" in
        "{}"|"") active=0 ;;
        *,*) fallback "$@" ;;
        \{\"*\":\ \"*\"\}) active=1 ;;
        *) fallback "$@" ;;
      esac
    fi
    printf '%s\n' "$$" >> "$root/fake-pids"
    printf '["colab", ["--auth", "oauth2", "usage"]]\n["cli-store", ["%s"]]\n' "$store" >> "$root/events.jsonl"
    inc "$root/calls-usage"
    inc "$root/usage-reads"
    printf 'Current balance: 200.00 compute units\nUsage rate: 8.00/hr\nActive assignments: %s\n' "$active"
    exit 0
    ;;
  sessions)
    [ $# -eq 5 ] && [ -z "${FAKE_UNNAMED_SESSIONS:-}" ] || fallback "$@"
    if [ ! -f "$root/sessions.json" ]; then
      s="{}"
    else
      read_all "$root/sessions.json"
      s=$val
    fi
    if [ "$s" = "{}" ]; then
      printf '%s\n' "$$" >> "$root/fake-pids"
      printf '["colab", ["--auth", "oauth2", "sessions"]]\n["cli-store", ["%s"]]\n' "$store" >> "$root/events.jsonl"
      inc "$root/calls-sessions"
      printf '[colab] No active sessions found on server.\n'
      exit 0
    fi
    [ -f "$store" ] || fallback "$@"
    read_all "$store"
    l=$val
    [ "$s" = "$l" ] || fallback "$@"
    case "$s" in *,*) fallback "$@" ;; esac
    tmp=${s#\{\"}
    sess=${tmp%%\"*}
    tmp=${s#*\": \"}
    ep=${tmp%%\"*}
    [ "$s" = "{\"$sess\": \"$ep\"}" ] || fallback "$@"
    printf '%s\n' "$$" >> "$root/fake-pids"
    printf '["colab", ["--auth", "oauth2", "sessions"]]\n["cli-store", ["%s"]]\n' "$store" >> "$root/events.jsonl"
    inc "$root/calls-sessions"
    printf '[%s] %s | Hardware: G4 | Shape: HIGH_RAM | Variant: GPU\n' "$sess" "$ep"
    exit 0
    ;;
  upload)
    [ $# -eq 9 ] && [ "$6" = "-s" ] || fallback "$@"
    [ -d "$root/remote" ] || mkdir -p "$root/remote"
    cp -- "$8" "$root/remote/${9##*/}"
    printf '%s\n' "$$" >> "$root/fake-pids"
    printf '["colab", ["--auth", "oauth2", "upload", "-s", "%s", "%s", "%s"]]\n["cli-store", ["%s"]]\n' \
      "$7" "$8" "$9" "$store" >> "$root/events.jsonl"
    inc "$root/calls-upload"
    exit 0
    ;;
  download)
    [ $# -eq 9 ] && [ "$6" = "-s" ] && [ -f "$root/remote/${8##*/}" ] || fallback "$@"
    cp -- "$root/remote/${8##*/}" "$9"
    printf '%s\n' "$$" >> "$root/fake-pids"
    printf '["colab", ["--auth", "oauth2", "download", "-s", "%s", "%s", "%s"]]\n["cli-store", ["%s"]]\n' \
      "$7" "$8" "$9" "$store" >> "$root/events.jsonl"
    inc "$root/calls-download"
    exit 0
    ;;
  new)
    [ "$6" = "-s" ] || fallback "$@"
    if [ -f "$root/sessions.json" ]; then
      read_all "$root/sessions.json"
      [ "$val" = "{}" ] || fallback "$@"
    fi
    if [ -f "$store" ]; then
      read_all "$store"
      [ "$val" = "{}" ] || fallback "$@"
    fi
    if [ $# -eq 7 ]; then
      ev_args=$(printf '"--auth", "oauth2", "new", "-s", "%s"' "$7")
    elif [ $# -eq 9 ] && [ "$8" = "--gpu" ]; then
      ev_args=$(printf '"--auth", "oauth2", "new", "-s", "%s", "--gpu", "%s"' "$7" "$9")
    else
      fallback "$@"
    fi
    printf '["%s", "%s", "%s"]\n' "${COLAB_CLI_REQUEST_TIMEOUT:-}" "${COLAB_CLI_ASSIGN_RETRIES:-}" \
      "${COLAB_CLI_RETRY_BACKOFF:-}" >> "$root/new-env.jsonl"
    [ -d "$root/remote" ] || mkdir -p "$root/remote"
    for f in "$root/remote"/*; do
      [ -e "$f" ] && rm -f -- "$f" || true
    done
    printf '{"%s": "endpoint-owned"}' "$7" > "$root/sessions.json"
    printf '{"%s": "endpoint-owned"}' "$7" > "$store"
    printf '%s\n' "$$" >> "$root/fake-pids"
    printf '["colab", [%s]]\n["cli-store", ["%s"]]\n' "$ev_args" "$store" >> "$root/events.jsonl"
    inc "$root/calls-new"
    printf '[colab] Session READY.\n'
    exit 0
    ;;
  stop)
    [ $# -eq 7 ] && [ "$6" = "-s" ] && [ ! -e "$root/original-source-bytes.json" ] || fallback "$@"
    [ -f "$root/sessions.json" ] && [ -f "$store" ] || fallback "$@"
    read_all "$root/sessions.json"; s=$val
    read_all "$store"; l=$val
    case "$s" in "{\"$7\": "*) case "$s" in *,*) fallback "$@" ;; esac ;; *) fallback "$@" ;; esac
    case "$l" in "{\"$7\": "*) case "$l" in *,*) fallback "$@" ;; esac ;; *) fallback "$@" ;; esac
    printf '{}' > "$root/sessions.json"
    printf '{}' > "$store"
    printf '%s\n' "$$" >> "$root/fake-pids"
    printf '["colab", ["--auth", "oauth2", "stop", "-s", "%s"]]\n["cli-store", ["%s"]]\n' "$7" "$store" >> "$root/events.jsonl"
    inc "$root/calls-stop"
    printf '[colab] Session terminated.\n'
    exit 0
    ;;
  exec)
    if [ $# -eq 13 ] && [ "$6" = "-s" ] && [ "$8" = "--timeout" ] && [ "$10" = "--env" ] && [ "$12" = "-f" ]; then
      case "${13}" in
        *colab_preflight.py)
          [ -f "${13}" ] || fallback "$@"
          [ -d "$root/remote" ] || mkdir -p "$root/remote"
          printf '{"gpu_name": "NVIDIA RTX PRO 6000 Blackwell Server Edition", "vram_mib": 98304, "available_ram_mib": 131072, "free_disk_mib": 200000, "driver_version": "580.100", "admitted": true}' > "$root/remote/colab-preflight.json"
          printf '%s\n' "$$" >> "$root/fake-pids"
          printf '["colab", ["--auth", "oauth2", "exec", "-s", "%s", "--timeout", "%s", "--env", "%s", "-f", "%s"]]\n["cli-store", ["%s"]]\n' \
            "$7" "$9" "${11}" "${13}" "$store" >> "$root/events.jsonl"
          inc "$root/calls-exec"
          exit 0
          ;;
      esac
    fi
    ;;
esac
fallback "$@"
'''

FAKE_DOCKER_SH = r'''#!/bin/sh
set -eu
self_dir=$(dirname "$0")
fallback() { FAKE_TOOL_NAME=docker exec "$FAKE_PY" "$self_dir/fake_impl.py" "$@"; }
root=$FAKE_COLAB_ROOT
scenario=${FAKE_COLAB_SCENARIO:-success}
[ "$scenario" = "success" ] || fallback "$@"
for a in "$@"; do
  case "$a" in *\"*|*\\*|*"
"*) fallback "$@" ;; esac
done
read_nw() {
  nw=""
  if [ -f "$root/gateway-networks.json" ]; then
    IFS= read -r nw < "$root/gateway-networks.json" || true
  fi
}
parse_single_nw() {
  case "$nw" in
    "{}"|"") nw_k=""; nw_v=""; return 1 ;;
    *,*) return 2 ;;
    \{\"*\":\ \"*\"\})
      tmp=${nw#\{\"}
      nw_k=${tmp%%\"*}
      tmp=${nw#*\": \"}
      nw_v=${tmp%%\"*}
      [ "$nw" = "{\"$nw_k\": \"$nw_v\"}" ] || return 2
      return 0
      ;;
    *) return 2 ;;
  esac
}
case "${1:-}" in
  image)
    [ $# -eq 3 ] && [ "$2" = "inspect" ] || fallback "$@"
    printf '%s\n' "$$" >> "$root/fake-pids"
    printf '["docker", ["image", "inspect", "%s"]]\n' "$3" >> "$root/events.jsonl"
    printf 'sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n'
    exit 0
    ;;
  ps)
    [ $# -eq 5 ] && [ "$2" = "-aq" ] && [ "$3" = "--no-trunc" ] && [ "$4" = "--filter" ] || fallback "$@"
    case "$5" in label=io.mainframe-rag.gateway-run=*) ;; *) fallback "$@" ;; esac
    printf '%s\n' "$$" >> "$root/fake-pids"
    printf '["docker", ["ps", "-aq", "--no-trunc", "--filter", "%s"]]\n' "$5" >> "$root/events.jsonl"
    exit 0
    ;;
  network)
    if [ $# -eq 5 ] && [ "$2" = "inspect" ]; then
      if [ "$3" = "bridge" ]; then
        case "$5" in *IPAM*) ;; *) fallback "$@" ;; esac
        printf '%s\n' "$$" >> "$root/fake-pids"
        printf '["docker", ["network", "inspect", "bridge", "%s", "%s"]]\n' "$4" "$5" >> "$root/events.jsonl"
        printf '127.0.0.2\n'
        exit 0
      fi
      read_nw
      rc=0; parse_single_nw || rc=$?
      if [ "$rc" -eq 1 ]; then
        printf '%s\n' "$$" >> "$root/fake-pids"
        printf '["docker", ["network", "inspect", "%s", "%s", "%s"]]\n' "$3" "$4" "$5" >> "$root/events.jsonl"
        exit 1
      elif [ "$rc" -eq 0 ]; then
        printf '%s\n' "$$" >> "$root/fake-pids"
        printf '["docker", ["network", "inspect", "%s", "%s", "%s"]]\n' "$3" "$4" "$5" >> "$root/events.jsonl"
        if [ "$3" = "$nw_k" ]; then
          printf '%s bridge\n' "$nw_v"
          exit 0
        fi
        exit 1
      fi
    elif [ "$2" = "create" ]; then
      read_nw
      rc=0; parse_single_nw || rc=$?
      [ "$rc" -eq 1 ] || fallback "$@"
      if [ $# -eq 3 ]; then
        target=$3
        ev_args=$(printf '"network", "create", "%s"' "$3")
      elif [ $# -eq 5 ] && [ "$3" = "--subnet" ]; then
        target=$5
        ev_args=$(printf '"network", "create", "--subnet", "%s", "%s"' "$4" "$5")
      else
        fallback "$@"
      fi
      seq=0
      [ -f "$root/gateway-network-sequence" ] && { IFS= read -r seq < "$root/gateway-network-sequence" || true; }
      seq=$((seq + 1))
      printf '%s' "$seq" > "$root/gateway-network-sequence"
      nid=$(printf '%064x' "$seq")
      printf '{"%s": "%s"}' "$target" "$nid" > "$root/gateway-networks.json"
      printf '%s\n' "$$" >> "$root/fake-pids"
      printf '["docker", [%s]]\n' "$ev_args" >> "$root/events.jsonl"
      printf '%s\n' "$nid"
      exit 0
    elif [ $# -eq 7 ] && [ "$2" = "ls" ] && [ "$4" = "--filter" ]; then
      case "$5" in id=*) expected=${5#id=} ;; *) fallback "$@" ;; esac
      read_nw
      rc=0; parse_single_nw || rc=$?
      [ "$rc" -eq 0 ] || [ "$rc" -eq 1 ] || fallback "$@"
      printf '%s\n' "$$" >> "$root/fake-pids"
      printf '["docker", ["network", "ls", "%s", "--filter", "%s", "%s", "%s"]]\n' "$3" "$5" "$6" "$7" >> "$root/events.jsonl"
      if [ "$rc" -eq 0 ] && [ "$nw_v" = "$expected" ]; then
        printf '%s\n' "$nw_v"
      fi
      exit 0
    elif [ $# -eq 3 ] && [ "$2" = "rm" ]; then
      read_nw
      rc=0; parse_single_nw || rc=$?
      [ "$rc" -eq 0 ] && [ "$nw_v" = "$3" ] || fallback "$@"
      printf '{}' > "$root/gateway-networks.json"
      printf '%s\n' "$$" >> "$root/fake-pids"
      printf '["docker", ["network", "rm", "%s"]]\n' "$3" >> "$root/events.jsonl"
      exit 0
    fi
    ;;
esac
fallback "$@"
'''


def _write_fake_binaries(binaries: Path) -> Path:
    binaries.mkdir(exist_ok=True)
    impl = binaries / "fake_impl.py"
    impl.write_text(f"#!{sys.executable}\n" + FAKE)
    impl.chmod(0o755)
    for name, shell_body in (("colab", FAKE_COLAB_SH), ("docker", FAKE_DOCKER_SH)):
        executable = binaries / name
        executable.write_text(shell_body.replace('"$FAKE_PY"', shlex.quote(sys.executable)))
        executable.chmod(0o755)
    ssh = binaries / "ssh"
    ssh.write_text(f"#!{sys.executable}\n" + FAKE)
    ssh.chmod(0o755)
    return binaries


@pytest.fixture(scope="module")
def _cpu_proof_cache(tmp_path_factory):
    """Cache one genuinely executed CPU-transport proof per source-closure variant
    so GPU/storage test setup reuses a real transport-receipt.json without
    repeating identical CPU runs."""
    cache = {}
    roots = []
    try:
        def get(production: bool):
            if production in cache:
                return cache[production]
            root = tmp_path_factory.mktemp(f"cpu-proof-{'prod' if production else 'std'}")
            roots.append(root)
            source = _execution_fixture(root, production=production)
            binaries = _write_fake_binaries(root / "bin")
            reasoning_port, embedding_port = _distinct_local_ports(2)
            command = [sys.executable, str(ROOT / "scripts/colab.py")]
            common = ["--dataset", "synthetic", "--gateway-image", IMAGE,
                      "--colab", str(binaries / "colab"), "--ssh", str(binaries / "ssh"),
                      "--docker", str(binaries / "docker"), "--reasoning-port", str(reasoning_port),
                      "--embedding-port", str(embedding_port), "--deadline-seconds", "30",
                      *_real_ssh_keygen(binaries)]
            cpu = root / "cpu-proof"
            with pytest.MonkeyPatch.context() as patch:
                patch.setenv("COLAB_ASSIGNMENT_LOCK_DIR", str(root / "assignment-lock"))
                patch.setenv(controller.TEST_TIME_SCALE_ENV, str(TEST_TIME_SCALE))
                patch.setenv("FAKE_COLAB_ROOT", str(root))
                patch.setenv("PYTHONPATH", os.pathsep.join((str(ROOT / "src"), str(ROOT))))
                patch.delenv("GATEWAY_NAME", raising=False)
                patch.delenv("PG_NET", raising=False)
                patch.setenv("GATEWAY_DRYRUN", "0")
                patch.setenv("FAKE_COLAB_SOURCE_ROOT", str(source))
                assert _controller_call(["prepare", "--state", str(cpu), "--profile", "COLAB_CPU_TRANSPORT"]
                                        + common, source_root=source) == 0
                proof = _run_direct(command, cpu, "/bin/true")
                assert proof.returncode == 0, proof.stdout + proof.stderr + _run_trail(cpu)
            receipt = (cpu / "transport-receipt.json").read_bytes()
            cache[production] = (receipt, reasoning_port, embedding_port)
            return cache[production]

        yield get
    finally:
        for root in roots:
            ledger = root / "fake-pids"
            if ledger.exists():
                for pid in {int(line) for line in ledger.read_text().splitlines()}:
                    try:
                        argv = Path(f"/proc/{pid}/cmdline").read_bytes()
                        if str(root / "bin").encode() in argv:
                            os.kill(pid, signal.SIGTERM)
                    except (ProcessLookupError, FileNotFoundError):
                        pass
            for execution in root.glob("*/execution"):
                for directory, children, _ in os.walk(execution):
                    Path(directory).chmod(0o700)
                    for name in children:
                        (Path(directory) / name).chmod(0o700)


@pytest.fixture
def local_ports():
    """The reasoning, embedding and Qdrant forward ports of one test."""
    return _distinct_local_ports(3)


@pytest.fixture
def lab(tmp_path, monkeypatch, request, local_ports, _cpu_proof_cache):
    production = "storage_lab" in request.fixturenames
    source = _execution_fixture(tmp_path, production=production)
    binaries = _write_fake_binaries(tmp_path / "bin")
    monkeypatch.setenv("FAKE_COLAB_ROOT", str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join((str(ROOT / "src"), str(ROOT))))
    monkeypatch.delenv("GATEWAY_NAME", raising=False)
    monkeypatch.delenv("PG_NET", raising=False)
    monkeypatch.setenv("GATEWAY_DRYRUN", "0")
    monkeypatch.setenv("FAKE_COLAB_SOURCE_ROOT", str(source))
    profile = getattr(request, "param", "COLAB_CPU_TRANSPORT")
    if profile != "COLAB_CPU_TRANSPORT" or production:
        cached_receipt, r_port, e_port = _cpu_proof_cache(production)
        reasoning_port, embedding_port = str(r_port), str(e_port)
    else:
        cached_receipt = None
        reasoning_port, embedding_port = (str(port) for port in local_ports[:2])
    state = tmp_path / "private-run"
    command = [sys.executable, str(ROOT / "scripts/colab.py")]
    common = ["--dataset", "synthetic", "--gateway-image", IMAGE,
              "--colab", str(binaries / "colab"), "--ssh", str(binaries / "ssh"),
              "--docker", str(binaries / "docker"), "--reasoning-port", reasoning_port,
              "--embedding-port", embedding_port, "--deadline-seconds", "30", *_real_ssh_keygen(binaries)]
    prerequisites = []
    if profile != "COLAB_CPU_TRANSPORT":
        receipt_path = tmp_path / "cpu-transport-receipt.json"
        receipt_path.write_bytes(cached_receipt)
        inference_lock = tmp_path / "inference.lock"
        inference_lock.write_text(_reference_lock())
        prerequisites = ["--inference-lock", str(inference_lock),
                         "--transport-receipt", str(receipt_path)]
    assert _controller_call(["prepare", "--state", str(state), "--profile", profile] + common + prerequisites,
                            source_root=source) == 0
    if production and cached_receipt is not None:
        (state / "transport-receipt.json").write_bytes(cached_receipt)
    try:
        yield tmp_path, state, command
    finally:
        ledger = tmp_path / "fake-pids"
        if ledger.exists():
            for pid in {int(line) for line in ledger.read_text().splitlines()}:
                try:
                    argv = Path(f"/proc/{pid}/cmdline").read_bytes()
                    if str(binaries).encode() in argv:
                        os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                except FileNotFoundError:
                    pass
        # Restore only test-owned snapshot directories for bounded fixture
        # cleanup after their children are gone. Source files remain read-only.
        for execution in tmp_path.glob("*/execution"):
            for directory, children, _ in os.walk(execution):
                Path(directory).chmod(0o700)
                for name in children:
                    (Path(directory) / name).chmod(0o700)


@pytest.fixture
def storage_lab(lab, retained, original_inputs, monkeypatch, local_ports):
    root, base, _ = lab
    original = _manifest(base)
    source = Path(original["origin"]["source_root"])
    kubectl = root / "bin/kubectl"
    kubectl.write_text(f"#!{sys.executable}\n" + FAKE)
    kubectl.chmod(0o755)
    (root / "storage-fixture.json").write_text(json.dumps(retained))
    config, _, arguments, evidence = original_inputs
    config["namespace"] = "retained"
    profile = controller.build_profile("COLAB_G4_BF16", deadline_seconds=30)
    arguments["recipe_root"] = source
    pins = {"vllm": "0.28.0", "transformers": "5.15.0", "torch": "2.11.0",
            "tokenizers": "0.0.0+originalfixture", "huggingface-hub": "1.0.0"}
    arguments["runtime_pins"] = pins
    evidence["runtime"] = {name: pins[name] for name in ("vllm", "transformers", "tokenizers", "torch")}
    evidence["provenance"]["runtime_sha256"] = test_colab_production._digest(evidence["runtime"])
    test_colab_production._json(Path(config["embedding_evidence"]) / "manifest.json", evidence)
    fields = ("embed_mode", "embed_model", "embed_model_revision", "dense_dim", "qdrant_collection",
              "bm25_model", "bm25_weights_revision", "bm25_cache_dir", "dense_query_prefix",
              "acronym_expansion_enabled", "comparative_split_enabled", "diagnostic_dualpath_enabled",
              "contextual_embed_enabled", "context_llm_model", "context_max_chars", "embed_max_input_chars",
              "ingest_max_pdf_bytes", "ingest_max_doc_pages", "ingest_max_doc_chunks", "ingest_alias_publish",
              "query_max_chars")
    for name in tuple(os.environ):
        if name.casefold() in fields:
            monkeypatch.delenv(name)
    for name in fields:
        value = getattr(arguments["settings"], name)
        if value is not None:
            monkeypatch.setenv(name.upper(), str(value).lower() if type(value) is bool else str(value))
    # The existing complete factory checks actual original PDF/artifact bytes
    # and native query producers; it never substitutes admission success.
    expected, _, _ = test_colab_production._complete((config, profile, arguments, evidence))
    target = {"namespace": "retained", "claim_uid": "claim-original", "pv_uid": "pv-original-uid",
              "storage_path": "/qdrant/storage", "logical_collection": "original_manuals"}
    ledger = Path(config["data_state"]) / "retained-index-binding.json"
    stored = json.loads(ledger.read_text())
    stored["target"] = target
    test_colab_production._json(ledger, stored)
    approval = root / "original-production-approval.json"
    test_colab_production._json(approval, {
        "schema": 1, "pooling_producer": arguments["pooling_producer"],
        "census_producer": {"development_sha": "6" * 40, "source_sha256": "7" * 64},
        "source_scan": {"max_entries": 100, "max_bytes": 32 * 1024, "deadline_seconds": 20},
    })
    inference = root / "original-production-inference.lock"
    inference.write_text("\n".join(f"{name}=={version} --hash=sha256:" + "0" * 64
                                   for name, version in pins.items()) + "\n")
    runtime = {"software": evidence["runtime"], "models": [{
        "model_id": profile["servers"][1]["model_id"], "resolved_revision": profile["servers"][1]["revision"],
        "server_argv_sha256": test_colab_production._digest(profile["servers"][1]["argv"]),
        "metadata_sha256": {name: row["sha256"] for name, row in evidence["files"].items()},
    }]}
    test_colab_production._json(root / "original-runtime-observed.json", runtime)
    assert (base / "transport-receipt.json").is_file()
    (root / "events.jsonl").write_text("")
    kubeconfig = root / "original-kubeconfig"
    kubeconfig.write_text("original fake Kubernetes client input\n")
    port = local_ports[2]
    state = _prepare_new(base, root / "retained-qdrant-run", profile="COLAB_G4_BF16", extra=[
        "--dataset", "production", "--corpus", config["corpus"], "--golden", config["golden"],
        "--inventory", config["inventory"], "--data-state", config["data_state"],
        "--source-inventory", config["source_inventory"], "--embedding-evidence", config["embedding_evidence"],
        "--production-approval", str(approval), "--inference-lock", str(inference),
        "--transport-receipt", str(base / "transport-receipt.json"),
        "--kubeconfig", str(kubeconfig), "--kube-context", "original-kind", "--namespace", "retained",
        "--qdrant-service", "qdrant", "--kubectl", str(kubectl), "--qdrant-port", str(port),
    ])
    run = controller.Run(state)
    assert run.manifest["production"]["summary"]["source_count"] == 2
    assert run.production_admission().environment["QDRANT_COLLECTION"] == "original_manuals"
    assert expected.query_input_counts == (1, 2)
    run.cleanup_reserve = 10
    try:
        yield root, run, retained
    finally:
        for child in reversed(run.children):
            run.terminate(child)


def _prepare_production_again(run, name, *, extra=(), approval=None):
    extra = list(extra)
    for field in ("corpus", "golden", "inventory", "source_inventory", "embedding_evidence", "production_approval",
                  "data_state", "kubeconfig", "kube_context", "namespace", "qdrant_service",
                  "inference_lock", "transport_receipt", "qdrant_port"):
        value = approval if field == "production_approval" and approval is not None else run.config[field]
        extra += ["--" + field.replace("_", "-"), str(value)]
    extra += ["--dataset", "production", "--kubectl", run.tools["kubectl"]]
    return _prepare_new(run.state, run.state.parent / name, profile="COLAB_G4_BF16", extra=extra)


def _fresh_cli(run, name="fresh-initialization", *, extra=()):
    argv = ["initialize-fresh", "--state", str(run.state.parent / name), "--collection", "original_manuals",
            "--profile", "COLAB_G4_BF16", "--deadline-seconds", "30", "--kubectl", run.tools["kubectl"],
            "--qdrant-port", str(run.config["qdrant_port"])]
    for field in ("corpus", "golden", "inventory", "source_inventory", "embedding_evidence", "production_approval",
                  "data_state", "kubeconfig", "kube_context", "namespace", "qdrant_service", "inference_lock"):
        argv += ["--" + field.replace("_", "-"), run.config[field]]
    return _controller_call([*argv, *extra], source_root=run.origin_source_root)


def test_fresh_cli_proves_storage_releases_forward_and_next_ordinary_prepare_works(storage_lab):
    root, run, _ = storage_lab
    ledger = Path(run.config["data_state"]) / "retained-index-binding.json"
    ledger.unlink()
    assert _fresh_cli(run) == 0
    state = run.state.parent / "fresh-initialization"
    manifest = _manifest(state)
    assert manifest["phase"] == "initialized" and manifest["local_forward_released"] is True
    assert manifest["allocation_attempted"] is False and manifest["endpoint"] is None
    assert not (state / "execution").exists()
    assert manifest["initialization"]["inventory"] == {"collections": 1, "aliases": 0, "controls_checked": 0}
    assert json.loads(ledger.read_text())["target"] == {
        "namespace": "retained", "claim_uid": "claim-original", "pv_uid": "pv-original-uid",
        "storage_path": "/qdrant/storage", "logical_collection": "original_manuals"}
    assert [(kind, argv) for kind, argv in _events(root) if kind == "qdrant-read"] == [
        ("qdrant-read", ["GET", "/collections"]), ("qdrant-read", ["GET", "/aliases"])]
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", run.config["qdrant_port"]))
    for command in (["stop", "--state", str(state)], ["run", "--state", str(state), "--approve-cu", "20"]):
        assert _controller_call(command) == 2
    assert not any(kind in ("colab", "docker", "ssh", "ssh-keygen") for kind, _ in _events(root))
    next_state = _prepare_production_again(run, "ordinary-after-fresh-binding")
    ordinary = controller.Run(next_state)
    assert ordinary.production_admission().manifest["sources_verified"] is True
    original = ledger.read_bytes()
    assert _fresh_cli(run, "duplicate-initialization") == 2
    assert ledger.read_bytes() == original


@pytest.mark.parametrize("failure", ["oversized", "replace-producer"])
def test_fresh_cli_refusal_releases_forward_then_retry_reproves_target(storage_lab, monkeypatch, failure):
    root, run, _ = storage_lab
    ledger = Path(run.config["data_state"]) / "retained-index-binding.json"
    ledger.unlink()
    monkeypatch.setenv("FAKE_FRESH_API", failure)
    assert _fresh_cli(run) == 2
    assert not ledger.exists()
    manifest = json.loads((run.state.parent / "fresh-initialization/manifest.json").read_text())
    assert manifest["local_forward_released"] is True
    monkeypatch.delenv("FAKE_FRESH_API")
    (root / "fresh-producer-replaced").unlink(missing_ok=True)
    assert _fresh_cli(run, "fresh-after-refusal") == 0
    assert ledger.exists()
    assert not any(kind in ("colab", "docker", "ssh", "ssh-keygen") for kind, _ in _events(root))


@pytest.mark.parametrize("mode", ["slow-chunk"])
def test_fresh_http_progress_cannot_extend_absolute_deadline(storage_lab, monkeypatch, mode):
    root, run, _ = storage_lab
    ledger = Path(run.config["data_state"]) / "retained-index-binding.json"
    ledger.unlink()
    approval = Path(run.config["production_approval"])
    value = json.loads(approval.read_text())
    value["source_scan"]["deadline_seconds"] = 2
    test_colab_production._json(approval, value)
    monkeypatch.setenv("FAKE_FRESH_API", mode)
    started = time.monotonic()
    assert _fresh_cli(run, extra=("--deadline-seconds", "3")) == 2
    assert time.monotonic() - started < 8
    assert (root / "fresh-slow-started").exists(), "the actual framing read must have started"
    assert not ledger.exists()
    manifest = json.loads((run.state.parent / "fresh-initialization/manifest.json").read_text())
    assert manifest["local_forward_released"] is True
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", run.config["qdrant_port"]))


def test_fresh_cleanup_finishes_before_honoring_another_interrupt(storage_lab, monkeypatch):
    root, run, _ = storage_lab
    interrupt = signal.SIGTERM
    (Path(run.config["data_state"]) / "retained-index-binding.json").unlink()
    monkeypatch.setenv("FAKE_FRESH_API", "resist-cleanup")
    delivered = []

    def interrupt_term_wait():
        until = time.monotonic() + 8
        while time.monotonic() < until:
            if (root / "fresh-forward-term").exists():
                os.kill(os.getpid(), interrupt)
                delivered.append(True)
                return
            time.sleep(.01)

    sender = threading.Thread(target=interrupt_term_wait, daemon=True)
    sender.start()
    try:
        assert _fresh_cli(run) == 0
    finally:
        sender.join(timeout=8)
    assert delivered == [True]
    manifest = json.loads((run.state.parent / "fresh-initialization/manifest.json").read_text())
    assert manifest["local_forward_released"] is True
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", run.config["qdrant_port"]))


def _production_cli(state, *, stop=False, workload=(), timeout=20):
    argv = [sys.executable, str(ROOT / "scripts/colab.py"), "stop" if stop else "run", "--state", str(state)]
    if not stop:
        argv += ["--approve-cu", "20"]
        if workload:
            argv += ["--", *workload]
    result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    if result.returncode != 0:
        print(_run_trail(state))  # shown only for failing tests
    return result


def test_production_prepare_refuses_maxima_only_census_without_independent_inputs(lab):
    root, base, _ = lab
    original = _manifest(base)
    corpus = root / "unmeasured-original-corpus"
    corpus.mkdir()
    golden = root / "unmeasured-original-golden.jsonl"
    golden.write_text('{"query":"Original question","expected_doc_ids":["original"]}\n')
    inventory = root / "maxima-only.json"
    inventory.write_text('{"max_document_tokens":8,"max_query_tokens":3}\n')
    kubeconfig = root / "original-kubeconfig"
    kubeconfig.write_text("original fake Kubernetes client input\n")
    state = root / "must-refuse-incomplete-production"
    argv = ["prepare", "--state", str(state), "--profile", "COLAB_G4_BF16",
            "--dataset", "production", "--gateway-image", IMAGE,
            "--corpus", str(corpus), "--golden", str(golden), "--inventory", str(inventory),
            "--data-state", str(root / "unknown-retained-data"), "--kubeconfig", str(kubeconfig),
            "--kube-context", "original-kind", "--namespace", "retained", "--qdrant-service", "qdrant"]
    for name in ("colab", "ssh", "ssh_keygen", "docker"):
        argv += ["--" + name.replace("_", "-"), original["tools"][name]]
    argv += ["--kubectl", original["tools"]["docker"]]
    assert _controller_call(argv, source_root=Path(original["origin"]["source_root"])) == 2
    assert _events(root) == [], "incomplete evidence reached an external tool"
    assert not state.exists(), "incomplete evidence was published as prepared production"


@pytest.mark.parametrize("lab,scenario", [
    ("COLAB_G4_BF16", "bad_gpu"),
    ("COLAB_CPU_TRANSPORT", "spent_cap_zero_rate"),
], indirect=["lab"], ids=["bad-assignment", "spent-cap-zero-rate"])
def test_unusable_assignment_refuses_before_model_runtime_and_releases(lab, monkeypatch, scenario):
    root, state, command = lab
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", scenario)
    result = _run_direct(command, state, sys.executable, "-c", "raise AssertionError('must not run')")
    events = _events(root)
    assert result.returncode != 0
    assert not any("colab_runtime.py" in " ".join(argv) for _, argv in events)
    manifest = _manifest(state)
    assert manifest["released"] is True
    if scenario == "bad_gpu":
        assert not any(kind == "ssh" for kind, _ in events)
        stopped = [argv[argv.index("-s") + 1] for kind, argv in events if kind == "colab" and "stop" in argv]
        assert stopped == [manifest["session"]]
    assert json.loads((root / "sessions.json").read_text()) == {}


@pytest.mark.parametrize("lab", ["COLAB_CPU_TRANSPORT"], indirect=True)
def test_interrupt_quiesces_workload_before_remote_export_and_release(lab):
    root, state, command = lab
    program = (
        "import json,signal,time\n"
        f"from pathlib import Path\np=Path({str(root / 'events.jsonl')!r})\n"
        f"ready=Path({str(root / 'workload-started')!r})\n"
        "def stop(*args):\n"
        " with p.open('a') as f: f.write(json.dumps(['workload-stopped',[]])+'\\n')\n"
        " raise SystemExit(0)\n"
        "signal.signal(signal.SIGTERM,stop)\n"
        "ready.touch()\n"
        "until=time.monotonic()+10\n"
        "while time.monotonic()<until: time.sleep(.02)\n"
    )
    process = subprocess.Popen(command + ["run", "--state", str(state), "--approve-cu", "20",
                                         "--", sys.executable, "-c", program],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 8
        while not (root / "workload-started").exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(.02)
        assert (root / "workload-started").exists(), "controller never reached the synthetic workload"
        process.send_signal(signal.SIGINT)
        stdout, stderr = process.communicate(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=3)
    assert process.returncode == 130, stdout + stderr + _run_trail(state)
    events = _events(root)
    stopped = next(i for i, (kind, _) in enumerate(events) if kind == "workload-stopped")
    remote_teardown = next(i for i, (kind, argv) in enumerate(events)
                           if kind == "colab" and "upload" in argv and argv[-1] == "/content/colab-stop")
    assert stopped < remote_teardown
    assert json.loads((root / "sessions.json").read_text()) == {}


@pytest.mark.parametrize("lab", ["COLAB_G4_BF16"], indirect=True)
def test_paid_execution_uses_frozen_uploads_gateway_task_and_fresh_imports_during_origin_mutation(lab, monkeypatch):
    root, state, command = lab
    manifest = _manifest(state)
    execution = state / "execution"
    origin = Path(manifest["origin"]["source_root"])
    expected_profile = (execution / "src/mainframe_rag/serve/colab_profiles.py").read_bytes()
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", "origin_mutation")
    # Run from a decoy checkout: only the frozen execution tree may be the cwd.
    decoy = root / "decoy-checkout"
    decoy.mkdir()
    result = _run_direct(command, state, timeout=20, cwd=decoy)
    assert result.returncode == 0, result.stdout + result.stderr
    observed = json.loads((root / "snapshot-workload.json").read_text())
    assert observed == {
        "value": "original frozen fixture",
        "module": str(execution / "src/mainframe_rag/snapshot_probe.py"),
        "cwd": str(execution), "python": sys.executable, "origin_changed": True,
    }
    assert (root / "remote/colab_profiles.py").read_bytes() == expected_profile
    executions = [argv[argv.index("-f") + 1] for kind, argv in _events(root)
                  if kind == "colab" and argv[2] == "exec"]
    assert executions == [str(execution / "scripts/colab_preflight.py"),
                          str(execution / "scripts/colab_runtime.py")]
    runtime_call = next(argv for kind, argv in _events(root)
                        if kind == "colab" and argv[2] == "exec" and argv[-1].endswith("colab_runtime.py"))
    assert "RAG_COLAB_DEVELOPMENT_SHA=" + manifest["development_sha"] in runtime_call
    # The fake modifies the original gateway and Task to fail after allocation;
    # successful probing and the imported marker therefore require the copies.
    restored = controller.source_identity(origin)
    assert restored == manifest["execution"]["source"]
    assert hashlib.sha256((origin / ".tools/bin/task").read_bytes()).hexdigest() == \
        manifest["execution"]["task_sha256"]
    assert manifest["execution"]["source"]["source_bytes"] < 2 * 1024 * 1024
    assert manifest["execution"]["task_bytes"] < 4096
    assert not any((execution / name).exists() for name in (".git", ".venv", ".env", "corpus"))
    finished = _manifest(state)
    assert finished["released"] is True and finished["release_evidence"]["absent"] is True
    assert not (state / "transport-receipt.json").exists(), "GPU success cannot certify CPU transport"
    assert json.loads((root / "sessions.json").read_text()) == {}
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", "success")
    ordinary = _prepare_new(state, root / "ordinary-after-source-restoration")
    next_run = _run_direct(command, ordinary, "/bin/true")
    assert next_run.returncode == 0, next_run.stdout + next_run.stderr
    assert (ordinary / "transport-receipt.json").is_file()


@pytest.mark.parametrize("changed", ["source", "task", "dotenv"])
def test_tampered_execution_snapshot_refuses_before_tools_then_restored_snapshot_runs(lab, changed):
    root, state, command = lab
    execution = state / "execution"
    relative = {"source": "scripts/colab_preflight.py", "task": ".tools/bin/task", "dotenv": ".env"}[changed]
    target = execution / relative
    original = target.read_bytes() if changed != "dotenv" else None
    if changed == "dotenv":
        execution.chmod(0o700)
        target.write_text("ORIGINAL_SYNTHETIC_SETTING=unsupported\n")
        execution.chmod(0o500)
    else:
        target.chmod(0o600)
        target.write_bytes(original + b"\n# original synthetic tampering\n")
        target.chmod(0o500 if changed == "task" else 0o400)
    rejected = _run_direct(command, state, "/bin/true", timeout=5)
    assert rejected.returncode == 2
    assert _events(root) == []
    assert _manifest(state)["allocation_attempted"] is False
    if changed == "dotenv":
        execution.chmod(0o700)
        target.unlink()
        execution.chmod(0o500)
    else:
        target.chmod(0o600)
        target.write_bytes(original)
        target.chmod(0o500 if changed == "task" else 0o400)
    result = _run_direct(command, state, "/bin/true")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (state / "transport-receipt.json").is_file()


@pytest.mark.parametrize("changed", ["task", "copy_race", "gateway_capture"])
def test_prepare_publishes_only_exact_bounded_source_and_pinned_tool_then_next_candidate_runs(lab, monkeypatch, changed):
    root, base, command = lab
    state = root / "rejected-source-candidate"
    argv, source = _prepare_arguments(base, state)
    task = source / ".tools/bin/task"
    original_task = task.read_bytes()
    capture = source / "scripts/gateway/log_capture.py"
    original_capture = capture.read_bytes()
    read_bounded = controller.read_bounded_input
    if changed == "task":
        task.write_bytes(original_task + b"\n# mismatched original tool\n")
    elif changed == "gateway_capture":
        capture.unlink()
    else:
        def changed_during_copy(path, limit):
            raw = read_bounded(path, limit)
            return raw + b"\n# original concurrent edit\n" if path == source / "scripts/colab_preflight.py" else raw

        monkeypatch.setattr(controller, "read_bounded_input", changed_during_copy)
    assert _controller_call(argv, source_root=source) == 2
    assert not (state / "manifest.json").exists(), "a partial or mismatched copy became a prepared candidate"
    assert _events(root) == []
    assert not (state / "execution/.env").exists(), "private configuration was copied"
    if changed == "task":
        task.write_bytes(original_task)
    elif changed == "gateway_capture":
        capture.write_bytes(original_capture)
    else:
        monkeypatch.setattr(controller, "read_bounded_input", read_bounded)
    ordinary = _prepare_new(base, root / "ordinary-after-invalid-source")
    result = _run_direct(command, ordinary, "/bin/true")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (ordinary / "transport-receipt.json").is_file()


@pytest.mark.parametrize("bounded", ["source_bytes", "source_entries", "task_bytes"])
def test_prepare_copy_enforces_separate_source_and_tool_caps_without_allocating(lab, monkeypatch, bounded):
    root, base, _ = lab
    state = root / "bounded-source-refusal"
    argv, source = _prepare_arguments(base, state)
    if bounded == "source_bytes":
        monkeypatch.setattr(controller, "SOURCE_LIMIT_BYTES", 1)
    elif bounded == "source_entries":
        monkeypatch.setattr(controller, "SOURCE_ENTRY_LIMIT", 1)
    else:
        monkeypatch.setattr(controller, "TASK_BINARY_LIMIT_BYTES", 1)
    assert _controller_call(argv, source_root=source) == 2
    assert not (state / "manifest.json").exists()
    assert _events(root) == []
    copied = state / "execution/.tools/bin/task"
    assert not copied.exists(), "a tool larger than its independent envelope was copied"


def test_snapshot_recovery_releases_owned_session_despite_changed_origin_then_next_run_works(lab, monkeypatch):
    root, base, command = lab
    state = _prepare_short_deadline(base, root / "short-deadline-run")
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", "stop_fail")
    # A persistent stop failure is retried until the run deadline (#746).
    failed = _run_direct(command, state, "/bin/true", timeout=60)
    assert failed.returncode == 1
    manifest = _manifest(state)
    events = [event["event"] for event in manifest["events"]]
    assert manifest["release_retries"] >= 1 and manifest["released"] is False
    assert events.index("session_release_unverified") > events.index("session_release_retrying")
    assert time.time() < manifest["expires_at"] + 15, "release retries must stay within the hard deadline"
    assert json.loads((root / "sessions.json").read_text()) == {manifest["session"]: "endpoint-owned"}
    source = Path(manifest["origin"]["source_root"])
    changed = source / "scripts/run_local_gateway.sh"
    original = changed.read_bytes()
    changed.write_text("exit 97\n")
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", "success")
    recovered = subprocess.run(command + ["stop", "--state", str(state)],
                               capture_output=True, text=True, timeout=15, check=False)
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    assert json.loads((root / "sessions.json").read_text()) == {}
    assert json.loads((root / "gateway-networks.json").read_text()) == {}
    assert not (state / "transport-receipt.json").exists()
    changed.write_bytes(original)
    ordinary = _prepare_new(state, root / "ordinary-after-frozen-recovery")
    result = _run_direct(command, ordinary, "/bin/true")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (ordinary / "transport-receipt.json").is_file()


@pytest.mark.parametrize("holder", ["recorded-pid", "unrecorded-pid"])
def test_separate_run_states_share_assignment_ownership_and_allow_next_run(lab, monkeypatch, capsys, holder):
    """#789: one account-wide assignment lock; the refusal names its holder and a
    distinct state cannot allocate until that owner releases it."""
    root, state, _ = lab
    second = _prepare_new(state, root / "second-private-run")
    entered = []
    monkeypatch.setattr(controller.Run, "run", lambda self, approval, workload: entered.append(self.state) or 0)
    lock_path = Path(os.environ["COLAB_ASSIGNMENT_LOCK_DIR"]) / "assignment.lock"
    lock_path.parent.mkdir(mode=0o700, exist_ok=True)
    with (controller.assignment_lock() if holder == "recorded-pid" else
          os.fdopen(os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600), "r+b")) as held:
        if holder == "unrecorded-pid":
            held.truncate(0)
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        capsys.readouterr()
        assert _controller_call(["run", "--state", str(second), "--approve-cu", "20"]) == 2
        assert entered == [], "a distinct state bypassed assignment ownership"
        refusal = capsys.readouterr().err
        named = "PID " + str(os.getpid()) if holder == "recorded-pid" else "an unrecorded PID"
        assert f"Colab assignment lock is held by {named}; no allocation attempted." in refusal
        assert "refused invalid/missing prerequisites" not in refusal
    assert _controller_call(["run", "--state", str(second), "--approve-cu", "20"]) == 0
    assert entered == [second]
    assert lock_path.read_bytes() == f"{os.getpid()}\n".encode()


def test_slow_diagnostics_poll_is_not_ready_then_run_completes_and_next_run_works(lab, monkeypatch):
    """#746: one readiness poll slower than its 10 s command bound means "not
    ready yet", bounded by the readiness deadline; it never fails the session."""
    root, state, _ = lab
    slow = _prepare_new(state, root / "slow-diagnostics-poll", extra=("--deadline-seconds", "60"))
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", "slow_diagnostics")
    assert _run_fake(slow) == 0
    manifest = json.loads((slow / "manifest.json").read_text())
    assert (root / "slow-diagnostics-done").exists() and manifest["diagnostic_poll_timeouts"] == 1
    assert manifest["workload_succeeded"] is True and manifest["released"] is True
    assert json.loads((root / "sessions.json").read_text()) == {}
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", "success")
    assert _run_fake(_prepare_new(state, root / "ordinary-after-slow-poll")) == 0


def test_stopping_runtime_ends_run_immediately(lab, monkeypatch):
    """A remote stage of "stopping" ends the readiness wait at once."""
    root, state, _ = lab
    run = _prepare_new(state, root / "stopping-run", extra=("--deadline-seconds", "60"))
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", "stopping_runtime")
    assert _run_fake(run) == 1
    assert _manifest(run)["failure_reason"] == "remote runtime is shutting down"
    # The early exit takes the same cleanup as "failed": the owned session is released.
    manifest = _manifest(run)
    assert manifest["phase"] == "released" and manifest["released"] is True
    assert json.loads((root / "sessions.json").read_text()) == {}
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", "success")
    assert _run_fake(_prepare_new(state, root / "ordinary-after-stopping")) == 0


def test_stopped_runtime_ends_run_immediately(lab, monkeypatch):
    """A remote stage of "stopped" ends the readiness wait at once."""
    root, state, _ = lab
    run = _prepare_new(state, root / "stopped-run", extra=("--deadline-seconds", "60"))
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", "stopped_runtime")
    assert _run_fake(run) == 1
    assert _manifest(run)["failure_reason"] == "remote runtime is shutting down"
    # The early exit takes the same cleanup as "failed": the owned session is released.
    manifest = _manifest(run)
    assert manifest["phase"] == "released" and manifest["released"] is True
    assert json.loads((root / "sessions.json").read_text()) == {}


def test_failed_runtime_ends_run_with_the_failure_message(lab, monkeypatch):
    """The pre-existing "failed" exit keeps its exact message."""
    root, state, _ = lab
    run = _prepare_new(state, root / "failed-run", extra=("--deadline-seconds", "60"))
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", "failed_runtime")
    assert _run_fake(run) == 1
    assert _manifest(run)["failure_reason"] == "remote runtime reported a failure"
    # The "failed" early exit releases the owned session.
    manifest = _manifest(run)
    assert manifest["phase"] == "released" and manifest["released"] is True
    assert json.loads((root / "sessions.json").read_text()) == {}


def test_transient_budget_poll_failure_keeps_session_then_run_completes_and_next_run_works(lab):
    """#746: one failed running CU poll (DNS blip) is not fatal while the last
    observation of the owned assignment is fresh; it is counted and the run ends normally."""
    root, state, _ = lab
    # usage call 0 is the initial budget, 1 follows allocation, 2 is the hold loop's first poll.
    (root / "fail-calls.json").write_text(json.dumps({"usage": [2]}))
    assert _run_fake(state, ("/bin/sleep", "0.2")) == 0
    manifest = _manifest(state)
    assert manifest["cu_poll_failures"] == 1 and "failure_reason" not in manifest
    assert manifest["final_cu_observation"]["status"] == "available"
    assert manifest["workload_succeeded"] is True and manifest["released"] is True
    assert (state / "transport-receipt.json").is_file()
    assert json.loads((root / "sessions.json").read_text()) == {}
    (root / "fail-calls.json").unlink()
    assert _run_fake(_prepare_new(state, root / "ordinary-after-budget-blip")) == 0


def test_budget_poll_failure_without_fresh_owned_observation_refuses_then_releases(lab):
    """#746 bound: a failed poll is tolerated only when the last observation
    includes the owned assignment and is younger than USAGE_STALE_SECONDS."""
    root, state, _ = lab
    run = _allocated_cleanup_run(lab)
    (root / "fail-calls.json").write_text(json.dumps({"usage": [2, 3]}))
    with controller.state_lock(state, recovery=False):
        run.budget()
        assert run.manifest["cu_poll_failures"] == 1
        run.manifest["cu_summary"]["last"]["time"] -= controller.USAGE_STALE_SECONDS
        with pytest.raises(controller.LabError, match="bounded tolerance"):
            run.budget()
    assert run.cleanup() is True
    assert json.loads((root / "sessions.json").read_text()) == {}


def test_failed_poll_right_after_allocation_cannot_bound_cap_and_fails_closed(lab):
    """The pre-allocation observation has no owned assignment, so its rate cannot
    bound work_expiry: a failed first post-allocation poll still ends the run."""
    root, state, _ = lab
    (root / "fail-calls.json").write_text(json.dumps({"usage": [1]}))
    assert _run_fake(state) == 1
    manifest = _manifest(state)
    assert manifest["failure_reason"] == "CU usage could not be observed within its bounded tolerance"
    assert manifest["released"] is True and not (state / "transport-receipt.json").exists()
    assert json.loads((root / "sessions.json").read_text()) == {}
    (root / "fail-calls.json").unlink()
    assert _run_fake(_prepare_new(state, root / "ordinary-after-unbounded-poll")) == 0


@pytest.mark.parametrize("failed", [{"stop": [0]}, {"sessions": [4, 5]}])
def test_transient_release_failure_is_retried_until_absence_then_next_run_works(lab, failed, monkeypatch):
    """#746: a failed stop or absence check during an outage is retried within
    the hard deadline instead of leaving the session billing unverified."""
    root, state, _ = lab
    # The retry pause is a delay, not the behavior under test; the run is
    # in-process, so a short pause exercises the same retry-until-absence loop.
    monkeypatch.setattr(controller, "RELEASE_RETRY_SECONDS", .2)
    # sessions calls 0-2 precede/prove allocation and transport, 3 is export
    # ownership, so 4 and 5 are the release's ownership and absence checks.
    (root / "fail-calls.json").write_text(json.dumps(failed))
    assert _run_fake(state) == 0
    manifest = _manifest(state)
    assert manifest["release_retries"] == len(next(iter(failed.values()))) and manifest["released"] is True
    assert "cleanup_complete" in [event["event"] for event in manifest["events"]]
    assert manifest["release_evidence"]["absent"] is True
    assert (state / "transport-receipt.json").is_file()
    assert json.loads((root / "sessions.json").read_text()) == {}
    (root / "fail-calls.json").unlink()
    assert _run_fake(_prepare_new(state, root / "ordinary-after-release-retry")) == 0


@pytest.mark.parametrize("lab", ["COLAB_CPU_TRANSPORT"], indirect=True)
def test_slow_export_cannot_consume_owned_vm_release_budget(lab, monkeypatch):
    root, state, _ = lab
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", "slow_export")
    run = controller.Run(state)
    run.manifest.update(allocation_attempted=True, endpoint="endpoint-owned")
    _seed_owned_assignment(run, root)
    run.expiry = time.time() + 6
    assert run.cleanup() is False, "an unavailable export cannot be reported as a complete cleanup"
    assert json.loads((root / "sessions.json").read_text()) == {}
    manifest = _manifest(state)
    assert manifest["released"] is True
    assert any(event["event"] == "artifact_export_unavailable" for event in manifest["events"])
    run.expiry = time.time() + 6
    assert run.cleanup() is True, "the next ordinary recovery must recognize the released session"


@pytest.mark.parametrize("lab", ["COLAB_CPU_TRANSPORT"], indirect=True)
def test_failed_stop_upload_still_attempts_download_and_stays_incomplete_then_next_run_works(lab, monkeypatch):
    """#740: a failed stop-marker upload cannot skip the download attempt, and a
    run whose archive is unavailable is never reported complete or certified."""
    root, state, _ = lab
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", "upload_fail")
    assert _run_fake(state) != 0
    manifest = _manifest(state)
    events = [event["event"] for event in manifest["events"]]
    assert "artifact_stop_signal_failed" in events and "cleanup_incomplete" in events
    downloads = [argv for kind, argv in _events(root)
                 if kind == "colab" and "download" in argv and argv[-1].endswith("colab-artifacts.tgz")]
    assert downloads, "the archive download must still be attempted after a failed stop upload"
    assert manifest["released"] is True and not (state / "transport-receipt.json").exists()
    assert json.loads((root / "sessions.json").read_text()) == {}
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", "success")
    assert _run_fake(_prepare_new(state, root / "ordinary-after-failed-upload")) == 0


@pytest.mark.parametrize("lab", ["COLAB_CPU_TRANSPORT"], indirect=True)
def test_slow_stop_upload_still_exports_artifacts_and_issues_cpu_receipt_then_next_run_works(lab, monkeypatch):
    """#740: a stop-marker upload slower than the former fixed 5 s cap uses the
    bounded export window; the archive is still downloaded and the run certified."""
    root, base, _ = lab
    state = _prepare_new(base, root / "slow-upload-run", extra=("--deadline-seconds", "60"))
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", "slow_upload")
    assert _run_fake(state) == 0
    manifest = _manifest(state)
    events = [event["event"] for event in manifest["events"]]
    assert "artifact_export_unavailable" not in events and "cleanup_complete" in events
    assert (state / "colab-artifacts.tgz").is_file() and (state / "transport-receipt.json").is_file()
    assert manifest["released"] is True and json.loads((root / "sessions.json").read_text()) == {}
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", "success")
    assert _run_fake(_prepare_new(state, root / "ordinary-after-slow-upload")) == 0


def test_cli_capture_keeps_stdout_separate_from_bounded_noisy_stderr_and_allows_next_command(lab):
    _, state, _ = lab
    run = controller.Run(state)
    result = run.command([sys.executable, "-c",
                          "import os; os.write(1,b'{\"identity\":\"owned\"}'); os.write(2,b'E'*262144)"],
                         seconds=3)
    assert result.stdout == '{"identity":"owned"}'
    assert result.stderr == "E" * (64 * 1024)
    assert run.manifest["controller_capture"]["stderr_truncated"] is True
    assert run.manifest["controller_capture"]["stdout_truncated"] is False
    assert sorted(path.stat().st_size for path in state.glob("command-work-*.log")) == [20, 64 * 1024]
    assert run.command([sys.executable, "-c", "print('next ordinary command')"], seconds=3).stdout == \
        "next ordinary command\n"
    # A truncated stdout can never establish a partial structured identity.
    program = "import os; os.write(1,b'[colab] No active sessions found on server.\\n'+b' '*262144)"
    with pytest.raises(controller.LabError, match="partial identity"):
        run.command([sys.executable, "-c", program], seconds=3, allow_failure=True)
    assert run.manifest["controller_capture"]["stdout_truncated"] is True
    assert all(path.stat().st_size <= 64 * 1024 for path in state.glob("command-work-*.log"))
    assert run.command([sys.executable, "-c", "print('ordinary')"], seconds=3).stdout == "ordinary\n"


def test_spawned_noisy_streams_are_capped_drained_and_followed_by_an_ordinary_child(lab):
    _, state, _ = lab
    run = controller.Run(state)
    child = run.spawn([sys.executable, "-c",
                       "import os; os.write(1,b'O'*262144); os.write(2,b'E'*262144)"], "noisy")
    capture = run.captures[child]
    try:
        assert child.wait(timeout=3) == 0
    finally:
        run.terminate(child)
    assert not capture.thread.is_alive()
    assert (state / "noisy.stdout.log").read_bytes() == b"O" * (64 * 1024)
    assert (state / "noisy.stderr.log").read_bytes() == b"E" * (64 * 1024)
    assert capture.output == {"stdout": bytearray(), "stderr": bytearray()}
    normal = run.spawn([sys.executable, "-c", "print('ordinary child')"], "ordinary")
    try:
        assert normal.wait(timeout=3) == 0
    finally:
        run.terminate(normal)
    assert (state / "ordinary.stdout.log").read_text() == "ordinary child\n"


def _assert_process_not_live(pid: int) -> None:
    deadline = time.monotonic() + .5
    while time.monotonic() < deadline:
        try:
            status = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()[0]
        except FileNotFoundError:
            return
        if status == "Z":
            return  # An orphan may await init reaping; it no longer runs/holds pipes.
        time.sleep(.01)
    pytest.fail("owned process remained live after bounded group termination")


def test_closed_child_pipes_overflow_after_scheduler_pause_is_capped_then_next_command_works(lab, monkeypatch):
    """A scheduler pause past the drain grace must still cap captured output
    at the limit (reading only one overflow byte), flag the truncation and
    leave the controller able to run the next command."""
    _, state, _ = lab
    run = controller.Run(state)
    stdout = "complete | ordinary α\n".encode()
    child = subprocess.Popen([sys.executable, "-c", f"import os; os.write(1, {stdout!r})"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    assert child.wait(timeout=3) == 0  # No descendants or live writer remain.
    selector_factory = controller.selectors.DefaultSelector
    clock = controller.time
    offset = 0.0

    class PauseAfterReady:
        def __init__(self):
            self.selector = selector_factory()
            self.paused = False

        def __enter__(self):
            self.selector.__enter__()
            return self

        def __exit__(self, *args):
            return self.selector.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self.selector, name)

        def select(self, timeout):
            nonlocal offset
            events = self.selector.select(timeout)
            if events and not self.paused:
                self.paused = True
                offset += controller.PIPE_DRAIN_GRACE_SECONDS + .01
            return events

    monkeypatch.setattr(controller, "CAPTURE_LIMIT_BYTES", 16)
    read = os.read
    stdout_fd = child.stdout.fileno()
    bytes_read = 0

    def partial_first_read(fd, limit):
        nonlocal bytes_read
        if fd == stdout_fd and bytes_read == 0:
            limit = min(limit, 8)
        data = read(fd, limit)
        if fd == stdout_fd:
            bytes_read += len(data)
        return data

    reserved = run.output_budget.reserve("work")
    try:
        with monkeypatch.context() as patch:
            patch.setattr(controller.os, "read", partial_first_read)
            patch.setattr(controller, "time", SimpleNamespace(monotonic=lambda: clock.monotonic() + offset))
            patch.setattr(controller.selectors, "DefaultSelector", PauseAfterReady)
            capture = run.capture(child, {name: state / f"paused.{name}.log" for name in ("stdout", "stderr")},
                                  "work", reserved, retain=True)
            capture.finish()
    finally:
        run.terminate(child)
    assert offset > controller.PIPE_DRAIN_GRACE_SECONDS
    assert bytes(capture.output["stdout"]) == stdout[:16]
    assert capture.truncated == {"stdout": True, "stderr": False}
    assert capture.held_pipes is True and capture.log_failed is False
    assert (state / "paused.stdout.log").read_bytes() == stdout[:16]
    assert bytes_read == 17, "final probing must read only the cap plus one overflow byte"
    assert run.command([sys.executable, "-c", "print('ordinary')"], seconds=3).stdout == "ordinary\n"


def test_late_scheduled_drain_keeps_complete_identity_output_then_next_command_works(lab, monkeypatch):
    """#755: on a loaded CI runner the drain thread started late, and finish()
    gave it only 0.1 s after forcing stop, failing a pre-allocation command with
    "owned output drain did not stop within its bounded grace"."""
    _, state, _ = lab
    run = controller.Run(state)
    drain = controller.ProcessCapture.drain

    def late_drain(self):
        time.sleep(.6)  # Thread scheduled well past the former 0.4 s total wait.
        drain(self)

    with monkeypatch.context() as patch:
        patch.setattr(controller.ProcessCapture, "drain", late_drain)
        started = time.monotonic()
        # An identity-shaped command: truncated stdout would itself be refused.
        result = run.command([sys.executable, "-c", "print('Version: 0.8.0')"], seconds=3)
    assert result.stdout == "Version: 0.8.0\n"
    assert time.monotonic() - started < controller.PIPE_DRAIN_GRACE_SECONDS + 2 * controller.PIPE_DRAIN_SCHEDULING_SECONDS
    assert run.command([sys.executable, "-c", "print('ordinary')"], seconds=3).stdout == "ordinary\n"


def test_root_exit_with_descendant_held_pipes_is_bounded_and_next_command_works(lab):
    root, state, _ = lab
    run = controller.Run(state)
    descendant_pid = root / "held-pipe-pid"
    worker = ("import os,signal,time; from pathlib import Path; "
              "signal.signal(signal.SIGTERM,signal.SIG_IGN); "
              f"Path({str(descendant_pid)!r}).write_text(str(os.getpid())); time.sleep(30)")
    program = (
        "import subprocess,sys,time; from pathlib import Path\n"
        f"subprocess.Popen([sys.executable,'-c',{worker!r}])\n"
        "until=time.monotonic()+1\n"
        f"while not Path({str(descendant_pid)!r}).exists() and time.monotonic()<until: time.sleep(.01)\n"
        "print('root finished',flush=True)\n"
    )
    started = time.monotonic()
    try:
        with pytest.raises(controller.LabError, match="partial identity"):
            run.command([sys.executable, "-c", program], seconds=3)
        assert any(path.read_text() == "root finished\n" for path in state.glob("command-work-*.stdout.log"))
        assert run.manifest["controller_capture"]["descendant_pipes_incomplete"] is True
        assert time.monotonic() - started < 2
        assert descendant_pid.exists()
        _assert_process_not_live(int(descendant_pid.read_text()))
        assert run.command([sys.executable, "-c", "print('ordinary')"], seconds=3).stdout == "ordinary\n"
    finally:
        if descendant_pid.exists():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(descendant_pid.read_text()), signal.SIGKILL)


def test_cli_timeout_reaps_an_uncooperative_root_and_allows_next_command(lab):
    root, state, _ = lab
    run = controller.Run(state)
    pid_file = root / "timeout-pid"
    program = ("import os,signal,time; from pathlib import Path; "
               "signal.signal(signal.SIGTERM,signal.SIG_IGN); "
               f"Path({str(pid_file)!r}).write_text(str(os.getpid())); time.sleep(30)")
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        run.command([sys.executable, "-c", program], seconds=.5)
    assert time.monotonic() - started < 4
    assert pid_file.exists()
    _assert_process_not_live(int(pid_file.read_text()))
    assert run.command([sys.executable, "-c", "print('ordinary')"], seconds=3).stdout == "ordinary\n"


@pytest.mark.parametrize("invalid", [float("nan"), 0, "1"])
def test_invalid_cli_timeout_is_refused_before_launch(lab, invalid):
    root, state, _ = lab
    marker = root / "invalid-timeout-executed"
    run = controller.Run(state)
    with pytest.raises(controller.LabError, match="timeout must be finite and positive"):
        run.command([sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).touch()"],
                    seconds=invalid)
    assert not marker.exists()
    assert not list(state.glob("command-*.log"))


def test_capture_write_allowance_persists_across_controller_recovery(lab, monkeypatch):
    _, state, _ = lab
    monkeypatch.setitem(controller.CAPTURE_POOLS, "work", 256 * 1024)
    run = controller.Run(state)
    program = "import os; os.write(1,b'O'*65536); os.write(2,b'E'*65536)"
    for _ in range(2):
        result = run.command([sys.executable, "-c", program], seconds=3)
        assert result.stdout == "O" * 65536
        assert result.stderr == "E" * 65536
    assert sum(path.stat().st_size for path in state.glob("command-work-*.log")) == 256 * 1024
    recovered = controller.Run(state)
    with pytest.raises(controller.LabError, match="work output allowance exhausted"):
        recovered.command([sys.executable, "-c", "raise AssertionError('must not execute')"], seconds=3)
    assert json.loads((state / "capture-budget.json").read_text())["used"]["work"] == 256 * 1024
    assert recovered.command([sys.executable, "-c", "print('cleanup still works')"],
                             cleanup=True, seconds=3).stdout == "cleanup still works\n"


@pytest.mark.parametrize("budget,scenario", [("exhausted", "success"), ("corrupt", "noisy_stop")])
def test_output_limits_never_prevent_owned_release_and_a_fresh_ordinary_operation(lab, monkeypatch,
                                                                                 budget, scenario):
    root, state, _ = lab
    ledger = {"schema": 1, "used": {"work": 4 * 1024 * 1024,
                                    "export": 256 * 1024, "release": 512 * 1024}}
    (state / "capture-budget.json").write_text(json.dumps(ledger) if budget == "exhausted" else "[]")
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", scenario)
    run = controller.Run(state)
    run.manifest.update(allocation_attempted=True, endpoint="endpoint-owned")
    _seed_owned_assignment(run, root)
    remote = root / "remote"
    remote.mkdir()
    (remote / "colab-artifacts.tgz").write_bytes(b"private-fake-diagnostics")
    with pytest.raises(controller.LabError, match="work output allowance exhausted"):
        run.command([sys.executable, "-c", "raise AssertionError('must not execute')"], seconds=3)
    run.expiry = time.time() + 6
    assert run.cleanup() is True
    assert json.loads((root / "sessions.json").read_text()) == {}
    manifest = _manifest(state)
    assert manifest["released"] is True
    assert manifest["controller_capture"]["stdout_truncated"] is (scenario == "noisy_stop")
    events = _events(root)
    stops = [args for kind, args in events if kind == "colab" and args[2] == "stop"]
    assert len(stops) == 1 and stops[0][-1] == run.manifest["session"]
    assert not list(state.glob("command-*.log")), "exhausted capture must not create unbounded cleanup logs"
    fresh = root / "next-private-run"
    _prepare_new(state, fresh)
    ordinary = controller.Run(fresh)
    assert ordinary.command([sys.executable, "-c", "print('ordinary after release')"],
                            seconds=3).stdout == "ordinary after release\n"


def test_prepared_dirty_source_change_refuses_before_allocation_then_ordinary_cpu_run(lab, monkeypatch):
    root, base, _ = lab
    sources = Path(_manifest(base)["origin"]["source_root"])
    state = _prepare_new(base, root / "bound-source-run")
    changed = sources / "src/mainframe_rag/serve/colab_profiles.py"
    original = changed.read_bytes()
    changed.write_text("changed source at the same HEAD\n")
    assert _run_fake(state) == 2
    assert _events(root) == [], "source drift reached a tool or allocated a runtime"
    assert _manifest(state)["allocation_attempted"] is False
    changed.write_bytes(original)
    assert _run_fake(state) == 0
    assert (state / "transport-receipt.json").is_file()
    assert json.loads((root / "sessions.json").read_text()) == {}


@pytest.mark.parametrize("changed", ["head", "profile", "tool"])
def test_prepared_candidate_and_execution_identity_drift_refuses_before_allocation(lab, changed):
    root, state, _ = lab
    manifest = _manifest(state)
    if changed == "head":
        manifest["prepared_identity"]["candidate"]["development_sha"] = "0" * 40
    elif changed == "profile":
        manifest["profile"]["dense_dim"] = 4096
    else:
        with Path(manifest["tools"]["colab"]).open("a") as stream:
            stream.write("\n# changed executable at the same path\n")
    (state / "manifest.json").write_text(json.dumps(manifest))
    assert _run_fake(state) == 2
    assert _events(root) == []
    assert _manifest(state)["allocation_attempted"] is False


def test_successful_cpu_receipt_is_created_only_after_exact_release_absence(lab):
    root, state, _ = lab
    assert _run_fake(state) == 0
    receipt = json.loads((state / "transport-receipt.json").read_text())
    manifest = _manifest(state)
    assert receipt["kind"] == "colab-cpu-transport"
    assert receipt["released"] is True and receipt["workload_succeeded"] is True
    assert receipt["cpu_profile"]["name"] == "COLAB_CPU_TRANSPORT"
    assert receipt["cpu_profile"]["accelerator"] is None and receipt["cpu_profile"]["servers"] == []
    assert receipt["candidate"] == manifest["prepared_identity"]["candidate"]
    assert receipt["transport"]["gateway_image"] == IMAGE
    assert receipt["transport"]["cli_version"] == "0.8.0"
    assert receipt["transport"]["network_name"] == "local-litellm-gateway-net"
    assert receipt["transport"]["gateway_name"] == "local-litellm-gateway"
    assert receipt["transport"]["reasoning_url"] == f"http://127.0.0.2:{manifest['config']['reasoning_port']}/v1"
    assert receipt["transport"]["embedding_url"] == f"http://127.0.0.2:{manifest['config']['embedding_port']}/v1"
    assert "network_id" not in receipt["transport"]
    assert receipt["transport"]["bridge"] == "127.0.0.2"
    assert receipt["transport"]["forwards"] == [
        {"bind": address, "local_port": manifest["config"][local],
         "remote_host": "127.0.0.1", "remote_port": remote}
        for local, remote in (("reasoning_port", 8000), ("embedding_port", 8001))
        for address in ("127.0.0.1", "127.0.0.2")
    ]
    proof = receipt["release_evidence"]
    assert proof["absent"] is True and proof["session"] == manifest["session"]
    assert proof["endpoint"] == receipt["endpoint"] == "endpoint-owned"
    assert 0 < proof["observed_at"] <= receipt["completed_at"] <= time.time()
    calls = [argv for kind, argv in _events(root) if kind == "colab"]
    stopped = next(index for index, argv in enumerate(calls) if argv[2] == "stop")
    assert calls[stopped][-1] == receipt["session"]
    assert any(argv[2] == "sessions" for argv in calls[stopped + 1:])
    assert "--gpu" not in next(argv for argv in calls if argv[2] == "new")
    assert json.loads((root / "sessions.json").read_text()) == {}


def test_previous_pinned_cli_is_refused_before_allocation(lab, monkeypatch):
    root, state, _ = lab
    monkeypatch.setenv("FAKE_COLAB_VERSION", "0.7.4")
    assert _run_fake(state) != 0
    assert not any(kind == "colab" and argv[2] == "new" for kind, argv in _events(root))
    assert _manifest(state)["allocation_attempted"] is False


def test_new_bounds_cli_assignment_retries_inside_the_controller_timeout(lab, monkeypatch):
    """CLI 0.8.0 retries a 503 assign; the whole loop must end before the
    controller kills `new` with the allocation outcome unknown (#1358)."""
    root, state, _ = lab
    # Ambient values cannot widen the bounded loop.
    monkeypatch.setenv("COLAB_CLI_REQUEST_TIMEOUT", "900")
    monkeypatch.setenv("COLAB_CLI_ASSIGN_RETRIES", "9")
    monkeypatch.setenv("COLAB_CLI_RETRY_BACKOFF", "60")
    assert _run_fake(state) == 0
    received = [json.loads(line) for line in (root / "new-env.jsonl").read_text().splitlines()]
    assert received == [["150", "2", "10"]]
    assert controller.NEW_COMMAND_SECONDS == 180
    # 2026-11-22 G4 pattern: each POST answered 503 after about 31 s, each GET
    # took under 1 s. CLI 0.8.0: GET assign, then per attempt POST, and before
    # each retry a backoff of 10 * 2**attempt seconds and a reconciling GET.
    retries, backoff, post, get = 2, 10, 31, 1
    observed_pattern = get + (retries + 1) * post + sum(backoff * 2 ** n + get for n in range(retries))
    assert observed_pattern < controller.NEW_COMMAND_SECONDS - 30
    assert 120 < float(received[0][0]) < controller.NEW_COMMAND_SECONDS


def test_only_new_receives_the_assignment_retry_environment(lab, monkeypatch):
    _, state, _ = lab
    run = controller.Run(state)
    seen = {}
    monkeypatch.setattr(run, "command", lambda argv, **kwargs: seen.setdefault(argv[5], kwargs))
    for command in ("version", "sessions", "usage", "stop", "upload", "download", "exec", "new"):
        run.colab(command, "-s", "rag-" + "0" * 16)
    assert all("env" not in seen[command] for command in seen if command != "new")
    environment = seen["new"]["env"]
    assert {key: environment[key] for key in controller.COLAB_NEW_ENVIRONMENT} == {
        "COLAB_CLI_REQUEST_TIMEOUT": "150", "COLAB_CLI_ASSIGN_RETRIES": "2", "COLAB_CLI_RETRY_BACKOFF": "10"}
    assert environment["PATH"] == os.environ["PATH"]


def test_explicit_private_docker_gateway_is_frozen_and_checked_before_allocation(lab, monkeypatch):
    root, base, _ = lab
    address = "172.20.5.6"
    state = _prepare_new(base, root / "explicit-route", extra=("--docker-gateway", address))
    prepared = _manifest(state)
    assert prepared["config"]["docker_gateway"] == address
    monkeypatch.setenv("COLAB_DOCKER_GATEWAY", "10.99.99.99")
    checked = []

    def unavailable(self, host, port):
        checked.append((host, port))
        if host == address:
            raise controller.LabError("original fixture private listener is unavailable")

    monkeypatch.setattr(controller.Run, "free_port", unavailable)
    assert _run_fake(state) != 0
    assert checked == [("127.0.0.1", prepared["config"]["reasoning_port"]),
                       (address, prepared["config"]["reasoning_port"])]
    assert not any(kind == "docker" and argv[:3] == ["network", "inspect", "bridge"]
                   for kind, argv in _events(root))
    assert not any(kind == "colab" and argv[2] == "new" for kind, argv in _events(root))
    failed = _manifest(state)
    assert failed["allocation_attempted"] is False and failed["endpoint"] is None
    assert not (state / "transport-receipt.json").exists()


@pytest.mark.parametrize("address", ["0.0.0.0", "127.0.0.1", "169.254.1.2", "100.64.0.1", "8.8.8.8",
                                     "host.docker.internal",
                                     "10.0.0.1\n", "010.0.0.1"])
def test_non_private_or_non_numeric_docker_gateway_refuses_preparation(lab, address):
    root, base, _ = lab
    state = root / "rejected-route"
    argv, source = _prepare_arguments(base, state, extra=("--docker-gateway", address))
    assert _controller_call(argv, source_root=source) == 2
    assert not state.exists()
    assert _events(root) == []


def test_cpu_transport_survives_delayed_listener_inside_run_deadline_then_next_run_works(lab, monkeypatch):
    root, state, command = lab
    manifest = _manifest(state)
    assert manifest["profile"]["deadline_seconds"] == 30
    # The public controller has a 20-second work window. Its boundary doubles
    # must not disappear at 12 seconds while that valid work is still ongoing.
    with monkeypatch.context() as delayed:
        delayed.setenv("FAKE_SSH_START_SECONDS", str(12.5 * TEST_TIME_SCALE))
        result = _run_direct(command, state, "/bin/true", timeout=24)
    assert result.returncode == 0, result.stdout + result.stderr
    receipt = json.loads((state / "transport-receipt.json").read_text())
    assert receipt["released"] is True and receipt["workload_succeeded"] is True
    assert receipt["release_evidence"]["session"] == manifest["session"]
    assert receipt["release_evidence"]["endpoint"] == "endpoint-owned"
    assert receipt["release_evidence"]["absent"] is True
    assert json.loads((root / "sessions.json").read_text()) == {}
    assert json.loads((root / "gateway-networks.json").read_text()) == {}

    following = _prepare_new(state, root / "ordinary-after-delayed-listener")
    assert _run_fake(following) == 0
    next_receipt = json.loads((following / "transport-receipt.json").read_text())
    assert next_receipt["released"] is True and next_receipt["workload_succeeded"] is True
    assert next_receipt["release_evidence"]["absent"] is True
    assert json.loads((root / "sessions.json").read_text()) == {}
    assert json.loads((root / "gateway-networks.json").read_text()) == {}


def test_sandbox_hold_hands_off_without_snapshot_interpreter_then_releases_and_next_run_works(lab):
    """#742: the hold workload keeps the session until its margin, then ends a
    completed run; sandbox.env carries routing/ownership, not the snapshot interpreter."""
    root, base, _ = lab
    state = _prepare_hold(base, root / "sandbox-hold")
    assert _run_fake(state, ("scripts/colab_hold.py",)) == 0
    manifest = _manifest(state)
    assert manifest["workload_succeeded"] is True and manifest["released"] is True
    sandbox = (state / "sandbox.env").read_text().splitlines()
    names = {line.split("=", 1)[0].removeprefix("export ") for line in sandbox}
    assert {"GATEWAY_RUN_OWNER", "GATEWAY_REASONING_URL", "GATEWAY_EMBED_URL", "PG_NET"} <= names
    assert not names & {"PY", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE"}
    handoff = {line.split("=", 1)[0].removeprefix("export ") for line in (state / "handoff.env").read_text().splitlines()}
    assert names == handoff - {"PY", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE"}
    assert "Sandbox models are up" in (state / "workload.stdout.log").read_text()
    assert json.loads((root / "sessions.json").read_text()) == {}
    assert _run_fake(_prepare_new(state, root / "ordinary-after-sandbox")) == 0

@pytest.mark.parametrize("failure", ["workload", "download_fail", "stop_fail"])
def test_failed_cpu_run_has_no_receipt_and_recovery_allows_a_fresh_normal_run(lab, monkeypatch, failure):
    root, state, _ = lab
    if failure == "stop_fail":  # retried until the run deadline (#746)
        state = _prepare_short_deadline(state, root / "short-deadline-run")
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", "success" if failure == "workload" else failure)
    assert _run_fake(state, ("/bin/false",) if failure == "workload" else ("/bin/true",)) != 0
    assert not (state / "transport-receipt.json").exists()
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", "success")
    assert _controller_call(["stop", "--state", str(state)]) == 0
    assert not (state / "transport-receipt.json").exists(), "recovery cannot certify a failed rehearsal"
    _next_run_works(state, root, "ordinary-cpu-after-recovery")
    assert json.loads((root / "sessions.json").read_text()) == {}


@pytest.mark.parametrize("lock", [None, "vllm>=0.28.0\n", "vllm==0.28.0\n",
                                  _reference_lock().replace("vllm==0.28.0", "vllm==0.27.0")])
def test_gpu_lock_must_validate_before_allocation_and_valid_prerequisites_allow_next_run(lab, lock):
    root, cpu, _ = lab
    assert _run_fake(cpu) == 0
    (root / "events.jsonl").write_text("")
    inference = root / "gpu-inference.lock"
    extra = ["--transport-receipt", str(cpu / "transport-receipt.json")]
    if lock is not None:
        inference.write_text(lock)
        extra += ["--inference-lock", str(inference)]
    invalid = _prepare_new(cpu, root / "invalid-gpu-lock", profile="COLAB_G4_BF16", extra=extra)
    assert _run_fake(invalid) != 0
    assert not any(kind == "colab" and argv[2] == "new" for kind, argv in _events(root))
    assert _manifest(invalid)["allocation_attempted"] is False
    if lock is None:
        inference.write_text(_reference_lock())
        valid = _prepare_new(cpu, root / "ordinary-gpu-lock", profile="COLAB_G4_BF16",
                             extra=extra + ["--inference-lock", str(inference)])
        assert _run_fake(valid) == 0
        news = [argv for kind, argv in _events(root) if kind == "colab" and argv[2] == "new"]
        assert len(news) == 1 and news[0][-2:] == ["--gpu", "G4"]
        assert json.loads((root / "sessions.json").read_text()) == {}
        assert not (valid / "transport-receipt.json").exists()
        cpu_manifest = _manifest(cpu)
        gpu_manifest = _manifest(valid)
        assert cpu_manifest["gateway_network"]["network_id"] != gpu_manifest["gateway_network"]["network_id"]
        assert cpu_manifest["transport"] == gpu_manifest["transport"]


@pytest.mark.parametrize("changed", ["released", "candidate", "cli", "network",
                                     "absence", "session", "future"])
def test_gpu_rejects_incompatible_or_unsuccessful_cpu_receipt_before_allocation(lab, changed):
    root, cpu, _ = lab
    assert _run_fake(cpu) == 0
    (root / "events.jsonl").write_text("")
    receipt = json.loads((cpu / "transport-receipt.json").read_text())
    if changed == "released":
        receipt["released"] = False
    elif changed == "candidate":
        receipt["candidate"]["source_sha256"] = "0" * 64
    elif changed in ("cli", "network"):
        field = {"cli": "cli_version", "network": "network_name"}[changed]
        # A receipt proved with the previous pinned CLI cannot admit a GPU run.
        receipt["transport"][field] = "0.7.4" if changed == "cli" else "different identity"
    elif changed == "absence":
        del receipt["release_evidence"]
    elif changed == "session":
        receipt["release_evidence"]["session"] = "rag-" + "a" * 16
    else:
        receipt["release_evidence"]["observed_at"] = time.time() + 3600
    supplied = root / "incompatible-receipt.json"
    supplied.write_text(json.dumps(receipt))
    inference = root / "receipt-inference.lock"
    inference.write_text(_reference_lock())
    invalid = _prepare_new(cpu, root / "invalid-receipt-gpu", profile="COLAB_G4_BF16",
                           extra=["--transport-receipt", str(supplied), "--inference-lock", str(inference)])
    assert _run_fake(invalid) != 0
    assert not any(kind == "colab" and argv[2] == "new" for kind, argv in _events(root))
    assert _manifest(invalid)["allocation_attempted"] is False


@pytest.mark.parametrize("changed", ["lock_input", "receipt_snapshot"])
@pytest.mark.parametrize("lab", ["COLAB_G4_BF16"], indirect=True)
def test_gpu_prerequisite_byte_drift_after_prepare_refuses_before_allocation(lab, changed):
    root, state, _ = lab
    manifest = _manifest(state)
    target = {"lock_input": Path(manifest["config"]["inference_lock"]),
              "receipt_snapshot": state / "cpu-transport-receipt.input.json"}[changed]
    with target.open("a") as stream:
        stream.write("\n")
    assert _run_fake(state) == 2
    assert _events(root) == []
    assert _manifest(state)["allocation_attempted"] is False


def test_sensitive_capture_keeps_bounded_memory_without_disk_then_ordinary_capture_works(lab):
    _, state, _ = lab
    run = controller.Run(state)
    program = ("import os; os.write(1,b'ORIGINAL-FAKE-SECRET-STDOUT'); "
               "os.write(2,b'ORIGINAL-FAKE-SECRET-STDERR'+b'X'*262144)")
    result = run.command([sys.executable, "-c", program], seconds=3, sensitive=True)
    assert result.stdout == "ORIGINAL-FAKE-SECRET-STDOUT"
    assert result.stderr.startswith("ORIGINAL-FAKE-SECRET-STDERR")
    assert len(result.stderr) == 64 * 1024
    assert not list(state.glob("command-*.log"))
    assert json.loads((state / "capture-budget.json").read_text())["used"]["work"] == 0
    assert run.command([sys.executable, "-c", "print('ordinary after secret read')"],
                       seconds=3).stdout == "ordinary after secret read\n"
    for path in state.iterdir():
        if path.is_file():
            assert b"ORIGINAL-FAKE-SECRET" not in path.read_bytes()
    assert any(path.read_text() == "ordinary after secret read\n" for path in state.glob("*.stdout.log"))


def test_native_settings_use_proven_qdrant_and_gateway_generated_legs_despite_case_aliases(storage_lab, monkeypatch):
    _, run, _ = storage_lab
    run.persistent_qdrant()
    proven_url = f"http://127.0.0.1:{run.config['qdrant_port']}"
    assert run.manifest["persistent_qdrant"]["url"] == proven_url
    with monkeypatch.context() as ambient:
        ambient.setenv("QDRANT_URL", "http://unapproved-original-target.invalid:6333")
        # These aliases are introduced after preparation. Setting an uppercase
        # URL alone cannot constrain native case-insensitive Settings.
        ambient.setenv("qdrant_url", "http://unapproved-later-target.invalid:6333")
        ambient.setenv("embed_base_url", "http://unapproved-embedding.invalid/v1")
        ambient.setenv("llm_base_url", "http://unapproved-reasoning.invalid/v1")
        ambient.setenv("llm_model_reasoning", "unapproved-reasoning-model")
        ambient.setenv("embed_api_key", "sk-original-unapproved-embedding")
        ambient.setenv("llm_api_key", "sk-original-unapproved-reasoning")
        ambient.setenv("rerank_base_url", "http://unapproved-reranking.invalid/v1")
        ambient.setenv("rerank_model", "unapproved-reranking-model")
        ambient.setenv("rerank_api_key", "sk-original-unapproved-reranking")
        environment = run.environment("127.0.0.2")
    assert environment["QDRANT_URL"] == proven_url
    # The native child below re-resolves every leg under these case aliases; its
    # reported qdrant URL is the Settings-level proof, so no separate probe here.
    program = """
import json
from mainframe_rag.config import Settings
s=Settings(_env_file=None)
print(json.dumps({'qdrant':s.qdrant_url,'embedding':s.embed_base_url,'reasoning':s.llm_base_url,
                  'reasoning_model':s.llm_model_reasoning,
                  'embedding_key_owned':s.embed_api_key=='sk-original-embedding',
                  'reasoning_key_owned':s.llm_api_key=='sk-original-reasoning',
                  'reranking':s.rerank_base_url,'reranking_model':s.rerank_model,
                  'reranking_key_owned':s.rerank_api_key=='sk-original-reranking'}))
"""
    # The owner's generated gateway file exports these canonical names before
    # the native consumer starts. Original fake leg values preserve that shell
    # boundary without rendering or starting a gateway and without real keys.
    leg_exports = """
export LLM_BASE_URL=http://localhost:40127/v1 LLM_MODEL_REASONING="$3" LLM_API_KEY=sk-original-reasoning
export EMBED_BASE_URL=http://localhost:40127/v1 EMBED_API_KEY=sk-original-embedding
export RERANK_BASE_URL=http://localhost:40127/v1 RERANK_MODEL=original-reranking-model RERANK_API_KEY=sk-original-reranking
exec "$1" -c "$2"
"""
    child = subprocess.run(["sh", "-c", leg_exports, "original-routing-child",
                            run.manifest["execution"]["interpreter"], program, run.profile["servers"][0]["model_id"]],
                           env=environment, cwd=run.execution_root,
                           capture_output=True, text=True, timeout=5, check=False)
    assert child.returncode == 0, child.stdout + child.stderr
    actual = json.loads(child.stdout)
    assert actual == {
        "qdrant": proven_url, "embedding": "http://localhost:40127/v1", "reasoning": "http://localhost:40127/v1",
        "reasoning_model": run.profile["servers"][0]["model_id"],
        "embedding_key_owned": True, "reasoning_key_owned": True,
        "reranking": "http://localhost:40127/v1", "reranking_model": "original-reranking-model",
        "reranking_key_owned": True,
    }


def test_handoff_canonicalizes_new_aliases_in_a_different_shell_and_preserves_native_representation(
        storage_lab, monkeypatch):
    _, run, _ = storage_lab
    run.persistent_qdrant()
    monkeypatch.delenv("context_llm_model", raising=False)
    monkeypatch.delenv("dense_query_prefix", raising=False)
    run.environment("127.0.0.2")
    handoff = run.state / "handoff.env"
    assert handoff.is_file()
    expected = json.loads((run.state / "production-expected.json").read_text())["expected"]
    second_shell = dict(os.environ)
    second_shell.update(context_llm_model="unapproved-later-context-model",
                        dense_query_prefix="Unapproved later prefix | α\n",
                        ORIGINAL_UNRELATED_KEEP="Original | α\n$(printf literal-value)")
    program = """
import json,os
from mainframe_rag.config import Settings
from mainframe_rag.ingest.completion import representation_fingerprint
from mainframe_rag.ingest.rules_version import extraction_rules_version
from mainframe_rag.serve.colab_production import native_query_inputs
s=Settings(_env_file=None)
print(json.dumps({'prefix':s.dense_query_prefix,'context_model':s.context_llm_model,
                  'representation':representation_fingerprint(s,extraction_rules_version()),
                  'queries':list(native_query_inputs(s,'Compare CSA versus ECSA')),
                  'python':os.environ['PY'],'unrelated':os.environ['ORIGINAL_UNRELATED_KEEP']}))
"""
    child = subprocess.run(["sh", "-c", '. "$1"; exec "$PY" -c "$2"', "original-independent-shell",
                            str(handoff), program], env=second_shell, cwd=run.execution_root,
                           capture_output=True, text=True, timeout=5, check=False)
    assert child.returncode == 0, child.stdout + child.stderr
    actual = json.loads(child.stdout)
    assert actual == {
        "prefix": "Original: ", "context_model": None,
        "representation": expected["contract"]["representation_fingerprint"],
        "queries": ["Original: CSA", "Original: ECSA"], "python": run.manifest["execution"]["interpreter"],
        "unrelated": "Original | α\n$(printf literal-value)",
    }
    assert actual["python"] == sys.executable


def test_complete_production_admission_hands_exact_target_progress_and_native_settings_to_fresh_child(
        storage_lab, monkeypatch):
    root, run, _ = storage_lab
    sidecar = json.loads((run.state / "production-expected.json").read_text())
    target = {"namespace": "retained", "claim_uid": "claim-original", "pv_uid": "pv-original-uid",
              "storage_path": "/qdrant/storage", "logical_collection": "original_manuals"}
    assert sidecar["target"] == target
    progress_key = hashlib.sha256(json.dumps(
        {"target": target, "progress_binding": sidecar["progress_binding"]},
        sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    progress = str(Path(run.config["data_state"]) / f"ingest-{progress_key}.jsonl")
    # Settings is case-insensitive. Later aliases must not replace the prepared
    # prefix or restore optional values that were deliberately absent.
    with monkeypatch.context() as ambient:
        ambient.setenv("dense_query_prefix", "Unapproved changed prefix | α\n")
        ambient.setenv("context_llm_model", "unapproved-context-model")
        ambient.setenv("bm25_cache_dir", str(root / "unapproved-cache"))
        # Issue #737: only the prepared choice may force ingest, never ambient.
        ambient.setenv("LOCAL_INGEST_REINGEST", "1")
        ambient.setenv("local_ingest_reingest", "1")
        result = _production_cli(run.state)
    assert result.returncode == 0, result.stdout + result.stderr
    observed = json.loads((root / "snapshot-workload.json").read_text())
    production = observed["production"]
    assert observed["cwd"] == str(run.execution_root) and observed["python"] == sys.executable
    assert production == {
        "CORPUS_DIR": run.config["corpus"], "PRODUCTION_CORPUS_DIR": run.config["corpus"],
        "PRODUCTION_GOLDEN_PATH": run.config["golden"], "LOCAL_INGEST_PROGRESS": progress,
        "LOCAL_INGEST_REINGEST": "0",
        "LOCAL_STACK_DRYRUN": "0", "QDRANT_URL": f"http://127.0.0.1:{run.config['qdrant_port']}",
        "PYTHONPATH": str(run.execution_root / "src"),
        "GATEWAY_EMBED_MODEL": run.profile["servers"][1]["model_id"],
        "GATEWAY_EMBED_MODEL_REVISION": run.profile["servers"][1]["revision"],
        "collection": "original_manuals", "prefix": "Original: ", "context_model": None, "bm25_cache": None,
        "representation": sidecar["expected"]["contract"]["representation_fingerprint"],
    }
    manifest = json.loads((run.state / "manifest.json").read_text())
    assert manifest["production_progress"] == progress
    assert manifest["persistent_qdrant"]["claim_uid"] == "claim-original"
    assert manifest["persistent_qdrant"]["pv_uid"] == "pv-original-uid"
    assert manifest["workload_succeeded"] is True and manifest["released"] is True
    assert manifest["production"]["acceptance_certified"] is False
    assert not (run.state / "transport-receipt.json").exists()
    assert json.loads((root / "sessions.json").read_text()) == {}
    assert json.loads((root / "gateway-networks.json").read_text()) == {}
    next_state = _prepare_production_again(run, "ordinary-native-production-after-success")
    next_run = _production_cli(next_state)
    assert next_run.returncode == 0, next_run.stdout + next_run.stderr
    next_observed = json.loads((root / "snapshot-workload.json").read_text())
    assert next_observed["production"]["LOCAL_INGEST_PROGRESS"] == progress
    assert not (run.state / "sandbox.env").exists(), "the sandbox handoff never carries the frozen production contract"
    assert next_observed["production"]["LOCAL_INGEST_REINGEST"] == "0"
    assert json.loads((next_state / "manifest.json").read_text())["config"]["ingest_reingest"] is False
    # Issue #737: the explicit per-run choice is frozen and reaches the native stack.
    selected = _prepare_production_again(run, "explicit-reingest-resume", extra=("--ingest-reingest",))
    assert json.loads((selected / "manifest.json").read_text())["config"]["ingest_reingest"] is True
    resumed = _production_cli(selected)
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    resumed_observed = json.loads((root / "snapshot-workload.json").read_text())
    assert resumed_observed["production"]["LOCAL_INGEST_REINGEST"] == "1"
    assert resumed_observed["production"]["LOCAL_INGEST_PROGRESS"] == progress


@pytest.mark.parametrize("changed", ["source", "ledger", "runtime_software"])
def test_production_drift_and_wrappers_refuse_before_native_workload_then_next_native_run_succeeds(
        storage_lab, changed):
    root, run, _ = storage_lab
    target = original = None
    if changed == "source":
        target = Path(run.config["corpus"]) / "original books/manual a.pdf"
        original = target.read_bytes()
        target.write_bytes(bytes([original[0] ^ 1]) + original[1:])
    elif changed == "ledger":
        target = Path(run.config["data_state"]) / "retained-index-binding.json"
        original = target.read_bytes()
        with target.open("a") as stream:
            stream.write("\n")
    elif changed == "runtime_software":
        target = root / "original-runtime-observed.json"
        original = target.read_bytes()
        report = json.loads(original)
        report["software"]["tokenizers"] = "unapproved-fixture-version"
        test_colab_production._json(target, report)
    rejected = _production_cli(run.state)
    assert rejected.returncode == 1, rejected.stdout + rejected.stderr
    assert not (root / "snapshot-workload.json").exists(), "unadmitted native workload executed"
    manifest = json.loads((run.state / "manifest.json").read_text())
    assert manifest.get("workload_succeeded") is not True
    assert not (run.state / "transport-receipt.json").exists()
    allocated = [argv for kind, argv in _events(root) if kind == "colab" and argv[2] == "new"]
    if changed == "runtime_software":
        assert len(allocated) == 1
        assert manifest["released"] is True and manifest["release_evidence"]["absent"] is True
        assert json.loads((root / "sessions.json").read_text()) == {}
        stopped = [argv[-1] for kind, argv in _events(root) if kind == "colab" and argv[2] == "stop"]
        assert stopped == [manifest["session"]]
    else:
        assert allocated == [], "source/ledger/wrapper refusal allocated a paid runtime"
        assert manifest["allocation_attempted"] is False
    if target is not None:
        target.write_bytes(original)
    next_state = _prepare_production_again(run, "ordinary-native-production-after-refusal")
    ordinary = _production_cli(next_state)
    assert ordinary.returncode == 0, ordinary.stdout + ordinary.stderr
    assert json.loads((root / "snapshot-workload.json").read_text())["production"]["collection"] == "original_manuals"
    assert json.loads((root / "sessions.json").read_text()) == {}


def test_malformed_production_sidecar_cannot_block_exact_recovery_then_next_native_run_works(storage_lab, monkeypatch):
    root, run, _ = storage_lab
    # A persistent stop failure is retried until the run deadline (#746). The
    # failing run is prepared with an equally valid approval whose source-scan
    # ceiling (it must fit inside the deadline) is lowered, so that its deadline
    # can be the short one instead of the fixture's 30 s.
    approval = json.loads(Path(run.config["production_approval"]).read_text())
    approval["source_scan"]["deadline_seconds"] = 8
    short_approval = root / "short-scan-production-approval.json"
    test_colab_production._json(short_approval, approval)
    state = _prepare_production_again(run, "short-deadline-sidecar-run", approval=short_approval,
                                      extra=("--deadline-seconds", SHORT_PRODUCTION_DEADLINE_SECONDS))
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", "stop_fail")
    failed = _production_cli(state, timeout=60)
    assert failed.returncode == 1, failed.stdout + failed.stderr
    manifest = _manifest(state)
    assert manifest["workload_succeeded"] is True
    assert json.loads((root / "sessions.json").read_text()) == {manifest["session"]: "endpoint-owned"}
    (state / "production-expected.json").write_text("{original broken synthetic sidecar\n")
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", "success")
    recovered = _production_cli(state, stop=True)
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    assert json.loads((root / "sessions.json").read_text()) == {}
    stopped = [argv[-1] for kind, argv in _events(root) if kind == "colab" and argv[2] == "stop"]
    # Retried run attempts (the last may meet the deadline first) and the
    # recovery stop all target only the owned session.
    assert set(stopped) == {manifest["session"]} and len(stopped) >= 2
    assert json.loads((root / "gateway-networks.json").read_text()) == {}
    assert not (state / "transport-receipt.json").exists()
    next_state = _prepare_production_again(run, "ordinary-native-production-after-sidecar-recovery")
    ordinary = _production_cli(next_state)
    assert ordinary.returncode == 0, ordinary.stdout + ordinary.stderr
    assert json.loads((root / "snapshot-workload.json").read_text())["production"]["collection"] == "original_manuals"


def test_retained_storage_forwards_exact_proven_pod_without_logging_live_config(storage_lab):
    root, run, _ = storage_lab
    run.persistent_qdrant()
    proof = run.manifest["persistent_qdrant"]
    assert proof["pod_name"] == "qdrant-0" and proof["pod_uid"] == "pod-original"
    assert proof["container_name"] == "qdrant" and proof["container_id"] == "containerd://original"
    assert proof["claim_uid"] == "claim-original" and proof["pv_uid"] == "pv-original-uid"
    assert proof["storage_path"] == "/qdrant/storage" and proof["node_hostname"] == "actual-node-hostname"
    assert proof["url"] == f"http://127.0.0.1:{run.config['qdrant_port']}"
    calls = [argv[6:] for kind, argv in _events(root) if kind == "kubectl"]
    forwards = [argv for argv in calls if argv[0] == "port-forward"]
    assert forwards == [["port-forward", "--address", "127.0.0.1", "pod/qdrant-0",
                         f"{run.config['qdrant_port']}:6333"]]
    assert {tuple(argv) for argv in calls if argv[0] == "exec"} == {
        ("exec", "qdrant-0", "-c", "qdrant", "--", "cat", path)
        for path in ("/qdrant/config/initialize.sh", "/qdrant/config/config.yaml",
                     "/qdrant/config/production.yaml", "/qdrant/config/local.yaml")
    }
    assert calls[-1] == ["get", "pod", "qdrant-0", "-o", "json"]
    for path in run.state.iterdir():
        if path.is_file():
            assert b"ORIGINAL-FAKE-WRITER" not in path.read_bytes()
            assert b"ORIGINAL-FAKE-READER" not in path.read_bytes()
            assert b"ORIGINAL-FAKE-CONFIG-STDERR" not in path.read_bytes()
    assert run.command([sys.executable, "-c", "print('ordinary after storage proof')"],
                       seconds=3).stdout == "ordinary after storage proof\n"


def test_retained_service_must_match_explicit_selection_before_forwarding(storage_lab, monkeypatch):
    root, run, retained = storage_lab
    service = json.loads(json.dumps(retained["service"]))
    service["metadata"]["namespace"] = "different-selection"
    monkeypatch.setattr(run, "qdrant_object", lambda *_: service)
    with pytest.raises(controller.LabError, match="selected Qdrant service identity changed"):
        run.persistent_qdrant()
    assert run.qdrant_forward is None and "persistent_qdrant" not in run.manifest
    assert _events(root) == []


def test_sidecar_pvc_cannot_admit_ephemeral_qdrant_then_valid_storage_works(storage_lab):
    root, run, retained = storage_lab
    fixture = root / "storage-fixture.json"
    original = fixture.read_text()
    retained["pod"]["spec"]["containers"].append({"name": "sidecar", "volumeMounts": [
        {"name": "data", "mountPath": "/qdrant/storage"}]})
    retained["pod"]["spec"]["containers"][0]["volumeMounts"][0]["name"] = "ephemeral"
    retained["pod"]["spec"]["volumes"].append({"name": "ephemeral", "emptyDir": {}})
    fixture.write_text(json.dumps(retained))
    with pytest.raises(ValueError, match="writable PVC"):
        run.persistent_qdrant()
    assert run.qdrant_forward is None
    assert not any(kind == "kubectl" and "port-forward" in argv for kind, argv in _events(root))
    fixture.write_text(original)
    run.persistent_qdrant()
    assert run.manifest["persistent_qdrant"]["pod_uid"] == "pod-original"


@pytest.mark.parametrize("changed", ["uid", "ready", "forward"])
def test_retained_producer_rechecks_exact_identity_and_forward_after_readiness(storage_lab, monkeypatch, changed):
    _, run, _ = storage_lab
    if changed == "forward":
        wait_http = run.wait_http

        def lose_after_ready(url, child):
            wait_http(url, child)
            run.terminate(child)

        monkeypatch.setattr(run, "wait_http", lose_after_ready)
    else:
        monkeypatch.setenv("FAKE_QDRANT_CHANGE", changed)
    with pytest.raises(controller.LabError, match="retained Qdrant (producer identity or readiness changed|forward is unavailable)"):
        run.persistent_qdrant()
    assert "persistent_qdrant" not in run.manifest
    assert run.qdrant_forward is not None, "failed proof lost ownership of the spawned forward"


@pytest.mark.parametrize("changed", ["ready", "forward"])
def test_budget_poll_refuses_retained_forward_loss_or_producer_drift(storage_lab, monkeypatch, changed):
    root, run, _ = storage_lab
    run.persistent_qdrant()
    if changed == "forward":
        run.terminate(run.qdrant_forward)
    else:
        monkeypatch.setenv("FAKE_QDRANT_CHANGE", changed)
    with pytest.raises(controller.LabError, match="retained Qdrant"):
        run.budget(initial=True)
    assert not any(kind == "colab" and argv[2] == "usage" for kind, argv in _events(root))


@pytest.mark.parametrize("loss", ["container-restart", "lost-forward"])
def test_mid_run_retained_store_loss_fails_the_workload_and_releases(storage_lab, monkeypatch, loss):
    root, run, _ = storage_lab
    if loss == "container-restart":
        spawn = controller.Run.spawn

        def restart_after_workload(self, argv, name, **kwargs):
            child = spawn(self, argv, name, **kwargs)
            if name == "workload":
                child.wait(timeout=2)
                monkeypatch.setenv("FAKE_QDRANT_CHANGE", "container")
            return child

        monkeypatch.setattr(controller.Run, "spawn", restart_after_workload)
    else:
        budget = controller.Run.budget

        def lose_running_forward(self, *, initial=False):
            if self.manifest["phase"] == "running":
                self.terminate(self.qdrant_forward)
            return budget(self, initial=initial)

        monkeypatch.setattr(controller.Run, "budget", lose_running_forward)
        monkeypatch.setenv("FAKE_NATIVE_WORKLOAD_SECONDS", "0.5")
    assert _run_fake(run.state, ()) != 0
    manifest = _manifest(run.state)
    assert manifest.get("workload_succeeded") is not True
    assert manifest["released"] is True and not (run.state / "transport-receipt.json").exists()
    assert json.loads((root / "sessions.json").read_text()) == {}


def test_host_health_cannot_certify_failed_actual_gateway_network_then_next_run_succeeds(lab, monkeypatch):
    root, state, _ = lab
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", "gateway_network_fail")
    probe = controller.Run.probe_gateway_network
    healthy = []

    def check_host_before_owner(self, bridge):
        for address in ("127.0.0.1", bridge):
            for key in ("reasoning_port", "embedding_port"):
                with controller.urllib.request.urlopen(f"http://{address}:{self.config[key]}/health", timeout=1) as response:
                    healthy.append(response.status)
        return probe(self, bridge)

    monkeypatch.setattr(controller.Run, "probe_gateway_network", check_host_before_owner)
    assert _run_fake(state) != 0
    assert healthy == [200, 200, 200, 200]
    manifest = _manifest(state)
    owned = manifest["gateway_network"]
    assert owned["created"] is True and manifest["released"] is True
    assert "transport" not in manifest and not (state / "transport-receipt.json").exists()
    assert not any(kind == "colab" and argv[-1] == "/content/colab-transport-ok" for kind, argv in _events(root))
    runs = [argv for kind, argv in _events(root) if kind == "docker" and argv[0] == "run"]
    assert len(runs) == 1 and runs[0][runs[0].index("--network") + 1] == owned["network_id"]
    assert runs[0][-2:] == [owned["reasoning_url"], owned["embedding_url"]]
    assert json.loads((root / "gateway-networks.json").read_text()) == {}
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", "success")
    ordinary = _next_run_works(state, root, "ordinary-after-network-failure")
    following = _manifest(ordinary)
    assert following["gateway_network"]["network_id"] != owned["network_id"]
    assert json.loads((root / "gateway-networks.json").read_text()) == {}


@pytest.mark.parametrize("lab", ["COLAB_G4_BF16"], indirect=True)
def test_normal_workload_gets_frozen_gateway_network_handoff_and_debug_disabled(lab, monkeypatch):
    root, state, _ = lab
    before = _manifest(state)
    monkeypatch.setenv("GATEWAY_NAME", "ambient-decoy-gateway")
    monkeypatch.setenv("PG_NET", "ambient-decoy-network")
    monkeypatch.setenv("GATEWAY_DEBUG", "true")
    observed = root / "original-handoff-observation.json"
    keys = ("GATEWAY_NAME", "PG_NET", "LITELLM_IMAGE", "GATEWAY_DOCKER_BIN", "GATEWAY_DEBUG",
            "GATEWAY_REASONING_URL", "GATEWAY_EMBED_URL", "GATEWAY_TRANSPORT_NETWORK_ID",
            "GATEWAY_TRANSPORT_NETWORK_CREATED")
    program = ("import json,os; from pathlib import Path; "
               f"Path({str(observed)!r}).write_text(json.dumps({{key:os.environ[key] for key in {keys!r}}}))")
    assert _run_fake(state, (sys.executable, "-c", program)) == 0
    manifest = _manifest(state)
    assert json.loads(observed.read_text()) == {
        "GATEWAY_NAME": before["config"]["gateway_name"], "PG_NET": before["config"]["gateway_network"],
        "LITELLM_IMAGE": IMAGE, "GATEWAY_DOCKER_BIN": before["tools"]["docker"], "GATEWAY_DEBUG": "0",
        "GATEWAY_REASONING_URL": f"http://127.0.0.2:{before['config']['reasoning_port']}/v1",
        "GATEWAY_EMBED_URL": f"http://127.0.0.2:{before['config']['embedding_port']}/v1",
        "GATEWAY_TRANSPORT_NETWORK_ID": manifest["gateway_network"]["network_id"],
        "GATEWAY_TRANSPORT_NETWORK_CREATED": "1",
    }
    assert manifest["gateway_network_cleanup"]["owned_removed_or_absent"] is True
    assert json.loads((root / "gateway-networks.json").read_text()) == {}


def test_preexisting_gateway_network_is_pinned_and_preserved(lab):
    root, state, _ = lab
    manifest = _manifest(state)
    existing = {manifest["config"]["gateway_network"]: "c" * 64}
    (root / "gateway-networks.json").write_text(json.dumps(existing))
    assert _run_fake(state) == 0
    completed = _manifest(state)
    assert completed["gateway_network"]["network_id"] == "c" * 64
    assert completed["gateway_network"]["created"] is False
    assert completed["gateway_network_cleanup"] == {
        "completed": True, "owned_removed_or_absent": False, "preexisting_preserved": True}
    assert json.loads((root / "gateway-networks.json").read_text()) == existing
    assert not any(kind == "docker" and argv[:2] in (["network", "create"], ["network", "rm"])
                   for kind, argv in _events(root))


def test_run_failure_records_only_controller_text_then_next_run_is_clean(lab, monkeypatch):
    # #755: a failed lifecycle run must name its cause without carrying OS/upstream text.
    root, base, _ = lab
    check = controller.Run.check_qdrant
    for index, (raised, reason) in enumerate( ((controller.LabError("owned output drain did not stop within its bounded grace"),
                            "owned output drain did not stop within its bounded grace"),
                           (OSError(5, "upstream /private/secret-path detail"), None))):
        state = base if index == 0 else _prepare_new(base, root / "after-os-failure")
        def fail(self, raised=raised):
            raise raised
        monkeypatch.setattr(controller.Run, "check_qdrant", fail)
        assert _run_fake(state) == 1
        raw = (state / "manifest.json").read_text()
        manifest = json.loads(raw)
        assert manifest["failure_type"] == type(raised).__name__
        assert manifest.get("failure_reason") == reason
        assert "secret-path" not in raw
    monkeypatch.setattr(controller.Run, "check_qdrant", check)
    state = _prepare_new(base, root / "next-ordinary-run")
    assert _run_fake(state) == 0
    manifest = _manifest(state)
    assert manifest["workload_succeeded"] is True
    assert "failure_type" not in manifest and "failure_reason" not in manifest


@pytest.mark.parametrize("failure", ["timeout", "interrupt"])
def test_probe_ownership_survives_timeout_or_interrupt_before_transport_ok(lab, monkeypatch, failure):
    root, state, _ = lab
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", "gateway_network_probe_hang")
    if failure == "timeout":
        command = controller.Run.command

        def shorten_probe(self, argv, **kwargs):
            if argv[-1:] == ["transport-probe"]:
                kwargs["seconds"] = .8
            return command(self, argv, **kwargs)

        monkeypatch.setattr(controller.Run, "command", shorten_probe)
    else:
        observe = controller.Run.observe_gateway_network

        def interrupt_after_saved_ownership(self, raw, bridge):
            accepted = observe(self, raw, bridge)
            if accepted:
                persisted = json.loads((self.state / "manifest.json").read_text())
                assert persisted["gateway_network"] == self.manifest["gateway_network"]
                raise KeyboardInterrupt
            return accepted

        monkeypatch.setattr(controller.Run, "observe_gateway_network", interrupt_after_saved_ownership)
    result = _run_fake(state)
    assert result == (130 if failure == "interrupt" else 1)
    manifest = _manifest(state)
    assert manifest["gateway_network"]["created"] is True and manifest["released"] is True
    assert manifest["gateway_network_cleanup"]["completed"] is True
    events = [entry["event"] for entry in manifest["events"]]
    assert events.index("gateway_network_ownership_observed") < events.index(
        "run_interrupted" if failure == "interrupt" else "run_failed")
    assert "transport" not in manifest and not (state / "transport-receipt.json").exists()
    assert json.loads((root / "gateway-networks.json").read_text()) == {}


@pytest.mark.parametrize("failure", ["gateway_network_release_fail", "gateway_network_release_hang"])
def test_network_release_has_independent_budget_after_vm_release_then_recovery_works(lab, monkeypatch, failure):
    root, state, _ = lab
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", failure)
    command = controller.Run.command
    release_windows = []

    def record_release_window(self, argv, **kwargs):
        if argv[-1:] == ["transport-release"]:
            expected = controller.scaled_seconds(controller.NETWORK_RELEASE_SECONDS, minimum=0.5)
            assert 0 < kwargs["cleanup_deadline"] - time.time() <= expected
            assert kwargs["seconds"] == expected and kwargs["cleanup"] is True
            started = time.monotonic()
            try:
                return command(self, argv, **kwargs)
            finally:
                release_windows.append(time.monotonic() - started)
        return command(self, argv, **kwargs)

    monkeypatch.setattr(controller.Run, "command", record_release_window)
    assert _run_fake(state) != 0
    assert release_windows and max(release_windows) < controller.scaled_seconds(
        controller.NETWORK_RELEASE_SECONDS, minimum=0.5) + 3
    manifest = _manifest(state)
    assert manifest["released"] is True and manifest["release_evidence"]["absent"] is True
    assert manifest["gateway_network_cleanup"] == {"completed": False}
    assert not (state / "transport-receipt.json").exists()
    calls = _events(root)
    stopped = next(index for index, (kind, argv) in enumerate(calls) if kind == "colab" and argv[2] == "stop")
    removed = next(index for index, (kind, argv) in enumerate(calls) if kind == "docker" and argv[:2] == ["network", "rm"])
    assert stopped < removed
    monkeypatch.setenv("FAKE_COLAB_SCENARIO", "success")
    assert _controller_call(["stop", "--state", str(state)]) == 0
    assert json.loads((root / "gateway-networks.json").read_text()) == {}
    _next_run_works(state, root, "ordinary-after-network-release-recovery")


def test_exact_network_cleanup_remains_available_after_absolute_vm_deadline(lab):
    root, state, _ = lab
    run = controller.Run(state)
    network = run.config["gateway_network"]
    (root / "gateway-networks.json").write_text(json.dumps({network: "e" * 64}))
    ownership = {"network_name": network, "network_id": "e" * 64, "created": True,
                 "gateway_image": IMAGE,
                 "reasoning_url": f"http://127.0.0.2:{run.config['reasoning_port']}/v1",
                 "embedding_url": f"http://127.0.0.2:{run.config['embedding_port']}/v1"}
    assert run.observe_gateway_network(json.dumps(ownership), "127.0.0.2") is True
    run.expiry = run.work_expiry = time.time() - 10
    run.release_gateway_network()
    assert run.manifest["gateway_network_cleanup"]["completed"] is True
    assert json.loads((root / "gateway-networks.json").read_text()) == {}
    assert not any(kind == "colab" for kind, _ in _events(root))


@pytest.mark.parametrize("changed", ["network", "url", "replacement"])
def test_gateway_ownership_observer_refuses_invalid_or_replaced_objects(lab, changed):
    _, state, _ = lab
    run = controller.Run(state)
    ownership = {"network_name": run.config["gateway_network"], "network_id": "e" * 64,
                 "created": False, "gateway_image": IMAGE,
                 "reasoning_url": f"http://127.0.0.2:{run.config['reasoning_port']}/v1",
                 "embedding_url": f"http://127.0.0.2:{run.config['embedding_port']}/v1"}
    if changed == "network":
        ownership["network_name"] = "different-name"
    elif changed == "url":
        ownership["reasoning_url"] = "http://127.0.0.1:8000/v1"
    else:
        assert run.observe_gateway_network(json.dumps(ownership), "127.0.0.2") is True
        ownership["network_id"] = "f" * 64
        ownership["created"] = True
    assert run.observe_gateway_network(json.dumps(ownership), "127.0.0.2") is False
    if changed == "replacement":
        assert run.manifest["gateway_network"]["network_id"] == "e" * 64
        assert run.manifest["gateway_network"]["created"] is False
    else:
        assert "gateway_network" not in run.manifest


def test_explicit_gateway_names_are_frozen_at_prepare_and_reused_by_owner_probe(lab, monkeypatch):
    root, base, _ = lab
    monkeypatch.setenv("GATEWAY_NAME", "original-custom-gateway")
    monkeypatch.setenv("PG_NET", "original-custom-model-network")
    state = _prepare_new(base, root / "custom-gateway-network-run")
    monkeypatch.setenv("GATEWAY_NAME", "later-ambient-gateway")
    monkeypatch.setenv("PG_NET", "later-ambient-network")
    assert _run_fake(state) == 0
    manifest = _manifest(state)
    assert manifest["config"]["gateway_name"] == "original-custom-gateway"
    assert manifest["gateway_network"]["network_name"] == "original-custom-model-network"
    assert manifest["transport"]["gateway_name"] == "original-custom-gateway"
    assert manifest["transport"]["network_name"] == "original-custom-model-network"
    assert json.loads((root / "gateway-networks.json").read_text()) == {}


def test_same_name_replacement_is_never_removed_and_next_preexisting_run_works(lab):
    root, state, _ = lab
    networks = root / "gateway-networks.json"
    program = ("import json,os; from pathlib import Path; "
               f"p=Path({str(networks)!r}); "
               "p.write_text(json.dumps({'retained-old-name':os.environ['GATEWAY_TRANSPORT_NETWORK_ID'],"
               "os.environ['PG_NET']:'d'*64}))")
    assert _run_fake(state, (sys.executable, "-c", program)) != 0
    manifest = _manifest(state)
    old_id = manifest["gateway_network"]["network_id"]
    network_name = manifest["config"]["gateway_network"]
    assert json.loads(networks.read_text()) == {"retained-old-name": old_id, network_name: "d" * 64}
    assert manifest["released"] is True and manifest["gateway_network_cleanup"]["completed"] is False
    assert not any(kind == "docker" and argv[:2] == ["network", "rm"] for kind, argv in _events(root))
    # Model the operator independently removing the detached original object.
    # Recovery must observe its absence while preserving the replacement.
    networks.write_text(json.dumps({network_name: "d" * 64}))
    assert _controller_call(["stop", "--state", str(state)]) == 0
    ordinary = _next_run_works(state, root, "ordinary-with-preserved-replacement")
    following = _manifest(ordinary)
    assert following["gateway_network"]["network_id"] == "d" * 64
    assert following["gateway_network"]["created"] is False
    assert json.loads(networks.read_text()) == {network_name: "d" * 64}


def test_two_hour_poll_metadata_is_bounded_linear_and_critical_state_is_immediate(monkeypatch):
    # Virtual state only: no fixture filesystem, command, account or corpus.
    clock = [1_000_000.0]
    monkeypatch.setattr(controller.time, "time", lambda: clock[0])
    run = controller.Run.__new__(controller.Run)
    run.state = Path("/original-virtual-controller-state")
    run.config = {"dataset": "synthetic", "cu_cap": 20, "cu_floor": 10,
                  "gateway_image": IMAGE, "gateway_name": "local-litellm-gateway",
                  "gateway_network": "local-litellm-gateway-net", "gateway_debug": "0"}
    run.manifest = {"schema": 1, "session": "rag-" + "1" * 16, "endpoint": "endpoint-owned",
                    "phase": "running", "allocation_attempted": True, "events": [],
                    "starting_balance": 200.0, "config": run.config,
                    "profile": controller.build_profile("COLAB_G4_BF16")}
    run.qdrant_forward = None
    run.work_expiry = run.expiry = clock[0] + 7200
    run.cleanup_reserve = 90
    tick = [0]

    def usage(*args, **kwargs):
        assert args == ("usage",) and kwargs == {"cleanup": False, "seconds": 30, "allow_failure": True}
        output = (f"Current balance: {200 - tick[0] / 10000:.4f} compute units\n"
                  "Usage rate: 8.00/hr\nActive assignments: 1\n")
        return subprocess.CompletedProcess(["original-fake-colab"], 0, output, "")

    monkeypatch.setattr(run, "colab", usage)
    writes = 0
    serialized_bytes = 0
    last_snapshot = {}

    def private_sink(path, value):
        nonlocal writes, serialized_bytes, last_snapshot
        assert path == run.state / "manifest.json"
        writes += 1
        # Once red has exceeded the byte allowance, keep simulating all polls
        # without needlessly serializing the old growing list for another GB.
        if serialized_bytes <= 32 * 1024 * 1024:
            serialized_bytes += len(json.dumps(value, indent=2).encode()) + 1
        last_snapshot = {"phase": value["phase"], "endpoint": value["endpoint"],
                         "released": value.get("released"), "release_evidence": value.get("release_evidence")}

    monkeypatch.setattr(controller, "private_json", private_sink)
    for index in range(7200):
        tick[0] = index
        clock[0] = 1_000_000.0 + index
        run.budget()
    before_critical = writes
    run.manifest["endpoint"] = "endpoint-exact-rebound"
    run.save("session_bound")
    assert writes == before_critical + 1 and last_snapshot["endpoint"] == "endpoint-exact-rebound"
    proof = {"session": run.manifest["session"], "endpoint": run.manifest["endpoint"],
             "absent": True, "observed_at": clock[0]}
    run.manifest.update(phase="released", released=True, release_evidence=proof)
    run.save("cleanup_complete")
    assert writes == before_critical + 2
    assert last_snapshot == {"phase": "released", "endpoint": "endpoint-exact-rebound",
                             "released": True, "release_evidence": proof}
    assert writes <= 1443
    assert serialized_bytes < 32 * 1024 * 1024
    assert len(run.manifest["events"]) <= 64
    assert len(run.manifest["cu_observations"]) <= 32
    assert run.manifest["event_history"] == {"total": 7202, "dropped": 7202 - len(run.manifest["events"])}
    summary = run.manifest["cu_summary"]
    assert summary["total"] == 7200 and summary["dropped"] == 7200 - len(run.manifest["cu_observations"])
    assert summary["min_balance"] == 199.2801 and summary["max_rate_per_hour"] == 8.0
    assert summary["first"] == {"time": 1_000_000.0, "balance": 200.0, "rate_per_hour": 8.0, "assignments": 1}
    assert summary["last"] == {"time": 1_007_199.0, "balance": 199.2801, "rate_per_hour": 8.0, "assignments": 1}


def test_successful_cpu_workload_with_undurable_cleanup_cannot_issue_receipt(lab, monkeypatch, capsys):
    root, state, _ = lab
    private_json, cleanup = controller.private_json, controller.Run.cleanup
    cleaning = False
    observed = []

    def disk_full_only_during_cleanup(path, value):
        if cleaning and path == state / "manifest.json":
            raise OSError(28, "original fake cleanup metadata disk full")
        return private_json(path, value)

    def cleanup_with_disk_full(self):
        nonlocal cleaning
        observed.append(self)
        cleaning = True
        try:
            return cleanup(self)
        finally:
            cleaning = False

    monkeypatch.setattr(controller, "private_json", disk_full_only_during_cleanup)
    monkeypatch.setattr(controller.Run, "cleanup", cleanup_with_disk_full)
    assert _run_fake(state) == 1
    run = observed[0]
    assert run.manifest["workload_succeeded"] is True
    assert run.manifest["released"] is True and run.manifest["release_evidence"]["absent"] is True
    assert run.manifest["metadata_persistence_failed"] is True
    assert "Cleanup metadata could not be persisted" in capsys.readouterr().err
    assert not (state / "transport-receipt.json").exists()
    assert json.loads((root / "sessions.json").read_text()) == {}
    assert json.loads((root / "gateway-networks.json").read_text()) == {}
    # Recovery uses the last durable exact ownership state, then the next fresh
    # ordinary run must work without adopting the failed run's acceptance.
    monkeypatch.setattr(controller.Run, "cleanup", cleanup)
    monkeypatch.setattr(controller, "private_json", private_json)
    assert _controller_call(["stop", "--state", str(state)]) == 0
    assert not (state / "transport-receipt.json").exists()
    _next_run_works(state, root, "ordinary-after-undurable-cleanup")


def test_normal_critical_metadata_write_failure_refuses_before_allocation_then_normal_run_works(lab, monkeypatch):
    root, state, _ = lab
    private_json = controller.private_json

    def disk_full(path, value):
        if path == state / "manifest.json":
            raise OSError(28, "original fake approval metadata disk full")
        return private_json(path, value)

    monkeypatch.setattr(controller, "private_json", disk_full)
    assert _run_fake(state) == 2
    assert _events(root) == []
    assert not (root / "sessions.json").exists()
    assert not (state / "transport-receipt.json").exists()
    assert _manifest(state)["phase"] == "prepared"
    monkeypatch.setattr(controller, "private_json", private_json)
    assert _run_fake(state) == 0
    assert (state / "transport-receipt.json").exists()


def test_port_admission_refuses_live_listener_then_allows_closed_transport_reuse():
    address = "127.0.0.2"
    run = controller.Run.__new__(controller.Run)
    with socket.socket() as listener:
        listener.settimeout(1)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((address, 0))
        port = listener.getsockname()[1]
        listener.listen(1)
        with pytest.raises(controller.LabError):
            run.free_port(address, port)
        with socket.create_connection((address, port), timeout=1) as client:
            accepted, _ = listener.accept()
            with accepted:
                accepted.settimeout(1)
                # The original server actively closes first: its finite TCP
                # TIME_WAIT must not block the next reusable transport.
                accepted.shutdown(socket.SHUT_WR)
                assert client.recv(1) == b""
                client.shutdown(socket.SHUT_WR)
                assert accepted.recv(1) == b""
    run.free_port(address, port)


def test_read_only_existing_recovery_lock_keeps_exclusive_ownership_then_next_run_works(lab, monkeypatch):
    root, state, _ = lab
    run = controller.Run(state)
    run.manifest.update(allocation_attempted=True, endpoint="endpoint-owned", phase="running")
    run.save("original_owned_assignment")
    _seed_owned_assignment(run, root)
    remote = root / "remote"
    remote.mkdir()
    (remote / "colab-artifacts.tgz").write_bytes(b"original-fake-diagnostics")
    lock_path = state / "run.lock"
    lock_path.write_bytes(b"")
    lock_path.chmod(0o400)
    inode = lock_path.stat().st_ino
    flock = fcntl.flock
    observed = []

    def inspect_recovery_lock(descriptor, operation):
        number = descriptor if isinstance(descriptor, int) else descriptor.fileno()
        if os.fstat(number).st_ino == inode:
            # This tests the real descriptor access mode, including on a root
            # test host that could bypass the file's mode0400 permission.
            assert fcntl.fcntl(number, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY
            observed.append(operation)
        return flock(descriptor, operation)

    with lock_path.open("rb") as owner:
        flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        monkeypatch.setattr(controller.fcntl, "flock", inspect_recovery_lock)
        assert _controller_call(["stop", "--state", str(state)]) == 2
        assert _events(root) == [], "recovery bypassed the active exclusive owner"
        assert json.loads((root / "sessions.json").read_text()) == {run.manifest["session"]: "endpoint-owned"}
    assert _controller_call(["stop", "--state", str(state)]) == 0
    assert observed == [fcntl.LOCK_EX | fcntl.LOCK_NB] * 2
    assert lock_path.stat().st_ino == inode and lock_path.stat().st_mode & 0o777 == 0o400
    assert json.loads((root / "sessions.json").read_text()) == {}
    assert not (state / "transport-receipt.json").exists()
    _next_run_works(state, root, "ordinary-after-read-only-recovery")


@pytest.mark.parametrize("unsafe", ["missing", "symlink", "unowned"])
def test_recovery_refuses_unsafe_existing_lock_without_tool_calls(lab, monkeypatch, unsafe):
    root, state, _ = lab
    lock = state / "run.lock"
    if unsafe == "symlink":
        target = root / "original-other-lock"
        target.write_bytes(b"")
        lock.symlink_to(target)
    elif unsafe != "missing":
        lock.write_bytes(b"")
        lock.chmod(0o600)
        inode = lock.stat().st_ino
        fstat = os.fstat

        def wrong_owner(descriptor):
            info = fstat(descriptor)
            if info.st_ino == inode:
                return SimpleNamespace(st_mode=info.st_mode, st_uid=info.st_uid + 1)
            return info

        monkeypatch.setattr(controller.os, "fstat", wrong_owner)
    assert _controller_call(["stop", "--state", str(state)]) == 2
    assert _events(root) == []


def test_normal_allocation_cannot_bypass_unwritable_lock_creation_then_next_run_works(lab, monkeypatch):
    root, state, _ = lab
    open_descriptor = os.open

    def read_only_state(path, flags, *args, **kwargs):
        if path == state / "run.lock":
            raise OSError(30, "original fake read-only allocation lock")
        return open_descriptor(path, flags, *args, **kwargs)

    monkeypatch.setattr(controller.os, "open", read_only_state)
    assert _run_fake(state) == 2
    assert _events(root) == []
    assert not (state / "run.lock").exists()
    monkeypatch.setattr(controller.os, "open", open_descriptor)
    assert _run_fake(state) == 0


def test_private_key_unlink_failure_is_incomplete_after_exact_release_then_recovery_works(lab, monkeypatch):
    root, state, _ = lab
    unlink = Path.unlink
    attempted = []

    def failed_private_key(self, *args, **kwargs):
        if self.parent == state and self.name in ("id_ed25519_colab_rag", "id_ed25519_colab_rag.pub"):
            attempted.append(self.name)
            if self.name == "id_ed25519_colab_rag":
                raise PermissionError(13, "original fake private key unlink refusal")
        return unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", failed_private_key)
    assert _run_fake(state) == 1
    manifest = _manifest(state)
    assert manifest["released"] is True and manifest["release_evidence"]["absent"] is True
    assert manifest["private_key_cleanup_failed"] is True
    assert manifest["events"][-1]["event"] == "cleanup_incomplete"
    assert attempted == ["id_ed25519_colab_rag", "id_ed25519_colab_rag.pub"]
    assert (state / "id_ed25519_colab_rag").exists() and not (state / "id_ed25519_colab_rag.pub").exists()
    assert not (state / "transport-receipt.json").exists()
    assert json.loads((root / "sessions.json").read_text()) == {}
    monkeypatch.setattr(Path, "unlink", unlink)
    assert _controller_call(["stop", "--state", str(state)]) == 0
    assert not (state / "id_ed25519_colab_rag").exists()
    assert not (state / "transport-receipt.json").exists()
    _next_run_works(state, root, "ordinary-after-private-key-recovery")


def test_manifest_and_diagnostic_sink_disk_full_cannot_interrupt_release_then_recovery_works(lab, monkeypatch):
    root, state, _ = lab
    run = controller.Run(state)
    run.manifest.update(allocation_attempted=True, endpoint="endpoint-owned", phase="running")
    run.save("original_owned_assignment")
    with controller.state_lock(state, recovery=False):
        pass
    unrelated = {"rag-" + "b" * 16: "endpoint-unrelated"}
    _seed_owned_assignment(run, root, unrelated=unrelated)
    remote = root / "remote"
    remote.mkdir()
    (remote / "colab-artifacts.tgz").write_bytes(b"original-fake-diagnostics")
    child = run.spawn([sys.executable, "-c", "import time; time.sleep(30)"], "workload")
    run.workload = child
    run.expiry = time.time() + 10
    private_json = controller.private_json

    def disk_full(path, value):
        if path == state / "manifest.json":
            raise OSError(28, "original fake metadata disk full")
        return private_json(path, value)

    class FullDiagnosticSink:
        def write(self, value):
            raise OSError(28, "original fake stderr disk full")

        def flush(self):
            raise OSError(28, "original fake stderr disk full")

    try:
        with monkeypatch.context() as fault:
            fault.setattr(controller, "private_json", disk_full)
            fault.setattr(controller.sys, "stderr", FullDiagnosticSink())
            assert run.cleanup() is False
    finally:
        run.terminate(child)
    assert run.manifest["released"] is True and run.manifest["release_evidence"]["absent"] is True
    assert run.manifest["metadata_persistence_failed"] is True and run.metadata_warning_printed is True
    assert json.loads((root / "sessions.json").read_text()) == unrelated
    assert not (state / "transport-receipt.json").exists()
    assert run.command([sys.executable, "-c", "print('ordinary after both sinks failed')"],
                       seconds=3).stdout == "ordinary after both sinks failed\n"
    assert _controller_call(["stop", "--state", str(state)]) == 0
    assert not (state / "transport-receipt.json").exists()
    # Model the unrelated owner's independent release, never a controller stop.
    (root / "sessions.json").write_text("{}")
    _next_run_works(state, root, "ordinary-after-diagnostic-sink-recovery")


def _sandbox_env(state):
    """Parse the private sandbox handoff exactly as the operator's shell sees it."""
    values = {}
    for line in (state / "sandbox.env").read_text().splitlines():
        key, _, raw = line.removeprefix("export ").partition("=")
        (values[key],) = shlex.split(raw) or [""]
    return values


@pytest.mark.parametrize("lab", ["COLAB_G4_BF16"], indirect=True)
def test_reasoning_profile_sandbox_handoff_keeps_its_exact_routing(lab):
    """#862 characterization: the two-model reference's handoff is unchanged."""
    root, base, _ = lab
    state = _prepare_hold(base, root / "reasoning-hold")
    assert _run_fake(state, ("scripts/colab_hold.py",)) == 0
    manifest = _manifest(state)
    config, profile, bridge = manifest["config"], manifest["profile"], manifest["transport"]["bridge"]
    env = _sandbox_env(state)
    assert env.pop("GATEWAY_RUN_OWNER") == manifest["session"]
    assert env.pop("GATEWAY_TRANSPORT_NETWORK_ID") == manifest["gateway_network"]["network_id"]
    assert env.pop("GATEWAY_ENV_FILE") == str(state / "gateway.env")
    assert env.pop("LOCAL_STACK_LOG_DIR") == str(state)
    assert env.pop("GATEWAY_DOCKER_BIN") == manifest["tools"]["docker"]
    assert env.pop("LITELLM_IMAGE") == IMAGE
    assert env.pop("PG_NET") == config["gateway_network"] and env.pop("GATEWAY_NAME") == config["gateway_name"]
    assert env == {
        "GATEWAY_DEBUG": "0", "GATEWAY_TRANSPORT_NETWORK_CREATED": "1",
        "GATEWAY_MEMORY_MIB": "2048", "PG_MEMORY_MIB": "512", "GATEWAY_LOG_MAX_BYTES": "8388608",
        "GATEWAY_DOCKER_LOG_MAX_BYTES": "8388608", "GATEWAY_DOCKER_LOG_FILES": "2",
        "GATEWAY_REASONING_URL": f"http://{bridge}:{config['reasoning_port']}/v1",
        "GATEWAY_EMBED_URL": f"http://{bridge}:{config['embedding_port']}/v1",
        "GATEWAY_REASONING_MODEL": "Qwen/Qwen3.8-27B", "GATEWAY_EMBED_MODEL": "Qwen/Qwen3-Embedding-8B",
        "GATEWAY_EMBED_MODEL_REVISION": profile["servers"][1]["revision"],
        "DENSE_DIM": "4096", "RERANK_ENABLED": "false", "LLM_MAX_MODEL_LEN": "32768",
        "LLM_REASONING_EFFORT_SIMPLE": "medium", "LLM_REASONING_EFFORT_COMPLEX": "medium",
        "LLM_REASONING_EFFORTS": "low,medium,xhigh", "GATEWAY_PROBE_MAX_TOKENS": "512",
    }


@pytest.mark.parametrize("lab", ["COLAB_G4_RERANK_8B", "COLAB_G4_RERANK_4B"], indirect=True)
def test_rerank_profile_sandbox_routes_embed_and_rerank_legs_without_a_reasoning_leg(lab):
    """#862: the reranker is routed through the real gateway on the first model
    slot (so the CPU receipt's :8000/:8001 transport proves it); no reasoning leg."""
    root, base, _ = lab
    state = _prepare_hold(base, root / "rerank-hold")
    assert _run_fake(state, ("scripts/colab_hold.py",)) == 0
    manifest = _manifest(state)
    assert manifest["workload_succeeded"] is True and manifest["released"] is True
    config, profile, bridge = manifest["config"], manifest["profile"], manifest["transport"]["bridge"]
    embedding, reranker = profile["servers"]
    assert [server["role"] for server in profile["servers"]] == ["embed", "rerank"]
    env = _sandbox_env(state)
    assert env["GATEWAY_REASONING"] == "off"
    assert env["GATEWAY_RERANK_URL"] == f"http://{bridge}:{config['reasoning_port']}/v1"
    assert env["GATEWAY_RERANK_MODEL"] == reranker["model_id"]
    assert env["GATEWAY_EMBED_URL"] == f"http://{bridge}:{config['embedding_port']}/v1"
    assert (env["GATEWAY_EMBED_MODEL"], env["GATEWAY_EMBED_MODEL_REVISION"]) == (
        "Qwen/Qwen3-Embedding-8B", embedding["revision"])
    assert env["DENSE_DIM"] == "4096" and env["RERANK_ENABLED"] == "true"
    assert env["GATEWAY_ENV_FILE"] == str(state / "gateway.env")
    # Nothing may point a stack, gateway or consumer at a reasoning model.
    leaked = {name for name in env if "REASONING" in name or name.startswith("LLM_")} - {"GATEWAY_REASONING"}
    assert leaked == set()
    # The transport the CPU receipt proved is unchanged: the same two forwards.
    assert [(item["local_port"], item["remote_port"]) for item in manifest["transport"]["forwards"]] == [
        (config["reasoning_port"], 8000), (config["reasoning_port"], 8000),
        (config["embedding_port"], 8001), (config["embedding_port"], 8001)]
    # The next ordinary run still works after this one released.
    assert json.loads((root / "sessions.json").read_text()) == {}
    assert _run_fake(_prepare_new(state, root / "ordinary-after-rerank-sandbox")) == 0


def test_rerank_profiles_are_refused_for_production_and_fresh_index_initialization(lab):
    root, base, _ = lab
    state = root / "production-rerank"
    argv, source = _prepare_arguments(base, state, profile="COLAB_G4_RERANK_8B")
    argv[argv.index("--dataset") + 1] = "production"
    # The controller prints only a generic refusal; the fixed reason is the
    # LabError itself, and it must precede every missing-input refusal.
    with pytest.raises(controller.LabError, match="retrieval-only"):
        controller.prepare(controller.parser().parse_args(argv), source_root=source)
    assert _controller_call(argv, source_root=source) == 2
    assert not state.exists()
    with pytest.raises(SystemExit):
        controller.main(["initialize-fresh", "--state", str(root / "fresh"), "--collection", "x",
                         "--profile", "COLAB_G4_RERANK_4B"], bootstrap=False)
    # The ordinary profile still prepares afterwards.
    assert _prepare_new(base, root / "ordinary-after-refusal") == root / "ordinary-after-refusal"


@pytest.mark.parametrize("lab", ["COLAB_CPU_TRANSPORT"], indirect=True)
def test_refusal_cause_reaches_only_the_test_sink_never_the_user_message(lab, monkeypatch, capsys):
    """#588: the fixed refusal hides the cause from users; a test can still read it."""
    root, state, _ = lab
    second = _prepare_new(state, root / "second-private-run")

    def boom(self, approval, workload):
        raise controller.LabError("CAUSE-MARKER-xyz")

    causes = []
    monkeypatch.setattr(controller.Run, "run", boom)
    monkeypatch.setattr(controller, "refusal_cause_sink", causes.append)
    capsys.readouterr()
    assert _controller_call(["run", "--state", str(second), "--approve-cu", "20"]) == 2
    captured = capsys.readouterr()
    assert "Colab controller refused invalid/missing prerequisites; no acceptance claimed." in captured.err
    assert "CAUSE-MARKER-xyz" not in captured.out + captured.err
    assert [str(c) for c in causes] == ["CAUSE-MARKER-xyz"]


# ------------------------------------------ issue #1195 measurement inputs
# `config` keys of a synthetic prepare at c5259460, before the lane took
# measurement inputs. An unparameterised prepare must write exactly these.
REFERENCE_CONFIG_KEYS = {
    "dataset", "gateway_image", "docker_gateway", "gateway_name", "gateway_network", "gateway_debug",
    "gateway_limits", "reasoning_port", "embedding_port", "qdrant_port", "cu_cap", "cu_floor",
    "namespace", "qdrant_service", "kube_context", "poll_seconds", "ingest_reingest",
    "corpus", "golden", "inventory", "source_inventory", "embedding_evidence", "production_approval",
    "data_state", "kubeconfig", "inference_lock", "transport_receipt",
}
OTHER_REVISION = "0123456789abcdef0123456789abcdef01234567"
EXTRA_BODY = '{"chat_template_kwargs": {"enable_thinking": false}}  $HOME `x` \'q\''


def _prepare_g4(source_state, state, *extra, expect=0):
    config = _manifest(source_state)["config"]
    argv, source = _prepare_arguments(
        source_state, state, profile="COLAB_G4_BF16",
        extra=("--inference-lock", config["inference_lock"],
               "--transport-receipt", config["transport_receipt"], *extra))
    assert _controller_call(argv, source_root=source) == expect
    return state


def _env_recorder(root):
    """A private workload that records the environment it was actually given."""
    script = root / "record-env"
    script.write_text(f"#!{sys.executable}\n"
                      "import json, os, pathlib\n"
                      "pathlib.Path(os.environ['FAKE_COLAB_ROOT'], 'workload-env.json')"
                      ".write_text(json.dumps(dict(os.environ)))\n")
    script.chmod(0o755)
    return script


@pytest.mark.parametrize("lab", ["COLAB_G4_BF16"], indirect=True)
def test_unparameterised_prepare_writes_the_manifest_it_always_wrote(lab, monkeypatch):
    from mainframe_rag.serve.colab_profiles import build_profile

    root, state, _ = lab
    manifest = _manifest(state)
    assert set(manifest["config"]) == REFERENCE_CONFIG_KEYS
    profile = dict(manifest["profile"])
    assert profile.pop("inference_lock_sha256") == manifest["prepared_identity"]["prerequisites_sha256"]["inference_lock"]
    # tests/test_colab_profiles.py pins this owner's default output to the
    # digest of the commit before the inputs existed.
    assert profile == build_profile("COLAB_G4_BF16", deadline_seconds=30)
    assert json.dumps(profile, sort_keys=True) == json.dumps(
        build_profile("COLAB_G4_BF16", deadline_seconds=30), sort_keys=True)
    # Every input at its reference value is the same prepared contract.
    explicit = _manifest(_prepare_g4(
        state, root / "explicit-reference", "--reasoning-model", "Qwen/Qwen3.8-27B",
        "--reasoning-revision", profile["servers"][0]["revision"], "--reasoning-max-model-len", "32768",
        "--reasoning-max-num-seqs", "2", "--reasoning-parser", "qwen3", "--gateway-shape", "local"))
    assert explicit["config"] == manifest["config"] and explicit["profile"] == manifest["profile"]
    for name in ("config_sha256", "profile_sha256"):
        assert explicit["prepared_identity"][name] == manifest["prepared_identity"][name]
    assert set(explicit) == set(manifest)
    # Run time adds nothing ambient: the caller's shell cannot select a shape.
    monkeypatch.setenv("GATEWAY_SHAPE", "site")
    assert _run_fake(state, (str(_env_recorder(root)),)) == 0
    observed = json.loads((root / "workload-env.json").read_text())
    assert "GATEWAY_SHAPE" not in observed and "GATEWAY_SHAPE" not in _sandbox_env(state)
    assert observed["LLM_MAX_MODEL_LEN"] == "32768"


@pytest.mark.parametrize("lab", ["COLAB_G4_BF16"], indirect=True)
@pytest.mark.parametrize("name", ["GATEWAY_TOKENIZE", "GATEWAY_REASONING"])
def test_ambient_gateway_render_switches_never_reach_the_run(lab, monkeypatch, name):
    """#1201 review B1: an exported `GATEWAY_TOKENIZE=off` (#1193's
    estimator-only lane) or `GATEWAY_REASONING=off` reached
    `run_local_gateway.sh` and changed the prepared venue (no /tokenize, so
    estimator counts and another cap rule; or no reasoning route). The gateway
    render depends only on prepared state, like `GATEWAY_SHAPE`."""
    root, state, _ = lab
    monkeypatch.setenv(name, "off")
    assert _run_fake(state, (str(_env_recorder(root)),)) == 0
    observed = json.loads((root / "workload-env.json").read_text())
    for env in (observed, _sandbox_env(state)):
        assert name not in env
        assert env["LLM_MAX_MODEL_LEN"] == "32768"


@pytest.mark.parametrize("lab", ["COLAB_G4_BF16"], indirect=True)
def test_ambient_agent_settings_never_reach_the_workload(lab, monkeypatch):
    """#1195 review B1: a shell value not recorded by `prepare` used to reach
    `workload-env.json`/`sandbox.env` (observed with LLM_RESERVED_OUTPUT_TOKENS
    and LLM_STREAM) and change caps and counts without binding approval."""
    root, state, _ = lab
    monkeypatch.setenv("LLM_RESERVED_OUTPUT_TOKENS", "8192")
    monkeypatch.setenv("LLM_STREAM", "true")
    monkeypatch.setenv("PROMPT_MAX_CONTEXT_CHARS", "50000")
    monkeypatch.setenv("COMPARATIVE_SPLIT_ENABLED", "false")
    monkeypatch.setenv("ANSWER_HIT_LIMIT", "16")
    monkeypatch.setenv("RETRIEVE_MAX_CHUNKS_PER_DOC", "5")
    monkeypatch.setenv("ANSWER_CODING_MODE_ENABLED", "false")
    monkeypatch.setenv("ANSWER_SPL_MODE_ENABLED", "true")
    monkeypatch.setenv("CHAT_IMAGES_ENABLED", "true")
    monkeypatch.setenv("LLM_IMAGE_TOKEN_RESERVE", "8192")
    monkeypatch.setenv("ANSWER_SELECT_ENABLED", "false")  # #1368
    monkeypatch.setenv("ANSWER_EXPAND_ENABLED", "false")
    monkeypatch.setenv("ANSWER_SELECT_CANDIDATES", "8")
    # Documented caller-only inputs survive the clear.
    monkeypatch.setenv("QDRANT_API_KEY", "fixture-reader-1195")
    monkeypatch.setenv("EMBED_API_KEY", "fixture-embed-1195")
    assert _run_fake(state, (str(_env_recorder(root)),)) == 0
    observed = json.loads((root / "workload-env.json").read_text())
    for env in (observed, _sandbox_env(state)):
        for name in ("LLM_RESERVED_OUTPUT_TOKENS", "LLM_STREAM", "PROMPT_MAX_CONTEXT_CHARS",
                     "COMPARATIVE_SPLIT_ENABLED", "ANSWER_HIT_LIMIT",
                     "RETRIEVE_MAX_CHUNKS_PER_DOC", "ANSWER_CODING_MODE_ENABLED",
                     "ANSWER_SPL_MODE_ENABLED", "CHAT_IMAGES_ENABLED",
                     "LLM_IMAGE_TOKEN_RESERVE", "ANSWER_SELECT_ENABLED", "ANSWER_EXPAND_ENABLED",
                     "ANSWER_SELECT_CANDIDATES"):
            assert name not in env
        # The lane's own values are applied after the clear.
        assert env["LLM_MAX_MODEL_LEN"] == "32768"
        assert env["LLM_REASONING_EFFORT_SIMPLE"] == "medium"
    # Documented caller-only inputs are inherited by the workload. The sandbox
    # handoff carries only values that differ from the caller's shell, so the
    # sourcing terminal keeps supplying its own role keys.
    assert observed["QDRANT_API_KEY"] == "fixture-reader-1195"
    assert observed["EMBED_API_KEY"] == "fixture-embed-1195"
    # A prepared --agent-env value still arrives and beats the ambient value.
    measured = _prepare_g4(
        state, root / "ambient-prepared",
        "--agent-env", "LLM_RESERVED_OUTPUT_TOKENS=4096",
        "--agent-env", "PROMPT_MAX_CONTEXT_CHARS=24000")
    assert _run_fake(measured, (str(_env_recorder(root)),)) == 0
    observed = json.loads((root / "workload-env.json").read_text())
    for env in (observed, _sandbox_env(measured)):
        assert env["LLM_RESERVED_OUTPUT_TOKENS"] == "4096"
        assert env["PROMPT_MAX_CONTEXT_CHARS"] == "24000"


@pytest.mark.parametrize("lab", ["COLAB_G4_BF16"], indirect=True)
def test_prepared_measurement_inputs_reach_the_workload_exactly_and_bind_approval(lab, monkeypatch):
    root, state, _ = lab
    reference = _manifest(state)
    measured = _prepare_g4(
        state, root / "measured", "--reasoning-model", "Example-Org/Other-Model",
        "--reasoning-revision", OTHER_REVISION, "--reasoning-max-model-len", "65536",
        "--reasoning-max-num-seqs", "4", "--reasoning-parser", "none", "--gateway-shape", "site",
        "--agent-env", "LLM_REASONING_EFFORT_SIMPLE=low", "--agent-env", "LLM_REASONING_EFFORTS=low,medium",
        "--agent-env", "LLM_MAX_MODEL_LEN=49152", "--agent-env", "LLM_FUTURE_REQUEST_BODY=" + EXTRA_BODY)
    manifest = _manifest(measured)
    assert manifest["config"]["gateway_shape"] == "site"
    assert manifest["config"]["agent_env"] == {
        "LLM_REASONING_EFFORT_SIMPLE": "low", "LLM_REASONING_EFFORTS": "low,medium",
        "LLM_MAX_MODEL_LEN": "49152", "LLM_FUTURE_REQUEST_BODY": EXTRA_BODY}
    assert manifest["profile"]["reasoning_inputs"] == {
        "model_id": "Example-Org/Other-Model", "revision": OTHER_REVISION,
        "max_model_len": 65536, "max_num_seqs": 4, "reasoning_parser": "none"}
    assert json.loads((measured / "model-profile.json").read_text()) == manifest["profile"]
    for name in ("config_sha256", "profile_sha256", "model_profile_sha256"):
        assert manifest["prepared_identity"][name] != reference["prepared_identity"][name]
    # The approval binds the inputs: editing one after prepare refuses the run
    # before any allocation, and the untouched state still runs.
    edited = json.loads((measured / "manifest.json").read_text())
    edited["config"]["agent_env"]["LLM_REASONING_EFFORT_SIMPLE"] = "xhigh"
    (measured / "manifest.json").write_text(json.dumps(edited))
    assert _run_fake(measured) == 2 and _manifest(measured)["allocation_attempted"] is False
    edited["config"]["agent_env"]["LLM_REASONING_EFFORT_SIMPLE"] = "low"
    (measured / "manifest.json").write_text(json.dumps(edited))
    # Ambient values at run time lose to the prepared ones.
    monkeypatch.setenv("GATEWAY_SHAPE", "local")
    monkeypatch.setenv("LLM_REASONING_EFFORT_SIMPLE", "xhigh")
    assert _run_fake(measured, (str(_env_recorder(root)),)) == 0
    observed = json.loads((root / "workload-env.json").read_text())
    sandbox = _sandbox_env(measured)
    for env in (observed, sandbox):
        assert env["GATEWAY_SHAPE"] == "site"
        assert env["GATEWAY_REASONING_MODEL"] == "Example-Org/Other-Model"
        assert env["LLM_MAX_MODEL_LEN"] == "49152"
        assert env["LLM_REASONING_EFFORT_SIMPLE"] == "low" and env["LLM_REASONING_EFFORTS"] == "low,medium"
        assert env["LLM_REASONING_EFFORT_COMPLEX"] == "medium"
        assert env["LLM_FUTURE_REQUEST_BODY"] == EXTRA_BODY
    # Without an agent window of its own, the agent gets the served window.
    served = _prepare_g4(state, root / "served-window", "--reasoning-max-model-len", "131072")
    assert _run_fake(served, (str(_env_recorder(root)),)) == 0
    assert json.loads((root / "workload-env.json").read_text())["LLM_MAX_MODEL_LEN"] == "131072"
    # The next ordinary run is unaffected.
    assert _run_fake(_prepare_new(state, root / "ordinary-after-measurement")) == 0


@pytest.fixture(scope="module")
def g4_prepare_base(tmp_path_factory, _cpu_proof_cache):
    """Read-only prepared G4 state for prepare-refusal cases that never mutate or run it."""
    root = tmp_path_factory.mktemp("g4-prepare-base")
    source = _execution_fixture(root)
    binaries = _write_fake_binaries(root / "bin")
    cached_receipt, reasoning_port, embedding_port = _cpu_proof_cache(False)
    common = ["--dataset", "synthetic", "--gateway-image", IMAGE,
              "--colab", str(binaries / "colab"), "--ssh", str(binaries / "ssh"),
              "--docker", str(binaries / "docker"), "--reasoning-port", str(reasoning_port),
              "--embedding-port", str(embedding_port), "--deadline-seconds", "30", *_real_ssh_keygen(binaries)]
    state = root / "private-run"
    receipt_path = root / "cpu-transport-receipt.json"
    receipt_path.write_bytes(cached_receipt)
    inference_lock = root / "inference.lock"
    inference_lock.write_text(_reference_lock())
    prerequisites = ["--inference-lock", str(inference_lock),
                     "--transport-receipt", str(receipt_path)]
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(controller.TEST_TIME_SCALE_ENV, str(TEST_TIME_SCALE))
        patch.delenv("GATEWAY_NAME", raising=False)
        patch.delenv("PG_NET", raising=False)
        assert _controller_call(["prepare", "--state", str(state), "--profile", "COLAB_G4_BF16"]
                                + common + prerequisites, source_root=source) == 0
    try:
        yield state
    finally:
        for execution in root.glob("*/execution"):
            for directory, children, _ in os.walk(execution):
                Path(directory).chmod(0o700)
                for name in children:
                    (Path(directory) / name).chmod(0o700)


@pytest.mark.parametrize("extra", [
    ("--agent-env", "LLM_API_KEY=sk-not-here"),
    ("--agent-env", "FEEDBACK_SERVICE_TOKEN=x"),
    ("--agent-env", "LLM_BASE_URL=http://elsewhere/v1"),
    ("--agent-env", "FEEDBACK_URL=http://elsewhere/feedback"),
    ("--agent-env", "OTEL_EXPORTER_OTLP_ENDPOINT=http://elsewhere:4318"),
    ("--agent-env", "LLM_MODEL_REASONING=Other/Model"),
    ("--agent-env", "QDRANT_COLLECTION=other"),
    ("--agent-env", "EMBED_MODE=hash"),
    ("--agent-env", "ALLOW_HASH_MODE=1"),
    ("--agent-env", "GATEWAY_SHAPE=site"),
    ("--agent-env", "PYTHONPATH=/elsewhere"),
    ("--agent-env", "COLAB_TEST_TIME_SCALE=0.05"),
    ("--agent-env", "llm_stream=true"),
    ("--agent-env", "LLM_STREAM"),
    ("--agent-env", "LLM_STREAM=true", "--agent-env", "LLM_STREAM=false"),
    ("--agent-env", "LLM_STREAM=true\nexport X=1"),
    ("--agent-env", "LLM_REASONING_EFFORT_SIMPLE=extreme"),
    ("--agent-env", "LLM_REASONING_EFFORT_SIMPLE=high"),          # not in the declared domain
    ("--agent-env", "LLM_MAX_MODEL_LEN=65536"),                   # above the served 32768
    ("--agent-env", "LLM_RESERVED_OUTPUT_TOKENS=many"),
    ("--reasoning-max-model-len", "262144"),
    ("--reasoning-max-num-seqs", "0"),
    ("--reasoning-max-num-seqs", "65"),
    ("--reasoning-model", "Example-Org/Other-Model"),             # no revision of its own
    ("--reasoning-parser", "qwen3 --trust-remote-code"),
    ("--gateway-shape", "platform"),
])
def test_measurement_inputs_fail_closed_at_prepare(g4_prepare_base, tmp_path, extra):
    refused = tmp_path / "refused"
    try:
        _prepare_g4(g4_prepare_base, refused, *extra, expect=2)
    except SystemExit as usage:  # argparse choices
        assert usage.code == 2
    assert not refused.exists()


@pytest.mark.parametrize("invalid", ["0", "-0.1", "0.005", "1.1", "nan", "inf", "fast"])
def test_invalid_test_time_scale_fails_closed_and_unset_keeps_production_timings(lab, monkeypatch, invalid):
    """#1299: COLAB_TEST_TIME_SCALE is test-only, bounded in [0.01, 1.0],
    fails closed on invalid values, and leaves production timings and manifests unchanged."""
    root, base, _ = lab
    monkeypatch.delenv(controller.TEST_TIME_SCALE_ENV, raising=False)
    assert controller.test_time_scale() == 1.0
    assert controller.scaled_seconds(5, minimum=0.5) == 5
    monkeypatch.setenv(controller.TEST_TIME_SCALE_ENV, "")
    assert controller.test_time_scale() == 1.0

    monkeypatch.setenv(controller.TEST_TIME_SCALE_ENV, invalid)
    refused = root / "refused-scale"
    argv, source = _prepare_arguments(base, refused)
    assert _controller_call(argv, source_root=source) == 2
    assert not refused.exists()
    assert _run_fake(base) == 2
    assert _events(root) == []

    monkeypatch.setenv(controller.TEST_TIME_SCALE_ENV, str(TEST_TIME_SCALE))
    if invalid == "0":
        assert _run_fake(base) == 0
        assert controller.TEST_TIME_SCALE_ENV not in (base / "manifest.json").read_text()
        assert controller.TEST_TIME_SCALE_ENV not in (base / "sandbox.env").read_text()
        assert controller.TEST_TIME_SCALE_ENV not in (base / "handoff.env").read_text()


def test_measurement_inputs_need_a_reasoning_profile(lab):
    root, state, _ = lab
    for extra in (("--agent-env", "LLM_STREAM=true"), ("--reasoning-max-model-len", "65536")):
        argv, source = _prepare_arguments(state, root / "refused", extra=extra)
        assert _controller_call(argv, source_root=source) == 2
        assert not (root / "refused").exists()


def test_production_refuses_agent_settings_its_frozen_contract_owns_then_prepares_normally(storage_lab):
    """The representation settings of a production index are frozen by its
    admission; a measurement input cannot name one, set or unset."""
    _, run, _ = storage_lab
    frozen = run.production_admission()
    assert "DENSE_QUERY_PREFIX" in {*frozen.environment, *frozen.unset_environment}
    causes = []
    controller.refusal_cause_sink = causes.append
    try:
        with pytest.raises(AssertionError):  # the helper asserts a successful prepare
            _prepare_production_again(run, "frozen-agent-setting",
                                      extra=("--agent-env", "DENSE_QUERY_PREFIX=Other: "))
    finally:
        controller.refusal_cause_sink = None
    assert [str(cause) for cause in causes] == ["agent environment names a frozen production setting"]
    assert not (run.state.parent / "frozen-agent-setting" / "manifest.json").exists()
    measured = _prepare_production_again(
        run, "production-with-agent-setting",
        extra=("--agent-env", "LLM_REASONING_EFFORT_SIMPLE=low", "--reasoning-max-model-len", "65536"))
    manifest = _manifest(measured)
    assert manifest["config"]["agent_env"] == {"LLM_REASONING_EFFORT_SIMPLE": "low"}
    assert manifest["profile"]["reasoning_inputs"]["max_model_len"] == 65536
