"""Isolated llama-server ownership, Windows memory/awake guard and evidence collection.
Never adopts or kills an existing process. The only process that may be terminated is our Popen child.
"""
from __future__ import annotations
import contextlib, csv, ctypes, dataclasses, io, json, os, platform, re, secrets, shutil, signal, socket, subprocess, tempfile, threading, time
from pathlib import Path, PureWindowsPath
from v3_core import *
from v3_api import Client, ProtocolError

class UnsafeMemory(RuntimeError): pass
class ThermalLimit(UnsafeMemory): stop_code='THERMAL_LIMIT'
class TelemetryLost(UnsafeMemory): stop_code='TELEMETRY_LOST'
class Unsupported(RuntimeError): pass
class OwnershipError(RuntimeError): pass
class CommandError(RuntimeError):
    def __init__(self,command,returncode,stdout,stderr):
        self.command=command; self.returncode=returncode; self.stdout=stdout; self.stderr=stderr
        super().__init__(f'{Path(str(command[0])).name} exited {returncode}: stdout={stdout[-1000:]} stderr={stderr[-1000:]}')


def port_open(port):
    with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as s:
        s.settimeout(.3)
        return s.connect_ex(('127.0.0.1',port))==0


def pid_alive(pid):
    if type(pid) is not int or pid<=0: return False
    if os.name=='nt':
        k=ctypes.WinDLL('kernel32',use_last_error=True)
        k.OpenProcess.argtypes=[ctypes.c_uint32,ctypes.c_int,ctypes.c_uint32]; k.OpenProcess.restype=ctypes.c_void_p
        k.WaitForSingleObject.argtypes=[ctypes.c_void_p,ctypes.c_uint32]; k.WaitForSingleObject.restype=ctypes.c_uint32
        k.CloseHandle.argtypes=[ctypes.c_void_p]; k.CloseHandle.restype=ctypes.c_int
        h=k.OpenProcess(0x00100000,False,pid)
        if not h: return ctypes.get_last_error()!=87  # access denied/unknown: fail closed
        try: return k.WaitForSingleObject(h,0)!=0
        finally: k.CloseHandle(h)
    try: os.kill(pid,0); return True
    except ProcessLookupError: return False
    except PermissionError: return True


@dataclasses.dataclass(frozen=True)
class Host:
    server: str
    shard1: str
    shard2: str
    vendor: str
    v2_root: str
    expected_commit: str=COMMIT
    port: int=18083
    guard_port: int=18082
    gpu_index: int=0
    nvidia_smi: str='nvidia-smi'
    min_free_ram_mib: int=512
    min_free_vram_mib: int=28
    pressure_free_ram_mib: int=3072
    pressure_free_vram_mib: int=192
    pressure_commit_available_mib: int=2048
    memory_critical_samples: int=2
    def __post_init__(self):
        for k in ('server','shard1','shard2','vendor','v2_root','nvidia_smi'):
            if not isinstance(getattr(self,k),str) or not getattr(self,k): raise ValueError('host path '+k)
        if not isinstance(self.expected_commit,str) or not re.fullmatch(r'[0-9a-fA-F]{7,40}',self.expected_commit): raise ValueError('expected_commit must be exact hex commit prefix')
        if type(self.port) is not int or type(self.guard_port) is not int or not (1024<=self.port<=65535 and 1024<=self.guard_port<=65535 and self.port!=self.guard_port): raise ValueError('invalid isolated/guard port')
        if self.port in (18081,18082): raise ValueError('lab port cannot be a reserved production port')
        if type(self.gpu_index) is not int or not 0<=self.gpu_index<=15: raise ValueError('GPU index')
        if type(self.min_free_ram_mib) is not int or self.min_free_ram_mib<1: raise ValueError('min_free_ram_mib must be a positive integer')
        if type(self.min_free_vram_mib) is not int or self.min_free_vram_mib<1: raise ValueError('min_free_vram_mib must be a positive integer')
        if type(self.pressure_free_ram_mib) is not int or self.pressure_free_ram_mib<self.min_free_ram_mib: raise ValueError('pressure_free_ram_mib must be >= min_free_ram_mib')
        if type(self.pressure_free_vram_mib) is not int or self.pressure_free_vram_mib<self.min_free_vram_mib: raise ValueError('pressure_free_vram_mib must be >= min_free_vram_mib')
        if type(self.pressure_commit_available_mib) is not int or self.pressure_commit_available_mib<0: raise ValueError('pressure_commit_available_mib must be a non-negative integer')
        if type(self.memory_critical_samples) is not int or self.memory_critical_samples<2: raise ValueError('memory_critical_samples must be at least 2')
    def memory_guard_config(self):
        return {k:getattr(self,k) for k in ('min_free_ram_mib','min_free_vram_mib','pressure_free_ram_mib','pressure_free_vram_mib','pressure_commit_available_mib','memory_critical_samples')}
    @classmethod
    def default(cls, project_root=None):
        """Build the historical Dev1 host pinned to the original LM Studio backend."""
        root = Path(project_root or Path(__file__).resolve().parents[2]).resolve()
        config = root / 'config' / 'qwen4.psd1'
        if not config.is_file():
            raise ValueError(f'project config not found: {config}')
        text = config.read_text(encoding='utf-8-sig')

        def values(name):
            return re.findall(r'^[ \t]*' + re.escape(name) + r'[ \t]*=[ \t]*"([^"]*)"[ \t]*$', text, re.M)

        def value(name):
            found = values(name)
            if len(found) != 1:
                raise ValueError(f'{name} missing from {config}')
            raw = re.sub(r'%([^%]+)%', lambda m: os.environ.get(m.group(1), m.group(0)), found[0])
            if re.search(r'%[^%]+%', raw):
                raise ValueError(f'unresolved environment variable in {name}: {raw}')
            return raw

        lm_backend, lm_vendor = values('LMStudioBackendDirectory'), values('LMStudioCudaVendorDirectory')
        if lm_backend or lm_vendor:
            if len(lm_backend) != 1 or len(lm_vendor) != 1:
                raise ValueError(f'LM Studio backend configuration is incomplete in {config}')
            backend, vendor = value('LMStudioBackendDirectory'), value('LMStudioCudaVendorDirectory')
        else:
            # Compatibility for project configs that predate backend selection.
            backend, vendor = value('BackendDirectory'), value('CudaVendorDirectory')
        model_dir = value('ModelDirectory')
        shard1, shard2 = value('Shard1'), value('Shard2')
        if PureWindowsPath(shard1).name != shard1 or PureWindowsPath(shard2).name != shard2 or shard1 == shard2:
            raise ValueError('invalid GGUF shard names in project config')

        def join_config_path(base, *parts):
            windows_path = PureWindowsPath(base)
            if windows_path.is_absolute():
                return str(windows_path.joinpath(*parts))
            local_path = Path(base.replace('\\', os.sep)).expanduser()
            if not local_path.is_absolute():
                local_path = root / local_path
            return str(local_path.joinpath(*parts).resolve())

        return cls(join_config_path(backend, 'llama-server.exe'),
                   join_config_path(model_dir, shard1), join_config_path(model_dir, shard2),
                   join_config_path(vendor), str(root))
    def verify_paths(self):
        for name in ('server','shard1','shard2'):
            p=Path(getattr(self,name))
            if not p.is_absolute() or not p.is_file(): raise ValueError(f'{name} missing or not absolute: {p}')
            if os.name=='nt' and name in ('shard1','shard2'):
                expected_size={'shard1':20516282464,'shard2':11520258240}[name]
                expected_suffix={'shard1':'00001-of-00002.gguf','shard2':'00002-of-00002.gguf'}[name]
                if p.stat().st_size!=expected_size or not p.name.endswith(expected_suffix): raise ValueError(f'{name} does not match the recorded SC117 UD-IQ4_XS shard size/name')
        if Path(self.shard1).resolve()==Path(self.shard2).resolve(): raise ValueError('shards must be distinct')
        if Path(self.shard1).parent.resolve()!=Path(self.shard2).parent.resolve(): raise ValueError('shards must be colocated')
        for name in ('vendor','v2_root'):
            p=Path(getattr(self,name))
            if not p.is_absolute() or not p.is_dir(): raise ValueError(f'{name} missing or not absolute: {p}')
    def env(self):
        # Do not let inherited llama.cpp/GGML/CUDA knobs silently alter the experimental profile.
        env={k:v for k,v in os.environ.items() if not k.upper().startswith(('LLAMA_','GGML_','CUDA_'))}
        inherited=[]
        for entry in env.get('PATH','').split(os.pathsep):
            normalized=entry.replace('/','\\').casefold()
            if '\\.lmstudio\\extensions\\backends\\' in normalized or '\\backends\\upstream\\' in normalized:
                continue
            if entry: inherited.append(entry)
        env['PATH']=os.pathsep.join((str(Path(self.vendor).resolve()),str(Path(self.server).resolve().parent),*inherited))
        env['CUDA_VISIBLE_DEVICES']=str(self.gpu_index)
        return env
    def assert_exclusive(self,*,check_own_port=True):
        for port in sorted({18081,18082,self.guard_port}):
            if port_open(port): raise OwnershipError(f'protected server port {port} is active; stop it manually before v3')
        root=Path(self.v2_root)
        pidfiles=(root/'data'/'state'/'server.pid', root/'data'/'state'/'matrix-runner.pid', root/'matrix-runner.pid')
        for pidfile in pidfiles:
            if not os.path.lexists(pidfile): continue
            try:
                if pidfile.is_symlink() or pidfile.is_junction(): raise ValueError('PID file is a link')
                raw_pid=pidfile.read_text(encoding='utf-8-sig').strip()
                if not re.fullmatch(r'[0-9]{1,10}',raw_pid): raise ValueError('invalid process ID')
                pid=int(raw_pid)
                if not 1<=pid<=2147483647: raise ValueError('PID is out of range')
            except (ValueError,OSError) as exc: raise OwnershipError(f'cannot verify PID file {pidfile.name}') from exc
            if pid_alive(pid): raise OwnershipError(f'protected {pidfile.name} PID {pid} is alive; refusing to compete')
        if check_own_port and port_open(self.port): raise OwnershipError(f'lab port {self.port} already occupied; never adopting it')


