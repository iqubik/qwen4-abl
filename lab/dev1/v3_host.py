"""Isolated llama-server ownership, Windows memory/awake guard and evidence collection.
Never adopts or kills an existing process. The only process that may be terminated is our Popen child.
"""
from __future__ import annotations
import contextlib, csv, ctypes, dataclasses, io, json, os, platform, re, secrets, shutil, socket, subprocess, tempfile, threading, time
from pathlib import Path, PureWindowsPath
from v3_core import *
from v3_api import Client, ProtocolError

class UnsafeMemory(RuntimeError): pass
class Unsupported(RuntimeError): pass
class OwnershipError(RuntimeError): pass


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
    def __post_init__(self):
        for k in ('server','shard1','shard2','vendor','v2_root','nvidia_smi'):
            if not isinstance(getattr(self,k),str) or not getattr(self,k): raise ValueError('host path '+k)
        if not isinstance(self.expected_commit,str) or not re.fullmatch(r'[0-9a-fA-F]{7,40}',self.expected_commit): raise ValueError('expected_commit must be exact hex commit prefix')
        if type(self.port) is not int or type(self.guard_port) is not int or not (1024<=self.port<=65535 and 1024<=self.guard_port<=65535 and self.port!=self.guard_port): raise ValueError('invalid isolated/guard port')
        if self.port in (18081,18082): raise ValueError('lab port cannot be a reserved production port')
        if type(self.gpu_index) is not int or not 0<=self.gpu_index<=15: raise ValueError('GPU index')
    @classmethod
    def default(cls, project_root=None):
        """Build a host template from the project's actual PSD1 paths.

        The host file is runtime-local and contains paths/ports only, no secrets.
        Reading the same config as the server launcher prevents make-host from
        silently drifting when the LM Studio backend or model directory changes.
        """
        root = Path(project_root or Path(__file__).resolve().parents[2]).resolve()
        config = root / 'config' / 'qwen4.psd1'
        if not config.is_file():
            raise ValueError(f'project config not found: {config}')
        text = config.read_text(encoding='utf-8-sig')

        def value(name):
            match = re.search(r'^\s*' + re.escape(name) + r'\s*=\s*"([^"]*)"', text, re.M)
            if not match:
                raise ValueError(f'{name} missing from {config}')
            raw = re.sub(r'%([^%]+)%', lambda m: os.environ.get(m.group(1), m.group(0)), match.group(1))
            if re.search(r'%[^%]+%', raw):
                raise ValueError(f'unresolved environment variable in {name}: {raw}')
            return raw

        backend = value('BackendDirectory')
        vendor = value('CudaVendorDirectory')
        model_dir = value('ModelDirectory')
        shard1, shard2 = value('Shard1'), value('Shard2')
        if Path(shard1).name != shard1 or Path(shard2).name != shard2 or shard1 == shard2:
            raise ValueError('invalid GGUF shard names in project config')

        def join_config_path(base, *parts):
            # Preserve Windows drive/backslash paths when tests or offline tools
            # inspect a Windows PSD1 from a non-Windows host.
            if re.match(r'^[A-Za-z]:[\/]', base) or '\\' in base:
                return str(PureWindowsPath(base).joinpath(*parts))
            return str(Path(base).expanduser().joinpath(*parts))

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
        env['PATH']=os.pathsep.join((str(Path(self.vendor).resolve()),str(Path(self.server).resolve().parent),env.get('PATH','')))
        env['CUDA_VISIBLE_DEVICES']=str(self.gpu_index)
        return env
    def assert_exclusive(self,*,check_own_port=True):
        for port in sorted({18081,18082,self.guard_port}):
            if port_open(port): raise OwnershipError(f'protected server port {port} is active; stop it manually before v3')
        root=Path(self.v2_root)
        pidfiles=(root/'data'/'state'/'matrix-runner.pid', root/'matrix-runner.pid')
        for pidfile in pidfiles:
            if not pidfile.exists(): continue
            try: pid=int(pidfile.read_text(encoding='utf-8-sig').strip())
            except (ValueError,OSError) as exc: raise OwnershipError('cannot verify v2 PID file') from exc
            if pid_alive(pid): raise OwnershipError(f'v2 PID {pid} is alive (possibly during a restart); refusing to compete')
        if check_own_port and port_open(self.port): raise OwnershipError(f'lab port {self.port} already occupied; never adopting it')


