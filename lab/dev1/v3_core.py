"""Shared, versioned data contracts for the isolated 128K lab (stdlib only)."""
from __future__ import annotations
import dataclasses, hashlib, json, math, os, re, tempfile
from datetime import datetime, timezone
from pathlib import Path

CONTEXT = 131072
SCHEMA = 'qwen4-128k-v3-dev2.1'
ALIAS = 'qwen4-abliterated-ud-iq4-xs'
COMMIT = '59b7165'
KV = {'q8_0', 'q5_0', 'q4_0'}
REFERENCE_PROMPT = 109421
REFERENCE_HASH = '8f89421bf5f42e16236bd5e49e3b88aeea93acc001610ead00b36eafb6444cb3'
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def project_temp_dir(namespace='runtime'):
    # Project-owned temporary directory; never use the OS temp root.
    override = os.environ.get('QWEN_PROJECT_TEMP')
    if override:
        path = Path(override).expanduser().resolve()
        if not path.is_relative_to((PROJECT_ROOT / 'tmp').resolve()):
            raise ValueError('QWEN_PROJECT_TEMP must stay inside the repository tmp directory')
    else:
        if not re.fullmatch(r'[A-Za-z0-9_.-]{1,40}', namespace):
            raise ValueError('invalid project temp namespace')
        path = PROJECT_ROOT / 'tmp' / namespace
    path.mkdir(parents=True, exist_ok=True)
    return path