def run_capture(args,env=None,timeout=30,*,separate_stderr=False):
    command=[str(x) for x in args]
    p=subprocess.run(command,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE if separate_stderr else subprocess.STDOUT,timeout=timeout,check=False)
    stdout=p.stdout.decode('utf-8',errors='replace'); stderr=p.stderr.decode('utf-8',errors='replace') if separate_stderr else ''
    if p.returncode:
        if separate_stderr: raise CommandError(command,p.returncode,stdout,stderr)
        raise RuntimeError(f'{Path(str(args[0])).name} exited {p.returncode}: {stdout[-1000:]}')
    return (stdout,stderr) if separate_stderr else stdout


GPU_FIELDS=('index','name','uuid','memory.total','memory.used','memory.free','utilization.gpu','temperature.gpu','power.draw','clocks.sm','clocks.mem','driver_version')
GPU_SAMPLE_TIMEOUT_SECONDS=5
GPU_SAMPLE_INTERVAL_SECONDS=5


def gpu_sample(host):
    raw,_=run_capture([host.nvidia_smi,'-i',str(host.gpu_index),'--query-gpu='+','.join(GPU_FIELDS),'--format=csv,noheader,nounits'],timeout=GPU_SAMPLE_TIMEOUT_SECONDS,separate_stderr=True)
    rows=list(csv.reader(io.StringIO(raw)))
    if len(rows)!=1 or len(rows[0])!=len(GPU_FIELDS): raise RuntimeError('unexpected nvidia-smi GPU sample')
    out=dict(zip(GPU_FIELDS,[x.strip() for x in rows[0]]))
    for key in GPU_FIELDS:
        if key in ('name','uuid','driver_version'): continue
        try: v=float(out[key]); out[key]=v if number(v) else None
        except ValueError: out[key]=None
    if not number(out['index']) or out['index'] != host.gpu_index:
        raise RuntimeError('nvidia-smi returned a different GPU index')
    total, free, used = (out[k] for k in ('memory.total','memory.free','memory.used'))
    if not number(total) or total <= 0 or not number(free) or not 0 <= free <= total:
        raise RuntimeError('GPU free/total memory unavailable or outside physical bounds')
    if number(used) and not 0 <= used <= total:
        raise RuntimeError('GPU used memory outside physical bounds')
    if not number(out['temperature.gpu']) or not 0<=out['temperature.gpu']<=125: raise RuntimeError('GPU temperature unavailable or invalid')
    return out


