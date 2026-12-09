import contextlib, io, os, socket, sys, tempfile, unittest, zipfile
from pathlib import Path
from unittest.mock import patch
from v3_core import *
from v3_host import *
from v3_runner import *
from v3_planner import pilot_plan,probe_plan
from v3_report import report


def free_port():
    with socket.socket() as s: s.bind(('127.0.0.1',0)); return s.getsockname()[1]

@unittest.skipUnless(os.name=='posix','process integration fixture uses POSIX executable wrapper; Windows target requires live pilot')
class RunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup); self.d=Path(self.tmp.name)
        self.vendor=self.d/'vendor'; self.vendor.mkdir(); self.v2=self.d/'v2'; self.v2.mkdir()
        exe=self.d/'fake-server'; root=Path(__file__).resolve().parents[2]; source=(root/'testing'/'harness'/'mock_server.py').resolve()
        exe.write_text(f'#!{sys.executable} -B\nimport runpy\nrunpy.run_path({str(source)!r},run_name="__main__")\n'); exe.chmod(0o755)
        nvsmi=self.d/'fake-nvidia-smi'; nvsmi.write_text('#!/bin/sh\necho "0, GTX MOCK, GPU-MOCK, 11264, 1024, 10240, 0, 40, 20, 1000, 1000, mock-driver"\n'); nvsmi.chmod(0o755)
        for n in ('a.gguf','b.gguf'): (self.d/n).write_bytes(n.encode())
        self.host=Host(str(exe),str(self.d/'a.gguf'),str(self.d/'b.gguf'),str(self.vendor),str(self.v2),port=free_port(),guard_port=free_port(),nvidia_smi=str(nvsmi))
        lab_dir=root/'lab'/'dev1'; harness_dir=root/'testing'/'harness'
        pythonpath=os.pathsep.join([str(lab_dir),str(harness_dir),os.environ.get('PYTHONPATH','')])
        self.env=patch.dict(os.environ,{'PYTHONPATH':pythonpath}); self.env.start(); self.addCleanup(self.env.stop)
        self.mem=patch('v3_host.system_memory',return_value={'total_ram_gib':32.0,'free_ram_gib':16.0,'commit_limit_gib':54.0}); self.mem.start(); self.addCleanup(self.mem.stop)
    def run_quiet(self,p,d,**kw):
        with contextlib.redirect_stdout(io.StringIO()):return run_plan(p,self.host,d,allow_non_windows=True,timeout=30,**kw)
    def test_pilot_e2e_and_resume(self):
        p=pilot_plan(); d=self.d/'run'; st=self.run_quiet(p,d); self.assertEqual(st['status'],'FINISHED'); self.assertEqual([x['status'] for x in st['completed']],['PASS','PASS']); self.assertFalse(port_open(self.host.port))
        pp,meta,prov,rs=read_run(d); self.assertEqual(len(rs),2)
        warm=rs[0]['workload_result']; self.assertTrue(warm['cache_reuse_90pct']); self.assertEqual(len(warm['steps']),4)
        self.assertEqual(rs[1]['workload_result']['quality']['hidden']['passed'],1000)
        st=self.run_quiet(p,d,resume=True); self.assertTrue(all(x['reused'] for x in st['completed'])); self.assertEqual(len(attempts(d,p['cases'][0])),1)
        from lab import bundle_run
        with contextlib.redirect_stdout(io.StringIO()): bundle_run(d,self.d/'results.zip')
        with zipfile.ZipFile(self.d/'results.zip') as z: self.assertIsNone(z.testzip()); self.assertIn('run/state.json',z.namelist())
        # Alter a raw artifact: no silent reuse.
        f=attempts(d,p['cases'][0])[0]/'warm-0'/'request.json'; f.write_text('{}')
        with self.assertRaises(ValueError):read_run(d)
    def test_failure_then_resume(self):
        p=plan('screen',[case(Profile(),'cold','control'),case(Profile(k='q4_0'),'cold','failure')]); d=self.d/'failrun'
        with patch.dict(os.environ,{'QWEN_TEST_FAIL_K':'q4_0'}),self.assertRaises(RuntimeError): self.run_quiet(p,d)
        pp,meta,prov,rs=read_run(d); self.assertEqual([x['status'] for x in rs],['PASS','FAILED']); self.assertFalse(port_open(self.host.port))
        with self.assertRaises(RuntimeError): self.run_quiet(p,d,resume=True)
        st=self.run_quiet(p,d,resume=True,retry_failed=True); self.assertEqual([x['status'] for x in st['completed']],['PASS','PASS']); self.assertTrue(st['completed'][0]['reused']); self.assertEqual(len(attempts(d,p['cases'][1])),2)
    def test_no_takeover(self):
        with socket.socket() as s:
            s.bind(('127.0.0.1',self.host.guard_port));s.listen()
            with self.assertRaises(OwnershipError): self.run_quiet(pilot_plan(),self.d/'blocked')
            self.assertFalse((self.d/'blocked').exists())
    def test_probe_and_mtp_counters(self):
        p=probe_plan(Profile(mtp=1)); d=self.d/'probe'; st=self.run_quiet(p,d)
        self.assertEqual(st['completed'][0]['status'],'PASS')
        _,_,_,rs=read_run(d); ev=rs[0]['workload_result']['mtp_evidence']; self.assertTrue(ev['verified']); self.assertGreater(ev['accepted_tokens'],0)
    def test_final_warm_real_child(self):
        from v3_final import warm_ok
        p=plan('final',[case(Profile(mtp=1),'final-warm','final-test',seed=281,target=123000)])
        d=self.d/'final-warm'; st=self.run_quiet(p,d)
        self.assertEqual(st['completed'][0]['status'],'PASS')
        _,_,_,rs=read_run(d); self.assertTrue(warm_ok(rs[0])); self.assertEqual(rs[0]['workload_result']['steps'][-1]['output_tokens'],1536)
        st=self.run_quiet(p,d,resume=True); self.assertTrue(st['completed'][0]['reused'])
    def test_memory_refusal(self):
        with patch('v3_host.system_memory',return_value={'total_ram_gib':32.0,'free_ram_gib':1.5}):
            p=probe_plan(); d=self.d/'low'; st=self.run_quiet(p,d)
        self.assertEqual(st['completed'][0]['status'],'SKIPPED_UNSAFE_MEMORY'); self.assertFalse(port_open(self.host.port))
        self.assertFalse((attempts(d,p['cases'][0])[0]/'command.json').exists())
    def test_v2_pid_guard(self):
        pidfile=self.v2/'data'/'state'/'matrix-runner.pid'; pidfile.parent.mkdir(parents=True); pidfile.write_text(str(os.getpid()))
        with self.assertRaises(OwnershipError): self.host.assert_exclusive()
    def test_lock(self):
        with HostLock(self.d/'x.lock'):
            with self.assertRaises(OwnershipError):
                with HostLock(self.d/'x.lock'): pass