def utc():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def text_sha(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def file_sha(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def atomic_json(path, value):
    """Atomic publication, including on Windows (all readers close their handles)."""
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n'
    fd, name = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as f:
            f.write(payload); f.flush(); os.fsync(f.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name): os.unlink(name)


def number(v):
    return type(v) in (int, float) and math.isfinite(v)


def integer(v):
    return type(v) is int


def valid_id(v):
    return isinstance(v, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,100}', v) is not None and not v.endswith('.') and v not in ('.','..') and v.split('.')[0].upper() not in {'CON','PRN','AUX','NUL',*(f'COM{i}' for i in range(1,10)),*(f'LPT{i}' for i in range(1,10))}


@dataclasses.dataclass(frozen=True)
class Profile:
    k: str = 'q8_0'
    v: str = 'q8_0'
    batch: int = 512
    ubatch: int = 128
    threads: int = 6
    threads_batch: int = 0
    fit_target: int = 1024
    flash: str = 'on'
    mtp: int = 0
    moe_cache: int = 0
    cpu_moe: int | None = None
    context: int = CONTEXT

    def __post_init__(self):
        if self.context != CONTEXT or not integer(self.context): raise ValueError('context must be exactly 131072')
        if self.k not in KV or self.v not in KV: raise ValueError('unsupported KV type')
        if not (integer(self.batch) and integer(self.ubatch) and 64 <= self.ubatch <= self.batch <= 2048): raise ValueError('invalid batch/ubatch')
        if not (integer(self.threads) and integer(self.threads_batch) and 1 <= self.threads <= 12 and 0 <= self.threads_batch <= 12): raise ValueError('invalid CPU threads')
        if not integer(self.fit_target) or not 768 <= self.fit_target <= 2048: raise ValueError('fit-target outside conservative bounds')
        if self.flash not in ('on','off'): raise ValueError('invalid flash mode')
        if not integer(self.mtp) or not 0 <= self.mtp <= 3: raise ValueError('invalid MTP depth')
        if not integer(self.moe_cache) or not 0 <= self.moe_cache <= 1024: raise ValueError('invalid expert cache MiB')
        if self.cpu_moe is not None and (not integer(self.cpu_moe) or not 0 <= self.cpu_moe <= 40): raise ValueError('invalid cpu-moe layers')
        # Manual override interacts with auto-fit. Keep it out of unattended Dev2.
        if self.cpu_moe is not None: raise ValueError('manual CPU MoE placement is not yet validated; separate branch required')
        if self.flash == 'off': raise ValueError('quantized V + flash off excluded from Dev2 live runs')

    def as_dict(self): return dataclasses.asdict(self)
    @property
    def key(self): return digest(self.as_dict())[:20]
    def change(self, **kw): return dataclasses.replace(self, **kw)
    @classmethod
    def from_row(cls, row):
        return cls(k=row['CacheK'], v=row['CacheV'], batch=row['Batch'], ubatch=row['UBatch'],
                   threads=row['Threads'], threads_batch=row['ThreadsBatch'], fit_target=row['FitTarget_MiB'],
                   flash=row['FlashAttention'], mtp=row.get('MtpDraftNMax', 0) if row.get('MTP') else 0,
                   context=row['ContextSize'])

    def flags(self):
        a = ['--ctx-size', str(self.context), '--parallel', '1', '--fit', 'on', '--fit-target', str(self.fit_target),
             '--load-mode', 'mmap', '--lazy-mode', 'on', '--cache-type-k', self.k, '--cache-type-v', self.v,
             '--flash-attn', self.flash, '--batch-size', str(self.batch), '--ubatch-size', str(self.ubatch),
             '--threads', str(self.threads)]
        if self.threads_batch: a += ['--threads-batch', str(self.threads_batch)]
        if self.mtp: a += ['--spec-type', 'draft-mtp', '--spec-draft-n-max', str(self.mtp)]
        if self.moe_cache: a += ['--moe-cache-mib', str(self.moe_cache)]
        return a


def performance_prompt():
    s = '\n'.join(f'Module {i} : service_{i} processes requests, validates configuration, checks dependencies, records execution status and returns diagnostic information.' for i in range(1,3601))
    s += '\n\nAnalyze these modules and propose ten architectural improvements with explanations.'
    if text_sha(s) != REFERENCE_HASH: raise RuntimeError('historical prompt hash changed')
    return s


def case(profile, workload, label, *, seed=137, target=110000, repeat=0, reason=''):
    if workload not in ('cold','warm','quality','tools','probe','final-warm'): raise ValueError('unknown workload')
    if not valid_id(label): raise ValueError('unsafe case ID')
    if not integer(seed) or not 0 <= seed <= 2**32-1 or not integer(target) or not 100000 <= target <= 125000 or not integer(repeat) or repeat < 0: raise ValueError('bad workload parameters')
    c = dict(id=label, profile=profile.as_dict(), workload=workload, seed=seed, target=target, repeat=repeat, reason=reason)
    c['key'] = digest({k:v for k,v in c.items() if k not in ('id','reason')})
    return c


def plan(stage, cases, evidence=None):
    obj = dict(schema=SCHEMA, stage=stage, context=CONTEXT, cases=list(cases), evidence=evidence or {})
    obj['plan_sha256'] = digest(obj)
    validate_plan(obj)
    return obj


def validate_plan(obj):
    if obj.get('schema') != SCHEMA or obj.get('context') != CONTEXT or obj.get('stage') not in ('screen','v4-screen','v4-combination-screen','validate','pilot','mtp','probe','final','final-confirm'): raise ValueError('incompatible plan')
    if obj.get('plan_sha256') != digest({k:v for k,v in obj.items() if k!='plan_sha256'}): raise ValueError('plan digest mismatch')
    if not isinstance(obj.get('cases'),list) or not 1 <= len(obj['cases']) <= 80: raise ValueError('invalid case count')
    ids=set(); keys=set()
    for c in obj['cases']:
        rebuilt=case(Profile(**c['profile']),c['workload'],c['id'],seed=c['seed'],target=c['target'],repeat=c['repeat'],reason=c['reason'])
        if c != rebuilt or c['id'].casefold() in ids or c['key'] in keys: raise ValueError('invalid or duplicate case')
        ids.add(c['id'].casefold()); keys.add(c['key'])
    return obj