def system_memory():
    if os.name=='nt':
        class MEM(ctypes.Structure):
            _fields_=[('dwLength',ctypes.c_uint32),('dwMemoryLoad',ctypes.c_uint32)]+[(x,ctypes.c_uint64) for x in ('ullTotalPhys','ullAvailPhys','ullTotalPageFile','ullAvailPageFile','ullTotalVirtual','ullAvailVirtual','ullAvailExtendedVirtual')]
        k=ctypes.WinDLL('kernel32',use_last_error=True); m=MEM(); m.dwLength=ctypes.sizeof(MEM)
        k.GlobalMemoryStatusEx.argtypes=[ctypes.POINTER(MEM)]; k.GlobalMemoryStatusEx.restype=ctypes.c_int
        if not k.GlobalMemoryStatusEx(ctypes.byref(m)): raise OSError('GlobalMemoryStatusEx failed')
        # PageFile here is Windows commit availability, NOT pagefile usage on disk.
        out={'total_ram_gib':m.ullTotalPhys/2**30,'free_ram_gib':m.ullAvailPhys/2**30,'commit_limit_gib':m.ullTotalPageFile/2**30,'commit_available_gib':m.ullAvailPageFile/2**30,'memory_load_pct':m.dwMemoryLoad}
        class PERF(ctypes.Structure):
            _fields_=[('cb',ctypes.c_uint32)]+[(x,ctypes.c_size_t) for x in ('CommitTotal','CommitLimit','CommitPeak','PhysicalTotal','PhysicalAvailable','SystemCache','KernelTotal','KernelPaged','KernelNonpaged','PageSize')]+[(x,ctypes.c_uint32) for x in ('HandleCount','ProcessCount','ThreadCount')]
        perf=PERF(); perf.cb=ctypes.sizeof(PERF); ps=ctypes.WinDLL('psapi',use_last_error=True)
        ps.GetPerformanceInfo.argtypes=[ctypes.POINTER(PERF),ctypes.c_uint32]; ps.GetPerformanceInfo.restype=ctypes.c_int
        if ps.GetPerformanceInfo(ctypes.byref(perf),perf.cb):
            committed=perf.CommitTotal*perf.PageSize/2**30; limit=perf.CommitLimit*perf.PageSize/2**30
            out.update(committed_gib=committed,commit_limit_gib=limit,commit_available_gib=max(0.,limit-committed),commit_peak_gib=perf.CommitPeak*perf.PageSize/2**30)
        return out
    data={}
    for line in Path('/proc/meminfo').read_text().splitlines():
        if ':' in line:
            k,v=line.split(':',1); data[k]=int(v.split()[0])
    limit=data.get('CommitLimit',0)/2**20; committed=data.get('Committed_AS',0)/2**20
    return {'total_ram_gib':data['MemTotal']/2**20,'free_ram_gib':data['MemAvailable']/2**20,
            'commit_limit_gib':limit,'committed_gib':committed,'commit_available_gib':max(0.,limit-committed)}


def checked_system_memory():
    row=system_memory()
    for field,total in (('free_ram_gib','total_ram_gib'),('commit_available_gib','commit_limit_gib')):
        value,limit=row.get(field),row.get(total)
        if field=='commit_available_gib' and value is None:
            continue  # Старые экземпляры фиксируют только физическую память.
        if (not number(value) or value<0 or (limit is not None and
                (not number(limit) or limit<=0 or value>limit))):
            raise ValueError(f'impossible memory telemetry: {field}')
    return row


def proc_memory(proc):
    if proc is None or proc.poll() is not None: return {}
    if os.name=='nt':
        class PMC(ctypes.Structure):
            _fields_=[('cb',ctypes.c_uint32),('PageFaultCount',ctypes.c_uint32)]+[(x,ctypes.c_size_t) for x in ('PeakWorkingSetSize','WorkingSetSize','QuotaPeakPagedPoolUsage','QuotaPagedPoolUsage','QuotaPeakNonPagedPoolUsage','QuotaNonPagedPoolUsage','PagefileUsage','PeakPagefileUsage','PrivateUsage')]
        ps=ctypes.WinDLL('psapi',use_last_error=True); m=PMC(); m.cb=ctypes.sizeof(PMC)
        ps.GetProcessMemoryInfo.argtypes=[ctypes.c_void_p,ctypes.POINTER(PMC),ctypes.c_uint32]; ps.GetProcessMemoryInfo.restype=ctypes.c_int
        if ps.GetProcessMemoryInfo(ctypes.c_void_p(int(proc._handle)),ctypes.byref(m),m.cb):
            return {'working_set_gib':m.WorkingSetSize/2**30,'private_gib':m.PrivateUsage/2**30,'page_faults_total':m.PageFaultCount}
        return {'process_memory_unavailable':True}
    try:
        vals={k:v.strip() for k,v in (line.split(':',1) for line in Path(f'/proc/{proc.pid}/status').read_text().splitlines() if ':' in line)}
        return {'working_set_gib':int(vals['VmRSS'].split()[0])/2**20}
    except (OSError,KeyError,ValueError): return {'process_memory_unavailable':True}


