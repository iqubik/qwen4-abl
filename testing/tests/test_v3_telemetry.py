import json, os, subprocess, sys, tempfile, time, unittest
from pathlib import Path
from unittest.mock import Mock, patch
from v3_host import (Host, OwnedServer, Profile, Telemetry, ThermalLimit,
                     TelemetryLost, UnsafeMemory, WindowsJob, gpu_sample,
                     log_evidence, pid_alive, run_capture)


class FakeClock:
    def __init__(self): self.value=0.
    def __call__(self): return self.value
    def advance(self,seconds): self.value+=seconds


class TelemetryAuditTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.clock=FakeClock(); self.abort=Mock(); self.host=Mock(spec=Host)
        self.host.min_free_ram_mib=512; self.host.min_free_vram_mib=28
        self.host.pressure_free_ram_mib=3072; self.host.pressure_free_vram_mib=192
        self.host.pressure_commit_available_mib=2048; self.host.memory_critical_samples=2; self.host.gpu_index=0
        self.host.memory_guard_config=Mock(return_value={'min_free_ram_mib':512,'min_free_vram_mib':28})
        self.gpu={'index':0,'name':'mock','uuid':'GPU-MOCK','memory.total':11264,
                  'memory.used':1264,'memory.free':10000,'utilization.gpu':0,
                  'temperature.gpu':83,'power.draw':100,'clocks.sm':1500,
                  'clocks.mem':5000,'driver_version':'mock'}
        self.telemetry=Telemetry(self.host,Path(self.tmp.name)/'telemetry.jsonl',lambda:None,
                                 self.abort,initial_gpu=self.gpu,clock=self.clock)
        self.telemetry.phase='inference'
        self.memory=patch('v3_host.system_memory',return_value={'free_ram_gib':10})
        self.process_memory=patch('v3_host.proc_memory',return_value={})
        self.memory.start(); self.process_memory.start()
        self.addCleanup(self.memory.stop); self.addCleanup(self.process_memory.stop)

    def sequence(self,*items):
        items=list(items)
        def sample(_host):
            value=items.pop(0)
            if isinstance(value,BaseException):
                if isinstance(value,subprocess.TimeoutExpired): self.clock.advance(float(value.timeout))
                raise value
            return value
        return patch('v3_host.gpu_sample',side_effect=sample)

    def test_close_wakes_telemetry_thread_during_interval_wait(self):
        t=Telemetry(self.host,Path(self.tmp.name)/'close-wake.jsonl',lambda:None,
                    self.abort,interval=2,initial_gpu=self.gpu)
        t.phase='inference'; self.addCleanup(t.close)
        with patch('v3_host.gpu_sample',return_value=self.gpu):
            t.start()
            self.assertTrue(t.phase_sampled.wait(2),'telemetry worker did not record its initial phase sample')
            started=time.monotonic(); t.close(); elapsed=time.monotonic()-started
        self.assertLess(elapsed,.5,'close waited for the telemetry interval instead of waking the worker')
        self.assertFalse(t.thread.is_alive())
        self.assertEqual(t.summary()['samples'],1)

    def test_write_failure_latches_watchdog_failure(self):
        blocker=Path(self.tmp.name)/'not-a-directory'; blocker.write_text('occupied')
        t=Telemetry(self.host,blocker/'telemetry.jsonl',lambda:None,self.abort,
                    initial_gpu=self.gpu,clock=self.clock)
        with self.sequence(self.gpu):
            with self.assertRaises(UnsafeMemory): t.sample()
        self.assertEqual(t.stop_code,'WATCHDOG_FAILURE'); self.assertEqual(t.summary()['samples'],0)

    def test_active_gap_is_fatal(self):
        with self.sequence(self.gpu,self.gpu):
            self.telemetry.sample(); self.clock.advance(40); self.telemetry.sample()
        self.assertEqual(self.telemetry.stop_code,'TELEMETRY_LOST')

    def test_86_to_89_celsius_is_recorded_without_stopping(self):
        readings=[]
        for temp in (85,86,87,88,89): readings.append(self.gpu|{'temperature.gpu':temp})
        with self.sequence(*readings):
            rows=[self.telemetry.sample() for _ in readings]
        self.assertFalse(rows[0]['temperature_attention'])
        self.assertTrue(rows[1]['temperature_attention']); self.assertTrue(rows[2]['temperature_attention'])
        self.assertTrue(rows[3]['temperature_warning']); self.assertTrue(rows[4]['temperature_warning'])
        self.assertIsNone(self.telemetry.hard_error)

    def test_fractional_thermal_limit_is_not_rounded_away(self):
        with self.sequence(self.gpu|{'temperature.gpu':90.5},self.gpu|{'temperature.gpu':90.5}):
            self.telemetry.sample()
            self.telemetry.sample()
        self.assertEqual(self.telemetry.stop_code, 'THERMAL_LIMIT')

    def test_missing_gpu_sample_does_not_reset_valid_low_vram_streak(self):
        with self.sequence(self.gpu|{'memory.free':27},RuntimeError('sensor'),self.gpu|{'memory.free':27}):
            self.telemetry.sample()
            gap=self.telemetry.sample()
            self.telemetry.sample()
        self.assertEqual(gap['low_vram_samples'], 1)
        self.assertEqual(self.telemetry.stop_code, 'MEMORY_GUARD')

    def test_single_90_sample_then_cooling_does_not_stop(self):
        with self.sequence(self.gpu|{'temperature.gpu':90},self.gpu|{'temperature.gpu':89}):
            self.telemetry.sample(); self.telemetry.sample()
        self.assertIsNone(self.telemetry.hard_error)

    def test_ready_transition_during_sample_entry_does_not_consume_two_ticks(self):
        t=self.telemetry
        t.phase='startup'
        starts=[]
        real_sample=t.sample
        def enter():
            if not starts: t.set_phase('ready')
            return real_sample()
        def gpu(_):
            starts.append(self.clock())
            self.clock.advance((.1,.1,.25,.1)[len(starts)-1])
            if len(starts)==4: t.stop.set()
            return self.gpu|{'temperature.gpu':89}
        def wait(delay):
            if t.wake.is_set(): return True
            self.clock.advance(delay)
            return False
        def immediate_thread(*,target,daemon):
            return Mock(start=target)
        with patch.object(t,'sample',side_effect=enter), patch.object(t.wake,'wait',side_effect=wait), \
             patch('v3_host.gpu_sample',side_effect=gpu), patch('v3_host.threading.Thread',side_effect=immediate_thread):
            t.start()
        self.assertEqual(starts,[0,5,10,15])
        self.assertIsNone(t.stop_code)

    def test_hot_gap_cannot_be_cleared_by_late_cool_sample(self):
        with self.sequence(self.gpu|{'temperature.gpu':90},self.gpu):
            self.telemetry.sample(); self.clock.advance(12); self.telemetry.sample()
        self.assertEqual(self.telemetry.stop_code,'TELEMETRY_LOST')
        self.assertEqual(self.telemetry.summary()['telemetry_status'],'STOPPED')

    def test_gpu_error_cannot_undo_a_terminal_stop(self):
        self.telemetry._fail('already stopped','THERMAL_LIMIT')
        with self.sequence(RuntimeError('mock sensor error')):
            row=self.telemetry.sample()
        self.assertEqual(row['telemetry_status'],'STOPPED')
        self.assertEqual(self.telemetry.stop_code,'THERMAL_LIMIT')

    def test_two_consecutive_valid_90_samples_stop(self):
        t=Telemetry(self.host,Path(self.tmp.name)/'hot.jsonl',lambda:None,self.abort,
                    initial_gpu=self.gpu|{'temperature.gpu':90},clock=self.clock)
        t.phase='inference'
        with self.sequence(self.gpu|{'temperature.gpu':90}): t.sample()
        self.assertEqual(t.stop_code,'THERMAL_LIMIT')

    def test_91_celsius_stops_on_one_valid_sample(self):
        with self.sequence(self.gpu|{'temperature.gpu':91}): self.telemetry.sample()
        self.assertEqual(self.telemetry.stop_code,'THERMAL_LIMIT')

    def test_single_timeout_at_83_does_not_sync_poll_or_abort(self):
        timeout=subprocess.TimeoutExpired('nvidia-smi',5)
        with self.sequence(timeout) as sample:
            row=self.telemetry.sample(); self.telemetry.guard()
        self.assertEqual(sample.call_count,1); self.assertEqual(row['gpu_error']['kind'],'timeout')
        self.assertIsNone(self.telemetry.hard_error); self.abort.assert_not_called()

    def test_multiple_timeouts_within_30_seconds_recover(self):
        timeout1=subprocess.TimeoutExpired('nvidia-smi',5); timeout2=subprocess.TimeoutExpired('nvidia-smi',5)
        with self.sequence(timeout1,timeout2,self.gpu) as sample:
            self.telemetry.sample(); self.telemetry.sample(); row=self.telemetry.sample(); self.telemetry.guard()
        self.assertEqual(sample.call_count,3); self.assertIn('gpu',row)
        self.assertIsNone(self.telemetry.hard_error); self.assertEqual(self.telemetry.telemetry_status,'HEALTHY')

    def test_long_loss_at_normal_temperature_stops_at_30_second_age(self):
        failures=[subprocess.TimeoutExpired('nvidia-smi',5) for _ in range(6)]
        with self.sequence(*failures):
            for _ in failures: self.telemetry.sample()
        self.assertEqual(self.telemetry.stop_code,'TELEMETRY_LOST')
        self.assertIn('30.0s',self.telemetry.hard_error)

    def test_late_valid_sample_does_not_clear_stale_telemetry_stop(self):
        self.clock.advance(30)
        with self.sequence(self.gpu|{'temperature.gpu':84}):
            row=self.telemetry.sample()
        self.assertEqual(self.telemetry.stop_code,'TELEMETRY_LOST')
        self.assertEqual(row['telemetry_status'],'STOPPED')
        self.assertEqual(self.telemetry.summary()['telemetry_status'],'STOPPED')

    def test_loss_at_89_celsius_stops_at_10_second_age(self):
        t=Telemetry(self.host,Path(self.tmp.name)/'warm.jsonl',lambda:None,self.abort,
                    initial_gpu=self.gpu|{'temperature.gpu':89},clock=self.clock)
        t.phase='inference'; timeout=subprocess.TimeoutExpired('nvidia-smi',5)
        with self.sequence(timeout,timeout): t.sample(); t.sample()
        self.assertEqual(t.stop_code,'TELEMETRY_LOST')

    def test_loss_after_90_celsius_stops_on_next_failed_sample(self):
        t=Telemetry(self.host,Path(self.tmp.name)/'hot-loss.jsonl',lambda:None,self.abort,
                    initial_gpu=self.gpu|{'temperature.gpu':90},clock=self.clock)
        t.phase='inference'
        with self.sequence(subprocess.TimeoutExpired('nvidia-smi',5)): t.sample()
        self.assertEqual(t.stop_code,'TELEMETRY_LOST')

    def test_invalid_temperature_is_degraded_and_fresh_sample_recovers(self):
        malformed=self.gpu|{'temperature.gpu':None}
        with self.sequence(malformed,self.gpu|{'temperature.gpu':84}):
            row=self.telemetry.sample(); self.assertEqual(row['gpu_error']['kind'],'command_or_data_error')
            recovered=self.telemetry.sample()
        self.assertIn('gpu',recovered); self.assertIsNone(self.telemetry.hard_error)

    def test_no_initial_sample_blocks_guard(self):
        t=Telemetry(self.host,Path(self.tmp.name)/'none.jsonl',lambda:None,self.abort,clock=self.clock)
        with self.assertRaises(UnsafeMemory): t.guard()
        self.assertEqual(t.stop_code,'TELEMETRY_LOST')

    @staticmethod
    def memory_row(ram_mib=8192,commit_mib=8192):
        return {'total_ram_gib':32,'free_ram_gib':ram_mib/1024,'commit_limit_gib':54,
                'committed_gib':46,'commit_available_gib':commit_mib/1024}

    def test_pilot_a_memory_is_pressure_and_does_not_fail(self):
        with patch('v3_host.system_memory',return_value=self.memory_row(3.43*1024)), \
             self.sequence(self.gpu|{'memory.free':156}):
            row=self.telemetry.sample(); self.telemetry.guard()
        self.assertEqual(row['memory_state'],'PRESSURE')
        self.assertIn('low_dedicated_vram',row['memory_pressure'])
        self.assertTrue(self.telemetry.summary()['memory_safe'])
        self.assertIsNone(self.telemetry.hard_error); self.abort.assert_not_called()

    def test_vram_100_mib_and_ram_1024_mib_is_pressure(self):
        with patch('v3_host.system_memory',return_value=self.memory_row(1024)), \
             self.sequence(self.gpu|{'memory.free':100}):
            row=self.telemetry.sample(); self.telemetry.guard()
        self.assertEqual(row['memory_state'],'PRESSURE'); self.assertTrue(row['memory_safe'])

    def test_vram_29_mib_is_above_critical_minimum(self):
        with self.sequence(self.gpu|{'memory.free':29}): row=self.telemetry.sample()
        self.assertEqual(row['memory_state'],'PRESSURE'); self.assertTrue(row['memory_safe'])
        self.assertIsNone(self.telemetry.hard_error)

    def test_ram_513_mib_is_above_critical_minimum(self):
        with patch('v3_host.system_memory',return_value=self.memory_row(513)):
            row=self.telemetry.sample()
        self.assertEqual(row['memory_state'],'PRESSURE'); self.assertTrue(row['memory_safe'])
        self.assertIsNone(self.telemetry.hard_error)

    def test_single_low_vram_sample_then_recovery_does_not_abort(self):
        with self.sequence(self.gpu|{'memory.free':27},self.gpu|{'memory.free':100}):
            first=self.telemetry.sample(); second=self.telemetry.sample(); self.telemetry.guard()
        self.assertEqual(first['memory_state'],'PRESSURE'); self.assertEqual(second['memory_state'],'PRESSURE')
        self.assertIsNone(self.telemetry.hard_error); self.abort.assert_not_called()

    def test_two_consecutive_low_vram_samples_trigger_critical(self):
        with self.sequence(self.gpu|{'memory.free':27},self.gpu|{'memory.free':27}):
            self.telemetry.sample(); row=self.telemetry.sample()
        self.assertEqual(row['memory_state'],'CRITICAL')
        self.assertEqual(self.telemetry.stop_code,'MEMORY_GUARD'); self.abort.assert_called_once()

    def test_single_low_ram_sample_then_recovery_does_not_abort(self):
        with patch('v3_host.system_memory',side_effect=[self.memory_row(511),self.memory_row(1024)]):
            with self.sequence(self.gpu,self.gpu):
                first=self.telemetry.sample(); second=self.telemetry.sample(); self.telemetry.guard()
        self.assertEqual(first['memory_state'],'PRESSURE'); self.assertEqual(second['memory_state'],'PRESSURE')
        self.assertIsNone(self.telemetry.hard_error); self.abort.assert_not_called()

    def test_two_consecutive_low_ram_samples_trigger_critical(self):
        with patch('v3_host.system_memory',return_value=self.memory_row(511)), self.sequence(self.gpu,self.gpu):
            self.telemetry.sample(); row=self.telemetry.sample()
        self.assertEqual(row['memory_state'],'CRITICAL')
        self.assertEqual(self.telemetry.stop_code,'MEMORY_GUARD'); self.abort.assert_called_once()

    def test_commit_exhaustion_is_critical_after_two_valid_samples(self):
        with patch('v3_host.system_memory',return_value=self.memory_row(8192,0)), self.sequence(self.gpu,self.gpu):
            first=self.telemetry.sample(); second=self.telemetry.sample()
        self.assertEqual(first['memory_state'],'PRESSURE'); self.assertEqual(second['memory_state'],'CRITICAL')
        self.assertIn('system_commit_exhausted',second['memory_critical_candidates'])
        self.assertEqual(self.telemetry.stop_code,'MEMORY_GUARD')

    def test_one_system_memory_sample_error_is_pressure_and_two_are_telemetry_loss(self):
        with patch('v3_host.system_memory',side_effect=[OSError('transient'),OSError('persistent')]), self.sequence(self.gpu,self.gpu):
            first=self.telemetry.sample(); second=self.telemetry.sample()
        self.assertEqual(first['memory_state'],'PRESSURE')
        self.assertEqual(self.telemetry.stop_code,'TELEMETRY_LOST')
        self.assertIn('telemetry failed twice',self.telemetry.hard_error)

    def test_cuda_oom_is_still_a_reported_hard_error(self):
        log=Path(self.tmp.name)/'oom.log'; log.write_text('CUDA error: out of memory\n',encoding='utf-8')
        evidence=log_evidence(log)
        self.assertFalse(evidence['no_reported_hard_error'])
        self.assertTrue(evidence['lines']['errors'])

    def test_memory_critical_actually_stops_owned_process(self):
        ready=Path(self.tmp.name)/'owned-child.ready'
        child="import pathlib,sys,time; pathlib.Path(sys.argv[1]).write_text('ready'); time.sleep(60)"
        proc=subprocess.Popen([sys.executable,'-c',child,str(ready)],stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                              creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name=='nt' else 0,
                              start_new_session=os.name!='nt')
        self.addCleanup(lambda: proc.wait(timeout=5))
        self.addCleanup(lambda: proc.kill() if proc.poll() is None else None)
        deadline=time.monotonic()+5
        while not ready.exists() and proc.poll() is None and time.monotonic()<deadline:
            time.sleep(.02)
        self.assertTrue(ready.exists(),f'owned child failed to become ready (exit code {proc.poll()})')
        self.assertIsNone(proc.poll(),'owned child exited before the memory guard test began')
        server=OwnedServer(Mock(spec=Host),Profile(),'unused',Path(self.tmp.name)/'critical-stop')
        server.proc=proc
        t=Telemetry(self.host,Path(self.tmp.name)/'critical-stop.jsonl',lambda:proc,server.abort,
                    initial_gpu=self.gpu,clock=self.clock); t.phase='inference'
        with patch('v3_host.system_memory',return_value=self.memory_row()), self.sequence(self.gpu|{'memory.free':27},self.gpu|{'memory.free':27}):
            t.sample(); t.sample()
        self.assertIsNotNone(proc.poll(),'critical memory only wrote a marker; owned test process is still alive')
        self.assertTrue(t.abort_confirmed); self.assertEqual(t.stop_code,'MEMORY_GUARD')

    def test_invalid_nvidia_smi_temperature_is_rejected(self):
        values=['0','mock','GPU-MOCK','11264','1264','10000','0','N/A','100','1500','5000','mock-driver']
        with patch('v3_host.run_capture',return_value=(','.join(values),'')):
            with self.assertRaisesRegex(RuntimeError,'temperature unavailable'):
                gpu_sample(self.host)

    def test_prelaunch_91_celsius_refuses_to_spawn_backend(self):
        host=self.host; host.assert_exclusive.return_value=None
        t=Path(self.tmp.name)/'prelaunch'
        server=OwnedServer(host,Profile(),'',t)
        with patch('v3_host.system_memory',return_value={'free_ram_gib':16}), \
             patch('v3_host.gpu_sample',return_value=self.gpu|{'temperature.gpu':91}), \
             patch('v3_host.subprocess.Popen') as popen:
            with self.assertRaises(ThermalLimit): server.start()
        popen.assert_not_called()

    def test_two_prelaunch_90_samples_stop_before_spawn_even_when_ram_recovers(self):
        hot = self.gpu | {'temperature.gpu': 90}
        healthy = {'free_ram_gib': 8, 'commit_available_gib': 8}
        for first in (healthy, healthy | {'free_ram_gib': 0.4}):
            with self.subTest(first_ram=first['free_ram_gib']):
                folder = Path(self.tmp.name) / f'prelaunch-pair-{first["free_ram_gib"]}'
                folder.mkdir()
                server = OwnedServer(self.host, Profile(), '', folder)
                with patch('v3_host.system_memory', side_effect=[first, healthy]), \
                     patch('v3_host.time.sleep'), self.sequence(hot, hot), \
                     patch('v3_host.subprocess.Popen') as popen:
                    with self.assertRaises(ThermalLimit):
                        server.start()
                popen.assert_not_called()
                evidence = json.loads((folder / 'prelaunch.json').read_text(encoding='utf-8'))
                self.assertEqual(evidence['stop_code'], 'THERMAL_LIMIT')
                self.assertEqual([x['gpu']['temperature.gpu'] for x in evidence['samples']], [90, 90])

    def test_prelaunch_90_then_cooling_can_continue_preparation(self):
        class ReachedKeySetup(Exception):
            pass
        folder = Path(self.tmp.name) / 'prelaunch-cooling'
        folder.mkdir()
        server = OwnedServer(self.host, Profile(), '', folder)
        with patch('v3_host.system_memory', return_value={'free_ram_gib': 8}), \
             patch('v3_host.time.sleep'), self.sequence(self.gpu | {'temperature.gpu': 90}, self.gpu | {'temperature.gpu': 89}), \
             patch('v3_host.tempfile.TemporaryDirectory', side_effect=ReachedKeySetup), \
             patch('v3_host.subprocess.Popen') as popen:
            with self.assertRaises(ReachedKeySetup):
                server.start()
        popen.assert_not_called()
        evidence = json.loads((folder / 'prelaunch.json').read_text(encoding='utf-8'))
        self.assertEqual([x['gpu']['temperature.gpu'] for x in evidence['samples']], [90, 89])

    def test_late_prelaunch_heat_requires_confirmation_before_spawn(self):
        folder=Path(self.tmp.name)/'late-heat'
        folder.mkdir()
        server=OwnedServer(self.host,Profile(),'',folder)
        hot=self.gpu|{'temperature.gpu':90.5}
        with patch('v3_host.system_memory',side_effect=[{'free_ram_gib':0.4},{'free_ram_gib':8},{'free_ram_gib':8}]), \
             patch('v3_host.time.sleep'), self.sequence(self.gpu,hot,hot), patch('v3_host.subprocess.Popen') as popen:
            with self.assertRaises(ThermalLimit):
                server.start()
        popen.assert_not_called()
        evidence=json.loads((folder/'prelaunch.json').read_text(encoding='utf-8'))
        self.assertEqual(len(evidence['samples']),3)

    def test_ready_sample_cannot_prove_memory_during_inference(self):
        self.telemetry.set_phase('ready')
        with self.sequence(self.gpu, RuntimeError('missing GPU sample'),self.gpu):
            self.telemetry.sample()
            self.telemetry.set_phase('inference')
            self.telemetry.sample()
            lost=self.telemetry.summary()
            self.assertFalse(lost['memory_safe'])
            self.assertEqual(lost['inference_memory_samples'],0)
            self.telemetry.sample()
            self.assertTrue(self.telemetry.summary()['memory_safe'])

    def test_gpu_rejects_wrong_index_and_free_above_total(self):
        for index,total,free in ((1,11264,10000),(0,200,800),(0,0,0)):
            with self.subTest(index=index,total=total,free=free):
                row=(f'{index}, GPU, UUID, {total}, 0, {free}, 0, 83, 100, 1500, 5000, mock','')
                with patch('v3_host.run_capture',return_value=row), self.assertRaises(RuntimeError):
                    gpu_sample(self.host)

    def test_cleanup_releases_resources_even_when_telemetry_and_wait_fail(self):
        server=OwnedServer(self.host,Profile(),'',Path(self.tmp.name))
        server.telemetry=Mock(); server.telemetry.close.side_effect=RuntimeError('telemetry failure')
        server.proc=Mock(); server.proc.wait.side_effect=subprocess.TimeoutExpired('fixture',10)
        server.job=Mock(); server.stdout=Mock(); server.stderr=Mock(); server.keydir=Mock()
        with patch.object(server,'abort',return_value=True), self.assertRaises(subprocess.TimeoutExpired):
            server.close()
        server.proc.kill.assert_called_once()
        server.job.close.assert_called_once()
        server.stdout.close.assert_called_once()
        server.stderr.close.assert_called_once()
        server.keydir.cleanup.assert_called_once()

    def test_owned_exit_detects_self_exit_even_with_zero_return_code(self):
        for code in (0,17):
            with self.subTest(code=code):
                server=OwnedServer(self.host,Profile(),'',Path(self.tmp.name))
                server.proc=Mock(); server.proc.poll.return_value=None
                server.telemetry=Mock(); server.job=Mock()
                server.telemetry.close.side_effect=lambda: setattr(server.proc.poll,'return_value',code)
                with patch('v3_host.port_open',return_value=False), self.assertRaisesRegex(RuntimeError,'before shutdown'):
                    server.__exit__(None,None,None)
                server.proc.wait.assert_called_once_with(timeout=10)
                server.job.close.assert_called_once()

    def test_invalid_memory_is_uncertainty_not_safe_or_low(self):
        bad=[{'free_ram_gib':10,'total_ram_gib':9},
             {'free_ram_gib':8,'commit_available_gib':2,'commit_limit_gib':1}]
        for i,row in enumerate(bad):
            folder=Path(self.tmp.name)/('invalid-memory-'+str(i)); folder.mkdir()
            server=OwnedServer(self.host,Profile(),'',folder)
            with self.subTest(row=row), patch('v3_host.system_memory',return_value=row), \
                 patch('v3_host.subprocess.Popen') as popen:
                with self.assertRaises(TelemetryLost): server.start()
                popen.assert_not_called()
            self.assertEqual(json.loads((folder/'prelaunch.json').read_text())['stop_code'],'TELEMETRY_LOST')

    def test_missing_initial_gpu_sample_refuses_to_spawn_backend(self):
        host=self.host; host.assert_exclusive.return_value=None
        server=OwnedServer(host,Profile(),'',Path(self.tmp.name)/'no-initial')
        with patch('v3_host.system_memory',return_value={'free_ram_gib':16}), \
             patch('v3_host.gpu_sample',side_effect=subprocess.TimeoutExpired('nvidia-smi',5)), \
             patch('v3_host.subprocess.Popen') as popen:
            with self.assertRaises(TelemetryLost): server.start()
        popen.assert_not_called()

    def test_timeout_kills_and_reaps_real_child_without_accumulation(self):
        for index in range(3):
            pidfile=Path(self.tmp.name)/f'child-{index}.pid'
            child="import os,pathlib,sys,time; pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); print('query-start',flush=True); print('query-diagnostic',file=sys.stderr,flush=True); time.sleep(60)"
            with self.assertRaises(subprocess.TimeoutExpired) as caught:
                run_capture([sys.executable,'-c',child,str(pidfile)],timeout=.2,separate_stderr=(index==0))
            if index==0:
                self.assertIn(b'query-start',caught.exception.output)
                self.assertIn(b'query-diagnostic',caught.exception.stderr)
            pid=int(pidfile.read_text(encoding='ascii'))
            deadline=time.monotonic()+3
            while pid_alive(pid) and time.monotonic()<deadline: time.sleep(.02)
            self.assertFalse(pid_alive(pid),f'timed-out query child {pid} survived')

    @unittest.skipUnless(os.name=='nt','Windows Job Object lifecycle is Windows-only')
    def test_job_close_kills_owned_runner_and_descendant(self):
        pidfile=Path(self.tmp.name)/'job-child.pid'
        child="import os,pathlib,sys,time; p=pathlib.Path(sys.argv[1]); tmp=p.with_suffix('.tmp'); tmp.write_text(str(os.getpid())); tmp.replace(p); time.sleep(60)"
        parent="import subprocess,sys,time; sys.stdin.readline(); subprocess.Popen([sys.executable,'-c',sys.argv[2],sys.argv[1]]); time.sleep(60)"
        unrelated=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'],stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                                   creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
        self.addCleanup(lambda: unrelated.wait(timeout=5))
        self.addCleanup(lambda: unrelated.kill() if unrelated.poll() is None else None)
        proc=subprocess.Popen([sys.executable,'-c',parent,str(pidfile),child],stdin=subprocess.PIPE,
                              stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                              creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
        self.addCleanup(lambda: proc.wait(timeout=5))
        self.addCleanup(lambda: proc.kill() if proc.poll() is None else None)
        self.addCleanup(proc.stdin.close)
        job=WindowsJob(proc)
        self.addCleanup(job.close)
        proc.stdin.close()  # Spawn the descendant only after job assignment.
        deadline=time.monotonic()+5
        while not pidfile.exists() and time.monotonic()<deadline: time.sleep(.02)
        self.assertTrue(pidfile.exists(),'owned child did not start')
        child_pid=int(pidfile.read_text(encoding='ascii'))
        self.assertTrue(pid_alive(child_pid),'descendant exited before job close')
        job.close()
        proc.wait(timeout=5)
        deadline=time.monotonic()+3
        while pid_alive(child_pid) and time.monotonic()<deadline: time.sleep(.02)
        self.assertFalse(pid_alive(child_pid),'Job Object close left an owned descendant alive')
        self.assertIsNone(unrelated.poll(),'closing the owned Job affected an unrelated process')

    @unittest.skipUnless(os.name=='nt','CTRL_BREAK lifecycle is Windows-only')
    def test_abort_falls_back_to_owned_handle_when_child_ignores_ctrl_break(self):
        unrelated=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'],stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                                   creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
        self.addCleanup(lambda: unrelated.wait(timeout=5))
        self.addCleanup(lambda: unrelated.kill() if unrelated.poll() is None else None)
        ready=Path(self.tmp.name)/'ignore-break-ready.txt'
        child="import pathlib,signal,sys,time; signal.signal(signal.SIGBREAK,signal.SIG_IGN); pathlib.Path(sys.argv[1]).write_text('ready'); time.sleep(60)"
        proc=subprocess.Popen([sys.executable,'-c',child,str(ready)],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
        self.addCleanup(lambda: proc.wait(timeout=5))
        self.addCleanup(lambda: proc.kill() if proc.poll() is None else None)
        deadline=time.monotonic()+5
        while not ready.exists() and time.monotonic()<deadline: time.sleep(.02)
        self.assertTrue(ready.exists(),'child did not install its CTRL_BREAK ignore handler')
        server=OwnedServer(Mock(spec=Host),Profile(),'unused',Path(self.tmp.name)/'abort')
        server.proc=proc
        started=time.monotonic()
        server.abort('THERMAL_LIMIT','test termination')
        self.assertGreaterEqual(time.monotonic()-started,2.8,'fallback test did not wait for graceful termination timeout')
        self.assertIsNotNone(proc.poll(),'ignored CTRL_BREAK did not fall back to process-handle termination')
        self.assertEqual(server.abort_reason,{'code':'THERMAL_LIMIT','detail':'test termination'})
        self.assertIsNone(unrelated.poll(),'owned-process abort affected an unrelated process')
