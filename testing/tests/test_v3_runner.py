import contextlib, io, os, socket, sys, tempfile, time, unittest, zipfile
from pathlib import Path
from unittest.mock import patch
from v3_core import *
from v4_matrix import SCHEMA as V4_SCHEMA, probe_capabilities
from v3_host import *
from v3_runner import *
from v3_planner import pilot_plan,probe_plan
from v3_report import report
import v3_host
import v3_runner
import v4_matrix
from mock_server import FLAGS as MOCK_SERVER_FLAGS


def free_port():
    with socket.socket() as s: s.bind(('127.0.0.1',0)); return s.getsockname()[1]


def fast_local_port_open(port, *, timeout=0.05):
    """Avoid Windows' delayed connection refusal on unused fixture ports."""
    if os.name == 'nt':
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                probe.bind(('127.0.0.1', port))
            except OSError:
                pass  # Occupied or inconclusive: check with real TCP below.
            else:
                return False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        return sock.connect_ex(('127.0.0.1', port)) == 0


class PortOpenPrimitiveTest(unittest.TestCase):
    TEST_CATEGORY = 'unit'

    def test_port_open_detects_listener_and_closed_loopback_port(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen(1)
            self.assertTrue(port_open(listener.getsockname()[1]))
        self.assertFalse(port_open(free_port()))


class RunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup); self.d=Path(self.tmp.name)
        self.vendor=self.d/'vendor'; self.vendor.mkdir(); self.v2=self.d/'v2'; self.v2.mkdir()
        root=Path(__file__).resolve().parents[2]
        # The runner owns a Python child process on every OS. It does not need
        # a POSIX shebang, shell script, or a real llama.cpp executable.
        exe=self.d/('fake-server.exe' if os.name=='nt' else 'fake-server')
        exe.write_bytes(b'mock backend placeholder; never executed directly')
        for n in ('a.gguf','b.gguf'): (self.d/n).write_bytes(n.encode())
        self.host=Host(str(exe),str(self.d/'a.gguf'),str(self.d/'b.gguf'),str(self.vendor),str(self.v2),
                       port=free_port(),guard_port=free_port(),nvidia_smi='unused')
        self.mock_script=(root/'testing'/'harness'/'mock_server.py').resolve()
        self.mock_gpu={
            'index':0,'name':'GTX MOCK','uuid':'GPU-MOCK','memory.total':11264,
            'memory.used':1024,'memory.free':10240,'utilization.gpu':0,
            'temperature.gpu':40,'power.draw':20,'clocks.sm':1000,
            'clocks.mem':1000,'driver_version':'mock-driver',
        }
        # These runner tests use fake backends and ephemeral owned ports. Keep
        # unrelated user servers on the globally protected production ports
        # from contaminating the test fixture; cover the guard branch below.
        def isolated_port_probe(port):
            if port in (18081,18082): return False
            return fast_local_port_open(port)
        self.port_probe=patch('v3_host.port_open',side_effect=isolated_port_probe)
        self.port_probe.start(); self.addCleanup(self.port_probe.stop)
        self.mem=patch('v3_host.system_memory',return_value={'total_ram_gib':32.0,'free_ram_gib':16.0,'commit_limit_gib':54.0})
        self.mem.start(); self.addCleanup(self.mem.stop)
        self.gpu=patch('v3_host.gpu_sample',return_value=self.mock_gpu)
        self.gpu.start(); self.addCleanup(self.gpu.stop)

        if os.name == 'nt':
            # A connect begun before listen() can stall for ~2 s on Windows.
            # Wait briefly for the mock listener, then run all real HTTP checks.
            client = v3_host.Client
            def ready_client(port, *args, **kwargs):
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    with socket.socket() as probe:
                        probe.settimeout(.025)
                        if probe.connect_ex(('127.0.0.1', port)) == 0:
                            break
                return client(port, *args, **kwargs)
            self.enterContext(patch('v3_host.Client', ready_client))

        version=f'version: 1.1.0-dev (build 1, commit {COMMIT}) MOCK'
        fake_inspect=lambda host:(version,MOCK_SERVER_FLAGS)
        self.inspect_runner=patch('v3_runner.inspect_backend',side_effect=fake_inspect)
        self.inspect_runner.start(); self.addCleanup(self.inspect_runner.stop)
        self.inspect_v4=patch('v4_matrix.inspect_backend',side_effect=fake_inspect)
        self.inspect_v4.start(); self.addCleanup(self.inspect_v4.stop)

        real_command=v3_host.command
        def mock_command(host,profile,helptext,keypath,**kwargs):
            actual=real_command(host,profile,helptext,keypath,**kwargs)
            return [sys.executable,'-B',str(self.mock_script),*actual[1:]]
        self.command_patch=patch('v3_host.command',side_effect=mock_command)
        self.command_patch.start(); self.addCleanup(self.command_patch.stop)
    def run_quiet(self,p,d,**kw):
        with contextlib.redirect_stdout(io.StringIO()):return run_plan(p,self.host,d,allow_non_windows=True,timeout=30,**kw)
    def test_pilot_e2e_and_resume(self):
        p=pilot_plan(); d=self.d/'run'; st=self.run_quiet(p,d); self.assertEqual(st['status'],'FINISHED'); self.assertEqual([x['status'] for x in st['completed']],['PASS','PASS']); self.assertFalse(fast_local_port_open(self.host.port))
        pp,meta,prov,rs=read_run(d); self.assertEqual(len(rs),2)
        warm=rs[0]['workload_result']; self.assertTrue(warm['cache_reuse_90pct']); self.assertEqual(len(warm['steps']),4)
        self.assertEqual(rs[1]['workload_result']['quality']['hidden']['passed'],1000)
        before=(d/'state.json').read_bytes()
        st=self.run_quiet(p,d,resume=True); self.assertTrue(all(x['reused'] for x in st['completed'])); self.assertEqual(len(attempts(d,p['cases'][0])),1)
        self.assertEqual((d/'state.json').read_bytes(),before)
        from lab import bundle_run
        with contextlib.redirect_stdout(io.StringIO()): bundle_run(d,self.d/'results.zip')
        with zipfile.ZipFile(self.d/'results.zip') as z: self.assertIsNone(z.testzip()); self.assertIn('run/state.json',z.namelist())
        state_bytes=(d/'state.json').read_bytes()
        last_result=attempts(d,p['cases'][-1])[-1]/'result.json'
        archived=last_result.with_suffix('.hold')
        last_result.rename(archived)
        try:
            with patch('v3_runner.execute_case') as execute:
                with self.assertRaisesRegex(ValueError,'completed result missing'):
                    self.run_quiet(p,d,resume=True,retry_failed=True)
                execute.assert_not_called()
            self.assertEqual((d/'state.json').read_bytes(),state_bytes)
        finally:
            archived.rename(last_result)
        # Alter a raw artifact: no silent reuse.
        f=attempts(d,p['cases'][0])[0]/'warm-0'/'request.json'; f.write_text('{}')
        with self.assertRaises(ValueError):read_run(d)
    def test_pilot_pressure_profile_passes_and_records_guard_policy(self):
        self.mem.return_value={'total_ram_gib':32.0,'free_ram_gib':3.43,'commit_limit_gib':54.0,
                               'committed_gib':27.0,'commit_available_gib':27.0}
        self.mock_gpu['memory.free']=156; self.mock_gpu['memory.used']=11108
        p=pilot_plan(); d=self.d/'pressure-run'; st=self.run_quiet(p,d)
        self.assertEqual(st['status'],'FINISHED')
        _,meta,_,results=read_run(d)
        self.assertEqual(meta['memory_guard']['min_free_vram_mib'],28)
        self.assertEqual(meta['memory_guard']['min_free_ram_mib'],512)
        self.assertTrue(all(x['status']=='PASS' and x['memory']['memory_safe'] for x in results))
        self.assertTrue(all(x['memory']['min_vram_mib']==156 for x in results))
    def test_failure_then_resume(self):
        p=plan('screen',[case(Profile(),'cold','control'),case(Profile(k='q4_0'),'cold','failure')]); d=self.d/'failrun'
        with patch.dict(os.environ,{'QWEN_TEST_FAIL_K':'q4_0'}),self.assertRaises(RuntimeError): self.run_quiet(p,d)
        pp,meta,prov,rs=read_run(d); self.assertEqual([x['status'] for x in rs],['PASS','FAILED']); self.assertFalse(fast_local_port_open(self.host.port))
        state_before=(d/'state.json').read_bytes()
        with self.assertRaises(RuntimeError): self.run_quiet(p,d,resume=True)
        self.assertEqual((d/'state.json').read_bytes(),state_before)
        lost=attempts(d,p['cases'][1])[0]/'result.json'
        preserved=lost.with_suffix('.hold')
        lost.rename(preserved)
        try:
            with self.assertRaisesRegex(ValueError,'failed result missing'):
                self.run_quiet(p,d,resume=True,retry_failed=True)
            self.assertEqual((d/'state.json').read_bytes(),state_before)
        finally:
            preserved.rename(lost)
        st=self.run_quiet(p,d,resume=True,retry_failed=True); self.assertEqual([x['status'] for x in st['completed']],['PASS','PASS']); self.assertTrue(st['completed'][0]['reused']); self.assertEqual(len(attempts(d,p['cases'][1])),2)
    def test_no_takeover(self):
        with socket.socket() as s:
            s.bind(('127.0.0.1',self.host.guard_port));s.listen()
            with self.assertRaises(OwnershipError): self.run_quiet(pilot_plan(),self.d/'blocked')
            self.assertFalse((self.d/'blocked').exists())
    def test_reserved_production_port_still_blocks_runner(self):
        with patch('v3_host.port_open',side_effect=lambda port: port==18082):
            with self.assertRaisesRegex(OwnershipError,'protected server port 18082'):
                self.host.assert_exclusive()
    def test_probe_and_mtp_counters(self):
        p=probe_plan(Profile(mtp=1)); d=self.d/'probe'; st=self.run_quiet(p,d)
        self.assertEqual(st['completed'][0]['status'],'PASS')
        _,_,_,rs=read_run(d); ev=rs[0]['workload_result']['mtp_evidence']; self.assertTrue(ev['verified']); self.assertGreater(ev['accepted_tokens'],0)
    def test_v4_screen_allows_mtp3_only_with_fresh_capability_probe(self):
        caps=probe_capabilities(self.host)
        p=plan('v4-screen',[case(Profile(mtp=3),'cold','v4-mtp3',target=110000)],{
            'matrix_version':V4_SCHEMA,'capabilities':caps,'capabilities_sha256':caps['capabilities_sha256'],'allow_mtp3':True})
        d=self.d/'v4-mtp3'; st=self.run_quiet(p,d)
        self.assertEqual(st['status'],'FINISHED')
        _,_,_,rs=read_run(d)
        ev=rs[0]['workload_result']['mtp_evidence']
        self.assertTrue(ev['verified']); self.assertGreater(ev['accepted_tokens'],0)

    def test_v4_refuses_stale_backend_capability_probe_before_run(self):
        caps=probe_capabilities(self.host)
        caps['backend_help_sha256']='0'*64
        caps['capabilities_sha256']=digest({k:v for k,v in caps.items() if k!='capabilities_sha256'})
        p=plan('v4-screen',[case(Profile(),'cold','v4-stale',target=110000)],{
            'matrix_version':V4_SCHEMA,'capabilities':caps,'capabilities_sha256':caps['capabilities_sha256'],'allow_mtp3':False})
        d=self.d/'v4-stale'
        with self.assertRaises(ValueError): self.run_quiet(p,d)
        self.assertFalse(d.exists())
    def test_v4_combination_provenance_mismatch_stops_before_run_creation(self):
        caps=probe_capabilities(self.host)
        p=plan('v4-combination-screen',[case(Profile(),'cold','v4-provenance',target=110000)],{
            'matrix_version':V4_SCHEMA,'capabilities':caps,
            'capabilities_sha256':caps['capabilities_sha256'],'allow_mtp3':False,
            'source_provenance_sha256':'b'*64})
        d=self.d/'v4-provenance-mismatch'
        with patch('v3_runner.provenance',return_value={'provenance_sha256':'a'*64}), \
             patch('v3_runner.execute_case') as execute_case:
            with self.assertRaisesRegex(ValueError,'provenance does not match'):
                self.run_quiet(p,d)
        execute_case.assert_not_called()
        self.assertFalse(d.exists())
    def test_derived_validation_rejects_other_source_before_creating_run(self):
        p=plan('validate',[case(Profile(),'tools','holdout',seed=281,target=110000)],{
            'refinement_source':{'provenance_sha256':'b'*64,'plan_sha256':'c'*64}})
        d=self.d/'derived-mismatch'
        with patch('v3_runner.provenance',return_value={'provenance_sha256':'a'*64}), \
             patch('v3_runner.execute_case') as execute_case:
            with self.assertRaisesRegex(ValueError,'validation provenance differs'):
                self.run_quiet(p,d)
        execute_case.assert_not_called()
        self.assertFalse(d.exists())

    def test_finished_checkpoint_rejects_wrong_status_order_and_counts(self):
        p=pilot_plan()
        rows=[{'case':c,'status':'PASS'} for c in p['cases']]
        completed=[{'id':c['id'],'status':'PASS'} for c in p['cases']]
        state={'status':'FINISHED','completed':completed,'total':len(completed),'current':None}
        verify_resume_checkpoint(p,state,rows)
        for override in ({'total':len(completed)+1},{'current':{'id':completed[0]['id']}},
            {'completed':list(reversed(completed))},
            {'completed':[completed[0]|{'status':'FAILED'},*completed[1:]]}):
            with self.subTest(override=override),self.assertRaisesRegex(ValueError,'incomplete evidence'):
                verify_resume_checkpoint(p,state|override,rows)

    def test_final_warm_real_child(self):
        from v3_final import warm_ok
        p=plan('final',[case(Profile(mtp=1),'final-warm','final-test',seed=281,target=123000)])
        d=self.d/'final-warm'; st=self.run_quiet(p,d)
        self.assertEqual(st['completed'][0]['status'],'PASS')
        _,_,_,rs=read_run(d); self.assertTrue(warm_ok(rs[0])); self.assertEqual(rs[0]['workload_result']['steps'][-1]['output_tokens'],1536)
        st=self.run_quiet(p,d,resume=True); self.assertTrue(st['completed'][0]['reused'])
    def test_prelaunch_watchdog_stops_plan_before_second_case(self):
        for reason,sample in [('THERMAL_LIMIT',self.mock_gpu|{'temperature.gpu':91}),
                              ('TELEMETRY_LOST',OSError('no GPU sample'))]:
            with self.subTest(reason=reason):
                p=pilot_plan(); d=self.d/reason
                # Provenance reads GPU identity first, then OwnedServer checks readiness.
                with patch('v3_host.gpu_sample',side_effect=[self.mock_gpu,sample]), self.assertRaisesRegex(RuntimeError,'matrix stopped'):
                    self.run_quiet(p,d)
                _,_,_,results=read_run(d)
                self.assertEqual([(r['status'],r['reason_code']) for r in results],[('FAILED',reason)])
                self.assertFalse(attempts(d,p['cases'][1]))

    def test_memory_refusal(self):
        with patch('v3_host.system_memory',return_value={'total_ram_gib':32.0,'free_ram_gib':0.4}), \
             patch('v3_host.time.sleep'):
            p=probe_plan(); d=self.d/'low'; st=self.run_quiet(p,d)
        self.assertEqual(st['completed'][0]['status'],'SKIPPED_UNSAFE_MEMORY'); self.assertFalse(fast_local_port_open(self.host.port))
        self.assertFalse((attempts(d,p['cases'][0])[0]/'command.json').exists())
    def test_v2_pid_guard(self):
        pidfile=self.v2/'data'/'state'/'matrix-runner.pid'; pidfile.parent.mkdir(parents=True); pidfile.write_text(str(os.getpid()))
        with self.assertRaises(OwnershipError): self.host.assert_exclusive()
    def test_lock(self):
        with HostLock(self.d/'x.lock'):
            with self.assertRaises(OwnershipError):
                with HostLock(self.d/'x.lock'): pass