class HostLock:
    def __init__(self,path): self.path=Path(path); self.f=None
    def __enter__(self):
        self.path.parent.mkdir(parents=True,exist_ok=True); self.f=self.path.open('a+b')
        try:
            if self.path.stat().st_size==0: self.f.write(b'0'); self.f.flush()
            self.f.seek(0)
            if os.name=='nt':
                import msvcrt; msvcrt.locking(self.f.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl; fcntl.flock(self.f.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError as exc:
            self.f.close(); self.f=None; raise OwnershipError('another v3 runner holds the lab lock') from exc
        return self
    def __exit__(self,*args):
        if self.f:
            self.f.close()  # OS releases lock even on process crash



@contextlib.contextmanager
def windows_server_operation_guard(project_root):
    if os.name!='nt':
        yield
        return
    directory=Path(project_root)/'data'/'state'
    directory.mkdir(parents=True,exist_ok=True)
    # Windows проверяет совместимость ShareMode при открытии. Держим оба файла
    # открытыми на чтение и запись, но не меняем токены PowerShell.
    with contextlib.ExitStack() as locks:
        try:
            for name in ('server-operation-child.lock','server-operation.lock'):
                path=directory/name
                if path.is_symlink() or path.is_junction():
                    raise OSError('server operation lock is a link')
                locks.enter_context(path.open('a+b'))
        except OSError as exc:
            raise OwnershipError('another Qwen4 server operation is in progress or its lock cannot be verified') from exc
        yield

class Awake:
    def __enter__(self):
        self.k=None
        if os.name=='nt':
            self.k=ctypes.WinDLL('kernel32',use_last_error=True)
            self.k.SetThreadExecutionState.argtypes=[ctypes.c_uint32]; self.k.SetThreadExecutionState.restype=ctypes.c_uint32
            if not self.k.SetThreadExecutionState(0x80000001): raise RuntimeError('could not inhibit Windows sleep')
        return self
    def __exit__(self,*args):
        if self.k: self.k.SetThreadExecutionState(0x80000000)


class WindowsJob:
    """Kill-on-close Job object. Refuse unattended Windows launch if it cannot be assigned."""
    def __init__(self,proc):
        self.k=None; self.h=None
        if os.name!='nt': return
        k=ctypes.WinDLL('kernel32',use_last_error=True); self.k=k
        k.CreateJobObjectW.argtypes=[ctypes.c_void_p,ctypes.c_wchar_p]; k.CreateJobObjectW.restype=ctypes.c_void_p
        k.SetInformationJobObject.argtypes=[ctypes.c_void_p,ctypes.c_int,ctypes.c_void_p,ctypes.c_uint32]; k.SetInformationJobObject.restype=ctypes.c_int
        k.AssignProcessToJobObject.argtypes=[ctypes.c_void_p,ctypes.c_void_p]; k.AssignProcessToJobObject.restype=ctypes.c_int
        k.CloseHandle.argtypes=[ctypes.c_void_p]; k.CloseHandle.restype=ctypes.c_int
        class BASIC(ctypes.Structure):
            _fields_=[('PerProcessUserTimeLimit',ctypes.c_int64),('PerJobUserTimeLimit',ctypes.c_int64),('LimitFlags',ctypes.c_uint32),('MinimumWorkingSetSize',ctypes.c_size_t),('MaximumWorkingSetSize',ctypes.c_size_t),('ActiveProcessLimit',ctypes.c_uint32),('Affinity',ctypes.c_size_t),('PriorityClass',ctypes.c_uint32),('SchedulingClass',ctypes.c_uint32)]
        class IO(ctypes.Structure): _fields_=[(x,ctypes.c_uint64) for x in ('ReadOperationCount','WriteOperationCount','OtherOperationCount','ReadTransferCount','WriteTransferCount','OtherTransferCount')]
        class EXT(ctypes.Structure): _fields_=[('BasicLimitInformation',BASIC),('IoInfo',IO)]+[(x,ctypes.c_size_t) for x in ('ProcessMemoryLimit','JobMemoryLimit','PeakProcessMemoryUsed','PeakJobMemoryUsed')]
        h=k.CreateJobObjectW(None,None)
        if not h: raise OSError('CreateJobObjectW failed')
        self.h=h; e=EXT(); e.BasicLimitInformation.LimitFlags=0x2000
        if not k.SetInformationJobObject(h,9,ctypes.byref(e),ctypes.sizeof(e)) or not k.AssignProcessToJobObject(h,ctypes.c_void_p(int(proc._handle))):
            err=ctypes.get_last_error(); self.close(); raise OSError(err,'cannot assign owned process to kill-on-close Job')
    def close(self):
        if self.h: self.k.CloseHandle(self.h); self.h=None


class Telemetry:
    def __init__(self,host,path,proc_getter,abort,interval=GPU_SAMPLE_INTERVAL_SECONDS,*,initial_gpu=None,clock=None):
        self.host=host; self.path=Path(path); self.proc_getter=proc_getter; self.abort=abort; self.interval=interval
        self.clock=clock or time.monotonic; self.phase='startup'; self.inference_entered=False; self.rows=[]; self.lock=threading.Lock(); self.stop=threading.Event(); self.wake=threading.Event(); self.phase_sampled=threading.Event(); self.thread=None
        self.hard_error=None; self.stop_code=None
        self.low_ram_count=0; self.low_vram_count=0; self.exhausted_commit_count=0; self.memory_error_count=0; self.abort_confirmed=None
        self.max_active_gap_seconds=0.; self.max_gap_seconds=3*interval+10; self.last_active_sample=None
        self.last_gpu=initial_gpu; self.last_gpu_at=self.clock() if initial_gpu is not None else None
        self.last_temperature=initial_gpu.get('temperature.gpu') if initial_gpu is not None else None
        self.temperature_90_streak=1 if self.last_temperature is not None and 90<=self.last_temperature<91 else 0
        self.max_temperature=self.last_temperature; self.latest_row=None; self.telemetry_status='HEALTHY' if initial_gpu is not None else 'WAITING'
    def _fail(self,message,code):
        # Latch only terminal safety failures; short telemetry errors remain recoverable.
        with self.lock:
            if self.hard_error is not None: return
            self.hard_error=message; self.stop_code=code; self.telemetry_status='STOPPED'
        confirmed=self.abort(code,message)
        if isinstance(confirmed,bool): self.abort_confirmed=confirmed
    def _age_limit(self,*,recovering=False):
        if self.last_temperature is None: return 0
        if self.last_temperature>=90: return self.interval+GPU_SAMPLE_TIMEOUT_SECONDS if recovering else 0
        if self.last_temperature>=88: return 10
        return 30
    def set_phase(self,phase):
        with self.lock:
            if phase == 'inference': self.inference_entered=True
            if self.phase!=phase:
                self.phase=phase; self.phase_sampled.clear(); self.wake.set()
    def _record_gpu_error(self,row,exc,observed_at):
        row['gpu_error']={'kind':'timeout' if isinstance(exc,subprocess.TimeoutExpired) else 'command_or_data_error',
                          'message':f'{type(exc).__name__}: {exc}'}
        if isinstance(exc,subprocess.TimeoutExpired):
            row['gpu_error'].update(command=exc.cmd,timeout_seconds=exc.timeout,
                                    stdout=(exc.output or b'').decode('utf-8',errors='replace') if isinstance(exc.output,bytes) else (exc.output or ''),
                                    stderr=(exc.stderr or b'').decode('utf-8',errors='replace') if isinstance(exc.stderr,bytes) else (exc.stderr or ''))
        elif isinstance(exc,CommandError):
            row['gpu_error'].update(command=exc.command,return_code=exc.returncode,stdout=exc.stdout,stderr=exc.stderr)
        if self.last_gpu_at is None:
            self._fail('no valid initial GPU telemetry sample: '+row['gpu_error']['message'],'TELEMETRY_LOST')
            return
        age=max(0.,observed_at-self.last_gpu_at); limit=self._age_limit()
        row['last_valid_gpu_age_seconds']=age
        with self.lock:
            if self.hard_error is None: self.telemetry_status='DEGRADED'
        if age>=limit:
            self._fail(f'GPU telemetry stale for {age:.1f}s (limit {limit}s): {row["gpu_error"]["message"]}','TELEMETRY_LOST')
    def sample(self):
        return self._sample()
    def _sample(self):
        # Получаем фазу и поглощаем прежний сигнал как одну операцию.
        # Иначе смена фазы между clear() и чтением phase создаёт лишний замер.
        with self.lock:
            self.wake.clear()
            phase=self.phase
        row={'time':utc(),'phase':phase}; query_started=self.clock()
        try: row.update(checked_system_memory())
        except Exception as exc: row['memory_error']=f'{type(exc).__name__}: {exc}'
        try:
            gpu=gpu_sample(self.host); observed_at=self.clock()
            if not number(gpu.get('temperature.gpu')) or not 0<=gpu['temperature.gpu']<=125:
                raise RuntimeError('GPU temperature missing or invalid')
            if not number(gpu.get('memory.free')) or gpu['memory.free']<0: raise RuntimeError('GPU free memory missing or invalid')
        except Exception as exc:
            gpu=None; observed_at=self.clock(); self._record_gpu_error(row,exc,observed_at)
        else:
            thermal_error=None
            previous_age=max(0.,observed_at-self.last_gpu_at) if self.last_gpu_at is not None else None
            previous_limit=self._age_limit(recovering=True)
            if self.last_gpu_at is not None and previous_age>=previous_limit:
                self._fail(f'GPU telemetry gap {previous_age:.1f}s exceeds {previous_limit}s before recovery','TELEMETRY_LOST')
            with self.lock:
                self.last_gpu=gpu; self.last_gpu_at=observed_at; self.last_temperature=gpu['temperature.gpu']
                self.max_temperature=max(self.max_temperature or self.last_temperature,self.last_temperature)
                if self.hard_error is None: self.telemetry_status='HEALTHY'
                row['gpu']=gpu; row['last_valid_gpu_age_seconds']=0.
                temp=self.last_temperature
                row['temperature_attention']=86<=temp<88; row['temperature_warning']=88<=temp<90
                if temp>=91:
                    thermal_error='GPU temperature reached 91 C or higher'
                elif 90<=temp<91:
                    self.temperature_90_streak+=1
                    if self.temperature_90_streak>=2: thermal_error='GPU temperature was at least 90 C in two consecutive valid samples'
                else:
                    self.temperature_90_streak=0
            if thermal_error: self._fail(thermal_error,'THERMAL_LIMIT')
        row['gpu_query_seconds']=max(0.,observed_at-query_started)
        try: row.update(proc_memory(self.proc_getter()))
        except Exception as exc: row['process_memory_error']=f'{type(exc).__name__}: {exc}'
        try: self.host.assert_exclusive(check_own_port=False)
        except OwnershipError as exc: self._fail(str(exc),'RUNNER_FAILURE')
        age=max(0.,observed_at-self.last_gpu_at) if self.last_gpu_at is not None else None
        row['gpu_sample_age_seconds']=age
        ram=row.get('free_ram_gib'); ram_mib=ram*1024 if number(ram) else None
        vram_mib=gpu.get('memory.free') if gpu is not None else None
        commit=row.get('commit_available_gib'); commit_mib=commit*1024 if number(commit) else None
        # Пропуск датчика не является ни нормой, ни подтверждением аварии.
        # Серия считается по валидным замерам каждого ресурса отдельно.
        if number(ram_mib): self.low_ram_count=self.low_ram_count+1 if ram_mib<self.host.min_free_ram_mib else 0
        if number(vram_mib): self.low_vram_count=self.low_vram_count+1 if vram_mib<self.host.min_free_vram_mib else 0
        if number(commit_mib): self.exhausted_commit_count=self.exhausted_commit_count+1 if commit_mib<=0 else 0
        self.memory_error_count=self.memory_error_count+1 if row.get('memory_error') else 0
        pressure=[]; critical=[]
        if number(ram_mib) and ram_mib<self.host.pressure_free_ram_mib: pressure.append('low_available_ram')
        if number(vram_mib) and vram_mib<self.host.pressure_free_vram_mib: pressure.append('low_dedicated_vram')
        if number(commit_mib) and commit_mib<self.host.pressure_commit_available_mib: pressure.append('low_system_commit')
        if self.low_ram_count>=self.host.memory_critical_samples: critical.append('available_ram_below_minimum')
        if self.low_vram_count>=self.host.memory_critical_samples: critical.append('dedicated_vram_below_minimum')
        if self.exhausted_commit_count>=self.host.memory_critical_samples: critical.append('system_commit_exhausted')
        state='CRITICAL' if critical else 'PRESSURE' if pressure or row.get('memory_error') else 'NORMAL'
        row.update(free_ram_mib=ram_mib,dedicated_vram_free_mib=vram_mib,system_commit_available_mib=commit_mib,
                   memory_state=state,memory_pressure=pressure,memory_critical_candidates=critical,
                   memory_safe=state!='CRITICAL',
                   low_ram_samples=self.low_ram_count,low_vram_samples=self.low_vram_count,
                   exhausted_commit_samples=self.exhausted_commit_count)
        if critical: self._fail('critical memory condition confirmed: '+', '.join(critical),'MEMORY_GUARD')
        elif self.memory_error_count>=2: self._fail('system memory telemetry failed twice','TELEMETRY_LOST')
        completed_at=self.clock()
        if phase!='startup':
            if self.last_active_sample is not None:
                gap=completed_at-self.last_active_sample; self.max_active_gap_seconds=max(self.max_active_gap_seconds,gap)
                if gap>self.max_gap_seconds: self._fail(f'active telemetry sample gap {gap:.1f}s exceeds {self.max_gap_seconds}s','TELEMETRY_LOST')
            self.last_active_sample=completed_at
        row['telemetry_status']=self.telemetry_status
        try:
            self.path.parent.mkdir(parents=True,exist_ok=True)
            with self.path.open('a',encoding='utf-8',newline='\n') as f: f.write(json.dumps(row,ensure_ascii=False,allow_nan=False)+'\n'); f.flush()
            with self.lock:
                self.latest_row=row; self.rows.append(row)
                if row['phase']==self.phase: self.phase_sampled.set()
        except Exception as exc:
            self._fail(f'telemetry evidence write failed: {type(exc).__name__}: {exc}','WATCHDOG_FAILURE')
            raise UnsafeMemory(self.hard_error) from exc
        return row
    def start(self):
        def loop():
            due=self.clock(); sampled_phase=None
            try:
                while not self.stop.is_set():
                    row=self.sample(); sampled_phase=row['phase']
                    if self.hard_error or self.stop.is_set(): break
                    with self.lock:
                        if self.phase!=sampled_phase:
                            due=self.clock()
                            continue
                    if self.stop.is_set(): break
                    due+=self.interval
                    self.wake.wait(max(0.,due-self.clock()))
                    if self.phase!=sampled_phase: due=self.clock()
            except BaseException as exc:
                self._fail(f'telemetry worker stopped: {type(exc).__name__}: {exc}','WATCHDOG_FAILURE')
        self.thread=threading.Thread(target=loop,daemon=True); self.thread.start()
    def guard(self):
        if self.thread is not None and not self.thread.is_alive() and not self.stop.is_set():
            self._fail('telemetry worker is not alive','WATCHDOG_FAILURE')
        if self.hard_error: raise UnsafeMemory(self.hard_error)
        if self.phase!='startup' and not self.phase_sampled.wait(self.interval+GPU_SAMPLE_TIMEOUT_SECONDS+1):
            self._fail(f'no telemetry sample entered phase {self.phase!r}','WATCHDOG_FAILURE')
            raise UnsafeMemory(self.hard_error)
        if self.hard_error: raise UnsafeMemory(self.hard_error)
        now=self.clock()
        if self.last_gpu_at is None:
            self._fail('no valid initial GPU telemetry sample','TELEMETRY_LOST')
            raise TelemetryLost(self.hard_error)
        age=max(0.,now-self.last_gpu_at)
        limit=(self.interval+GPU_SAMPLE_TIMEOUT_SECONDS) if self.last_temperature>=90 else self._age_limit()
        if age>=limit:
            self._fail(f'GPU telemetry age {age:.1f}s reached limit {limit}s','TELEMETRY_LOST')
            raise TelemetryLost(self.hard_error)
        with self.lock: row=self.latest_row
        if row is not None and not row['memory_safe']: raise UnsafeMemory('RAM/VRAM margin or RAM telemetry unsafe: '+str(row))
        return row
    def close(self):
        self.stop.set()
        self.wake.set()
        if self.thread: self.thread.join()
    def summary(self):
        if self.thread is not None and not self.thread.is_alive() and not self.stop.is_set():
            self._fail('telemetry worker stopped unexpectedly','WATCHDOG_FAILURE')
        with self.lock:
            rows=[r for r in self.rows if r['phase']!='startup']; ram=[r['free_ram_gib'] for r in rows if number(r.get('free_ram_gib'))]; gpu=[r['gpu']['memory.free'] for r in rows if 'gpu' in r]
            age=max(0.,self.clock()-self.last_gpu_at) if self.last_gpu_at is not None else None
            inference=[r for r in rows if r['phase']=='inference']
            # Ready не доказывает, что в фазе запроса измерялись и RAM, и VRAM.
            paired=sum(1 for r in inference if number(r.get('free_ram_gib')) and
                       isinstance(r.get('gpu'),dict) and number(r['gpu'].get('memory.free')))
            phase_proven=paired>0 or not (self.inference_entered or self.phase=='inference' or inference)
            return {'inference_samples':len(inference),'inference_memory_samples':paired,
                    'inference_telemetry_complete':paired>0, 'samples':len(self.rows),'active_samples':len(rows),'min_ram_gib':min(ram) if ram else None,'min_vram_mib':min(gpu) if gpu else None,
                    'max_active_gap_seconds':self.max_active_gap_seconds,'max_allowed_gap_seconds':self.max_gap_seconds,
                    'max_temperature_c':self.max_temperature,'last_valid_gpu_age_seconds':age,'telemetry_status':self.telemetry_status,
                    'memory_safe':phase_proven and bool(ram and gpu) and all(r['memory_safe'] for r in rows) and not self.hard_error,'hard_error':self.hard_error,
                    'stop_code':self.stop_code,'abort_confirmed':self.abort_confirmed,'guard_config':self.host.memory_guard_config(),
                    'scope':'sampled, not proof of no transient spikes'}


def inspect_backend(host):
    host.verify_paths(); env=host.env(); version=run_capture([host.server,'--version'],env)
    if not re.search(r'(?<![0-9a-f])'+re.escape(host.expected_commit)+r'[0-9a-f]*(?![0-9a-f])',version,re.I): raise RuntimeError('backend commit mismatch: '+version)
    helptext=run_capture([host.server,'--help'],env,timeout=60)
    return version,helptext


def provenance(host,version,helptext):
    def describe(p):
        p=Path(p).resolve(); before=p.stat(); sha=file_sha(p); after=p.stat()
        if (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns): raise RuntimeError('input changed while hashing: '+str(p))
        return {'path':str(p),'bytes':after.st_size,'sha256':sha}
    gpu=gpu_sample(host)
    dlls=sorted({p.resolve() for d in (Path(host.server).parent,Path(host.vendor)) for p in d.iterdir() if p.is_file() and p.suffix.lower() in ('.dll','.so','.dylib')},key=str)
    files=[describe(p) for p in [host.server,host.shard1,host.shard2,*dlls]]
    root=Path(__file__).parent
    code={p.name:file_sha(p) for p in sorted(root.glob('*.py')) if not p.name.startswith('test_')}
    data={'schema':SCHEMA,'host':dataclasses.asdict(host),'backend_version':version,'help_sha256':text_sha(helptext),'files':files,'code_sha256':code,'python':platform.python_version(),'os':platform.platform(),'gpu':{k:gpu[k] for k in ('name','uuid','memory.total','driver_version')},'env_policy':'remove LLAMA_, GGML_, CUDA_; set CUDA_VISIBLE_DEVICES explicitly'}
    return data|{'provenance_sha256':digest(data)}


def command(host,p,helptext,keypath,*,allow_mtp3=False,slot_dir=None):
    flags=['--model',host.shard1,'--alias',ALIAS,'--host','127.0.0.1','--port',str(host.port),'--no-webui','--jinja','--no-context-shift','--fit-ctx',str(CONTEXT),'--api-key-file',str(keypath),*p.flags()]
    # Newer llama.cpp builds answer /slots/0?action=erase with HTTP 501 unless slot actions are enabled.
    if slot_dir is not None: flags += ['--slot-save-path',str(slot_dir)]
    flags += ['--verbose']
    if p.mtp and re.search(r'(?<![\w-])--metrics(?![\w-])',helptext): flags.append('--metrics')
    for flag in (x for x in flags if x.startswith('--')):
        if not re.search(r'(?<![\w-])'+re.escape(flag)+r'(?![\w-])',helptext): raise Unsupported('backend help lacks '+flag)
    if p.mtp>=2 and not (p.mtp==3 and allow_mtp3 and host.expected_commit.lower()==COMMIT): raise Unsupported('MTP depth >=2 requires explicit final-plan opt-in on the measured backend')
    return [host.server,*flags]


class OwnedServer:
    def __init__(self,host,p,helptext,folder,timeout=3600,*,allow_mtp3=False):
        self.host=host; self.profile=p; self.help=helptext; self.folder=Path(folder); self.timeout=timeout; self.proc=None; self.job=None; self.keydir=None; self.stdout=None; self.stderr=None; self.telemetry=None; self.abort_reason=None; self.abort_started=False; self.process_lock=threading.Lock(); self.allow_mtp3=allow_mtp3
    def abort(self,code=None,reason=None):
        with self.process_lock:
            if code and self.abort_reason is None: self.abort_reason={'code':code,'detail':reason}
            if not self.proc or self.proc.poll() is not None: return True
            already_started=self.abort_started
            if not already_started: self.abort_started=True
        if already_started:
            try: self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired: pass
            return self.proc.poll() is not None
        graceful=False
        if os.name=='nt':
            try: self.proc.send_signal(signal.CTRL_BREAK_EVENT); graceful=True
            except (OSError,ValueError): pass
        if graceful:
            try: self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired: pass
        if self.proc.poll() is None:
            try: self.proc.kill()
            except OSError: pass
            try: self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired: pass
        return self.proc.poll() is not None
    def start(self):
        self.host.assert_exclusive()
        samples=[]
        streak={'ram':0,'vram':0,'commit':0}
        hot_streak=0
        # Ждём спокойный снимок, а не только отсутствие двух одинаковых проблем.
        # Нагрев или другой провал могут впервые появиться в подтверждающей пробе.
        max_probes=min(12,max(4,self.host.memory_critical_samples+2))
        def save_stop(code, **details):
            atomic_json(self.folder/'prelaunch.json',{'memory':initial,'gpu':gpu,'samples':samples,
                        'guard_config':self.host.memory_guard_config(),'stop_code':code,**details})
        for attempt in range(max_probes):
            initial=gpu=None
            try: initial=checked_system_memory()
            except Exception as exc:
                save_stop('TELEMETRY_LOST')
                raise TelemetryLost(f'no valid pre-launch memory sample: {type(exc).__name__}: {exc}') from exc
            try: gpu=gpu_sample(self.host)
            except Exception as exc:
                save_stop('TELEMETRY_LOST')
                raise TelemetryLost(f'no valid pre-launch GPU telemetry sample: {type(exc).__name__}: {exc}') from exc
            samples.append({'memory':initial,'gpu':gpu})
            temp=gpu['temperature.gpu']
            if temp>=91:
                save_stop('THERMAL_LIMIT')
                raise ThermalLimit('GPU temperature reached 91 C before backend launch')
            hot_streak=hot_streak+1 if temp>=90 else 0
            if hot_streak>=2:
                save_stop('THERMAL_LIMIT')
                raise ThermalLimit('GPU temperature reached 90 C in two consecutive pre-launch samples')
            available=initial.get('free_ram_gib')
            if not number(available) or available<0:
                save_stop('TELEMETRY_LOST')
                raise TelemetryLost('pre-launch free RAM is unknown or invalid')
            commit=initial.get('commit_available_gib')
            low={'ram':available*1024<self.host.min_free_ram_mib,
                 'vram':gpu['memory.free']<self.host.min_free_vram_mib,
                 'commit':number(commit) and commit<=0}
            for name in streak:
                streak[name]=streak[name]+1 if low[name] else 0
            critical=[name for name,count in streak.items() if count>=self.host.memory_critical_samples]
            if critical:
                save_stop('MEMORY_GUARD',memory_state='CRITICAL',critical_reasons=critical)
                raise UnsafeMemory('critical pre-launch memory condition confirmed: '+', '.join(critical))
            if not hot_streak and not any(low.values()):
                break
            if attempt+1<max_probes:
                time.sleep(GPU_SAMPLE_INTERVAL_SECONDS)
        else:
            save_stop('TELEMETRY_LOST',memory_state='UNCONFIRMED')
            raise TelemetryLost('pre-launch temperature or memory did not settle to a safe state')
        prelaunch_pressure=[]
        if initial['free_ram_gib']*1024<self.host.pressure_free_ram_mib: prelaunch_pressure.append('low_available_ram')
        if gpu['memory.free']<self.host.pressure_free_vram_mib: prelaunch_pressure.append('low_dedicated_vram')
        if number(initial.get('commit_available_gib')) and initial['commit_available_gib']*1024<self.host.pressure_commit_available_mib: prelaunch_pressure.append('low_system_commit')
        prelaunch={'memory':initial,'gpu':gpu,'samples':samples,'guard_config':self.host.memory_guard_config(),
                   'memory_state':'PRESSURE' if prelaunch_pressure else 'NORMAL','memory_pressure':prelaunch_pressure}
        atomic_json(self.folder/'prelaunch.json',prelaunch)
        self.keydir=tempfile.TemporaryDirectory(prefix='qwen4-v3-key-',dir=project_temp_dir())
        key=secrets.token_urlsafe(32); keypath=Path(self.keydir.name)/'key.txt'; keypath.write_text(key,encoding='ascii')
        if os.name!='nt': keypath.chmod(0o600)
        cmd=command(self.host,self.profile,self.help,keypath,allow_mtp3=self.allow_mtp3,slot_dir=self.folder/'slots')
        (self.folder/'slots').mkdir(parents=True,exist_ok=True)
        evidence_cmd=[('<ephemeral-key-file>' if x==str(keypath) else x) for x in cmd]
        atomic_json(self.folder/'command.json',{'argv':evidence_cmd,'profile':self.profile.as_dict(),'context':CONTEXT})
        self.stdout=(self.folder/'server.stdout.log').open('wb'); self.stderr=(self.folder/'server.stderr.log').open('wb')
        kwargs={'creationflags':subprocess.CREATE_NEW_PROCESS_GROUP} if os.name=='nt' else {'start_new_session':True}
        self.proc=subprocess.Popen(cmd,env=self.host.env(),cwd=str(Path(self.host.server).parent),stdin=subprocess.DEVNULL,stdout=self.stdout,stderr=self.stderr,**kwargs)
        self.job=WindowsJob(self.proc)
        self.telemetry=Telemetry(self.host,self.folder/'telemetry.jsonl',lambda:self.proc,self.abort,initial_gpu=gpu); self.telemetry.start()
        self.client=Client(self.host.port,key,self.timeout,self.abort)
        deadline=time.monotonic()+240; last=None
        while time.monotonic()<deadline:
            if self.proc.poll() is not None: raise RuntimeError(f'owned server exited {self.proc.returncode} during startup')
            try:
                health=self.client.json('/health',timeout=3)
                if health.get('status')=='ok':
                    # Ownership: our child is alive, isolated port was free before spawn, ephemeral key must be accepted.
                    if self.client.slot()['is_processing']: raise ProtocolError('unexpected busy new slot')
                    models=self.client.json('/v1/models',timeout=10)
                    if ALIAS not in [x.get('id') for x in models.get('data',[])]: raise ProtocolError('loaded model alias mismatch')
                    self.telemetry.set_phase('ready'); self.telemetry.guard()
                    atomic_json(self.folder/'startup.json',{'pid':self.proc.pid,'health':health,'slot':self.client.slot(),'time':utc()}); return self.client
            except UnsafeMemory: raise
            except (OSError,ProtocolError,ValueError) as e: last=str(e)
            # Health is loopback-only; avoid a 500 ms blind delay while keeping
            # the same 240 s startup deadline and fail-closed checks.
            time.sleep(.1)
        raise TimeoutError('server did not become ready: '+str(last))
    def _stop_and_wait(self):
        self.abort()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=10)

    def close(self,*,expect_running=False):
        owned=self.proc is not None
        premature=None
        # Освобождаем собственные дескрипторы и ключ даже если один этап очистки упал.
        with contextlib.ExitStack() as cleanup:
            if self.keydir: cleanup.callback(self.keydir.cleanup)
            for stream in (self.stdout,self.stderr):
                if stream: cleanup.callback(stream.close)
            if self.job: cleanup.callback(self.job.close)
            if owned: cleanup.callback(self._stop_and_wait)
            if self.telemetry: self.telemetry.close()
            if owned and expect_running: premature=self.proc.poll()
        if not owned: return
        deadline=time.monotonic()+10
        while port_open(self.host.port) and time.monotonic()<deadline: time.sleep(.2)
        if port_open(self.host.port): raise OwnershipError('lab port remains occupied after own process stopped; refusing next case')
        if premature is not None:
            raise RuntimeError(f'owned server exited unexpectedly before shutdown (exit {premature})')

    def __enter__(self):
        try:
            return self.start()
        except BaseException as exc:
            try: self.close()
            except BaseException as cleanup:
                if isinstance(exc,KeyboardInterrupt):
                    exc.add_note(f'Owned-server cleanup failed: {cleanup!r}')
                else:
                    raise OwnershipError(f'{type(exc).__name__}: {exc}; owned-server cleanup failed: {cleanup!r}') from exc
            raise

    def __exit__(self,exc_type,exc,_traceback):
        # poll до собственной команды остановки отличает падение процесса от cleanup.
        try:
            self.close(expect_running=exc is None)
        except BaseException as cleanup:
            if exc is None: raise
            if isinstance(exc,KeyboardInterrupt):
                exc.add_note(f'Owned-server cleanup failed: {cleanup!r}')
            else:
                raise OwnershipError(f'{type(exc).__name__}: {exc}; owned-server cleanup failed: {cleanup!r}') from exc
        return False


def log_evidence(path):
    """Collect only explicit diagnostic lines; absence is not evidence of no fallback."""
    patterns={'placement':r'load_tensors:.*(?:offload|buffer size|assigned|preferred buffer)|llama_kv_cache:.*buffer|llama_memory_recurrent:.*buffer|sched_reserve:.*buffer',
              'flash':r'flash.att|flash_attention|fa_type', 'moe':r'moe.cache|expert.cache|cpu.moe', 'mtp':r'draft.*(?:accept|propos|token)|speculative',
              'errors':r'CUDA error|illegal memory access|out of memory|GGML_ASSERT|failed to allocate|context shift(?:ing)? (?:started|performed|applied)|(?:slot|srv).*context shift.*(?:n_keep|n_discard)|truncat(?:ed|ing) prompt'}
    found={k:[] for k in patterns}
    p=Path(path)
    if p.exists():
        with p.open('r',encoding='utf-8',errors='replace') as f:
            for line in f:
                for name,regex in patterns.items():
                    if re.search(regex,line,re.I) and len(found[name])<100: found[name].append(line.strip()[:1000])
    return {'lines':found,'no_reported_hard_error':not found['errors'],'cuda_kernel_proven':False,'note':'startup/log indications only; no CUDA profiler evidence'}