def run_capture(args,env=None,timeout=30):
    p=subprocess.run([str(x) for x in args],env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=timeout,check=False)
    s=p.stdout.decode('utf-8',errors='replace')
    if p.returncode: raise RuntimeError(f'{Path(str(args[0])).name} exited {p.returncode}: {s[-1000:]}')
    return s


GPU_FIELDS=('index','name','uuid','memory.total','memory.used','memory.free','utilization.gpu','temperature.gpu','power.draw','clocks.sm','clocks.mem','driver_version')


def gpu_sample(host):
    raw=run_capture([host.nvidia_smi,'-i',str(host.gpu_index),'--query-gpu='+','.join(GPU_FIELDS),'--format=csv,noheader,nounits'],timeout=8)
    rows=list(csv.reader(io.StringIO(raw)))
    if len(rows)!=1 or len(rows[0])!=len(GPU_FIELDS): raise RuntimeError('unexpected nvidia-smi GPU sample')
    out=dict(zip(GPU_FIELDS,[x.strip() for x in rows[0]]))
    for key in GPU_FIELDS:
        if key in ('name','uuid','driver_version'): continue
        try: v=float(out[key]); out[key]=v if number(v) else None
        except ValueError: out[key]=None
    if not number(out['memory.free']) or out['memory.free']<0 or not number(out['memory.total']): raise RuntimeError('GPU free/total memory unavailable')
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
            out.update(committed_gib=perf.CommitTotal*perf.PageSize/2**30,commit_limit_gib=perf.CommitLimit*perf.PageSize/2**30,commit_peak_gib=perf.CommitPeak*perf.PageSize/2**30)
        return out
    data={}
    for line in Path('/proc/meminfo').read_text().splitlines():
        if ':' in line:
            k,v=line.split(':',1); data[k]=int(v.split()[0])
    return {'total_ram_gib':data['MemTotal']/2**20,'free_ram_gib':data['MemAvailable']/2**20,'commit_limit_gib':data.get('CommitLimit',0)/2**20,'committed_gib':data.get('Committed_AS',0)/2**20}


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
    def __init__(self,host,path,proc_getter,abort,interval=5):
        self.host=host; self.path=Path(path); self.proc_getter=proc_getter; self.abort=abort; self.interval=interval
        self.phase='startup'; self.rows=[]; self.lock=threading.Lock(); self.stop=threading.Event(); self.thread=None; self.hard_error=None; self.low_count=0; self.active_low_count=0
        self.last_active_sample=None; self.max_active_gap_seconds=0.; self.max_gap_seconds=3*interval+10
    def _fail(self,message):
        # Latch first failure, never silently clear it when a later sample succeeds.
        with self.lock:
            if self.hard_error is None: self.hard_error=message
        self.abort()
    def sample(self):
        try: return self._sample()
        except Exception as exc:
            self._fail(f'telemetry sampler failed: {type(exc).__name__}: {exc}')
            raise UnsafeMemory(self.hard_error) from exc
    def _sample(self):
        with self.lock:
            phase=self.phase; row={'time':utc(),'phase':phase}
            try:
                row.update(system_memory()); row['gpu']=gpu_sample(self.host); row.update(proc_memory(self.proc_getter()))
                row['memory_safe']=row['free_ram_gib']>=3 and row['gpu']['memory.free']>=192
            except Exception as exc:
                row['error']=str(exc); row['memory_safe']=False
            try: self.host.assert_exclusive(check_own_port=False)
            except OwnershipError as exc: self.hard_error=self.hard_error or str(exc)
            if 'free_ram_gib' in row and row['free_ram_gib']<1.0: self.low_count+=1
            else: self.low_count=0
            if self.low_count>=2: self.hard_error=self.hard_error or 'sustained available RAM below 1 GiB'
            if phase!='startup' and not row['memory_safe']: self.active_low_count+=1
            else: self.active_low_count=0
            if self.active_low_count>=2: self.hard_error=self.hard_error or 'active RAM/VRAM margin below 3 GiB / 192 MiB or telemetry unavailable in two samples'
            now=time.monotonic()
            if phase!='startup':
                if self.last_active_sample is not None:
                    gap=now-self.last_active_sample
                    self.max_active_gap_seconds=max(self.max_active_gap_seconds,gap)
                    if gap>self.max_gap_seconds: self.hard_error=self.hard_error or f'active telemetry gap {gap:.1f}s exceeds {self.max_gap_seconds}s'
                self.last_active_sample=now
            # A row counts as evidence only once the write and flush succeed.
            with self.path.open('a',encoding='utf-8',newline='\n') as f: f.write(json.dumps(row,ensure_ascii=False,allow_nan=False)+'\n'); f.flush()
            self.rows.append(row)
        if self.hard_error: self.abort()
        return row
    def start(self):
        def loop():
            try:
                while not self.stop.is_set():
                    self.sample()
                    if self.hard_error: break
                    self.stop.wait(self.interval)
            except BaseException as exc:
                # Thread exceptions must not disappear into stderr and leave a PASS.
                self._fail(f'telemetry thread stopped: {type(exc).__name__}: {exc}')
        self.thread=threading.Thread(target=loop,daemon=True); self.thread.start()
    def guard(self):
        if self.thread is not None and not self.thread.is_alive() and not self.stop.is_set():
            self._fail('telemetry worker is not alive')
        if self.hard_error: raise UnsafeMemory(self.hard_error)
        r=self.sample()
        if self.hard_error: raise UnsafeMemory(self.hard_error)
        if not r['memory_safe']: raise UnsafeMemory('RAM/VRAM margin or telemetry missing: '+str(r))
    def close(self):
        self.stop.set()
        if self.thread: self.thread.join()
    def summary(self):
        if self.thread is not None and not self.thread.is_alive() and not self.stop.is_set():
            self._fail('telemetry worker stopped unexpectedly')
        with self.lock:
            rows=[r for r in self.rows if r['phase']!='startup']; ram=[r['free_ram_gib'] for r in rows if 'free_ram_gib' in r]; gpu=[r['gpu']['memory.free'] for r in rows if 'gpu' in r]
            return {'samples':len(self.rows),'active_samples':len(rows),'min_ram_gib':min(ram) if ram else None,'min_vram_mib':min(gpu) if gpu else None,
                    'max_active_gap_seconds':self.max_active_gap_seconds,'max_allowed_gap_seconds':self.max_gap_seconds,
                    'memory_safe':bool(rows) and all(r['memory_safe'] for r in rows) and not self.hard_error,'hard_error':self.hard_error,'scope':'sampled, not proof of no transient spikes'}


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
        self.host=host; self.profile=p; self.help=helptext; self.folder=Path(folder); self.timeout=timeout; self.proc=None; self.job=None; self.keydir=None; self.stdout=None; self.stderr=None; self.telemetry=None; self.abort_reason=None; self.process_lock=threading.Lock(); self.allow_mtp3=allow_mtp3
    def abort(self):
        with self.process_lock:
            if self.proc and self.proc.poll() is None:
                try: self.proc.terminate()
                except OSError: pass
    def start(self):
        self.host.assert_exclusive()
        initial=system_memory(); gpu=gpu_sample(self.host)
        if initial['free_ram_gib']<8 or gpu['memory.free']<min(8192,gpu['memory.total']*.75):
            raise UnsafeMemory('insufficient pre-launch free RAM/VRAM; close other model processes manually')
        atomic_json(self.folder/'prelaunch.json',{'memory':initial,'gpu':gpu})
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
        self.telemetry=Telemetry(self.host,self.folder/'telemetry.jsonl',lambda:self.proc,self.abort); self.telemetry.start()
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
                    self.telemetry.phase='ready'; self.telemetry.guard()
                    atomic_json(self.folder/'startup.json',{'pid':self.proc.pid,'health':health,'slot':self.client.slot(),'time':utc()}); return self.client
            except UnsafeMemory: raise
            except (OSError,ProtocolError,ValueError) as e: last=str(e)
            # Health is loopback-only; avoid a 500 ms blind delay while keeping
            # the same 240 s startup deadline and fail-closed checks.
            time.sleep(.1)
        raise TimeoutError('server did not become ready: '+str(last))
    def close(self):
        owned=self.proc is not None
        if self.telemetry: self.telemetry.close()
        self.abort()
        if self.proc:
            try: self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired: self.proc.kill(); self.proc.wait(timeout=10)
        if self.job: self.job.close()
        for f in (self.stdout,self.stderr):
            if f: f.close()
        if self.keydir: self.keydir.cleanup()
        if not owned: return
        deadline=time.monotonic()+10
        while port_open(self.host.port) and time.monotonic()<deadline: time.sleep(.2)
        if port_open(self.host.port): raise OwnershipError('lab port remains occupied after own process stopped; refusing next case')
    def __enter__(self):
        try: return self.start()
        except BaseException: self.close(); raise
    def __exit__(self,*args): self.close()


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
