"""Idempotent OpenCode provider registration for the local Qwen4 llama.cpp server (stdlib only).

The module owns one provider block in the global OpenCode config. Everything
else in that file (other providers, the default model, comments in JSONC) is
left untouched. The provider is rebuilt from the running server on every sync,
so the model id and the context window cannot silently drift.
"""
from __future__ import annotations
import dataclasses, json, math, os, shutil, tempfile, http.client
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]  # project root (integrations/opencode is two levels below)
SCHEMA = 'https://opencode.ai/config.json'
PACKAGE = '@opencode/ai/providers/openai-compatible'
DEFAULT_PROVIDER_ID = 'qwen4-abl'
DEFAULT_HOST = '127.0.0.1'
DEFAULT_PORT = 18082
DEFAULT_DISPLAY = 'Qwen4 35B-A3B Abliterated'
MODEL_KEYS = ('qwen4-abliterated', 'qwen4-abliterated-fast')
HEADER_TIMEOUT_MS = 1_800_000
CHUNK_TIMEOUT_MS = 1_800_000


class SyncError(RuntimeError):
    """A config, probe or write step failed; the caller prints the message."""


class EndpointMissing(SyncError):
    pass


def default_key_path():
    return ROOT / 'data' / 'secrets' / 'api-key.txt'


def config_candidates():
    base = Path(os.environ.get('XDG_CONFIG_HOME') or (Path.home() / '.config')) / 'opencode'
    return [base / 'opencode.json', base / 'opencode.jsonc']


def default_config_path():
    for path in config_candidates():
        if path.exists():
            return path
    return config_candidates()[0]


def strip_jsonc(text):
    """Return (json_text, had_comments). Trailing commas are removed as well."""
    out, i, n, in_string, had_comments = [], 0, len(text), False, False
    while i < n:
        char = text[i]
        if in_string:
            out.append(char)
            if char == '\\' and i + 1 < n:
                out.append(text[i + 1]); i += 2; continue
            if char == '"':
                in_string = False
            i += 1; continue
        if char == '"':
            in_string = True; out.append(char); i += 1; continue
        if char == '/' and i + 1 < n and text[i + 1] == '/':
            had_comments = True; out.append(" "); i += 2
            while i < n and text[i] not in '\r\n':
                i += 1
            continue
        if char == '/' and i + 1 < n and text[i + 1] == '*':
            had_comments = True; out.append(" "); i += 2
            while i + 1 < n and not (text[i] == '*' and text[i + 1] == '/'):
                i += 1
            if i + 1 >= n: raise SyncError("unterminated JSONC comment")
            i += 2; continue
        out.append(char); i += 1
    clean = ''.join(out)

    out, i, n, in_string = [], 0, len(clean), False
    while i < n:
        char = clean[i]
        if in_string:
            out.append(char)
            if char == '\\' and i + 1 < n:
                out.append(clean[i + 1]); i += 2; continue
            if char == '"':
                in_string = False
            i += 1; continue
        if char == '"':
            in_string = True; out.append(char); i += 1; continue
        if char == ',':
            j = i + 1
            while j < n and clean[j] in ' \t\r\n':
                j += 1
            if j < n and clean[j] in '}]':
                i += 1; continue
        out.append(char); i += 1
    return ''.join(out), had_comments


def _config_bytes(path):
    try:
        return Path(path).read_bytes()
    except FileNotFoundError:
        return None


def _parse_config(path, snapshot):
    if snapshot is None:
        return {}, False
    text = snapshot.decode('utf-8-sig')
    clean, had_comments = strip_jsonc(text)
    try:
        def reject_nonfinite(value):
            raise SyncError(f'{path}: invalid non-finite JSON number {value!r}')

        def finite_float(value):
            number = float(value)
            return number if math.isfinite(number) else reject_nonfinite(value)

        def unique(pairs):
            obj = {}
            for k, v in pairs:
                if k in obj: raise SyncError(f"duplicate JSON key: {k}")
                obj[k] = v
            return obj
        config = json.loads(clean, object_pairs_hook=unique, parse_constant=reject_nonfinite, parse_float=finite_float)
    except json.JSONDecodeError as exc:
        raise SyncError(f'{path}: invalid JSON/JSONC: {exc}') from exc
    if not isinstance(config, dict):
        raise SyncError(f'{path}: top-level value must be an object')
    return config, had_comments


def read_config(path):
    return _parse_config(path, _config_bytes(path))


def _require_unchanged(path, expected):
    if _config_bytes(path) != expected:
        raise SyncError(f'{path}: config changed during sync; nothing overwritten, retry synchronization')


def atomic_text(path, text, *, before_replace=None):
    """Replace a file atomically, including on Windows."""
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as handle:
            handle.write(text); handle.flush(); os.fsync(handle.fileno())
        if before_replace is not None:
            before_replace()
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def backup(path, *, snapshot):
    path = Path(path)
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    for counter in range(1, 10001):
        suffix = '' if counter == 1 else f'-{counter - 1}'
        target = path.with_name(f'{path.name}.bak-{stamp}{suffix}')
        try:
            handle = target.open('xb')
        except FileExistsError:
            continue
        try:
            with handle:
                handle.write(snapshot)
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            target.unlink(missing_ok=True)
            raise
        return target
    raise SyncError(f'{path}: could not allocate a unique backup name')


def read_key(path):
    if path is None:
        return ''
    path = Path(path).expanduser()
    if not path.exists():
        return ''
    return path.read_text(encoding='ascii', errors='ignore').strip()


def key_reference(path):
    """Render an OpenCode {file:...} reference, keeping it under ~ when possible."""
    resolved = Path(path).expanduser().resolve()
    try:
        relative = resolved.relative_to(Path.home().resolve())
        target = '~/' + relative.as_posix()
    except ValueError:
        target = resolved.as_posix()
    return '{file:' + target + '}'


def resolve_secret(value):
    if not value:
        return ''
    if value.startswith('{file:') and value.endswith('}'):
        path = Path(os.path.expanduser(value[6:-1]))
        return path.read_text(encoding='ascii', errors='ignore').strip() if path.exists() else ''
    if value.startswith('{env:') and value.endswith('}'):
        return os.environ.get(value[5:-1], '')
    return value


def _local_url(url, *, provider=False):
    # This project owns a local API key. Never send it through an HTTP proxy,
    # redirect, DNS lookup, or to a remote host selected by mutable JSONC.
    try:
        p = urlsplit(url)
        port = p.port
        if p.scheme != 'http' or p.hostname not in ('127.0.0.1', 'localhost') or p.username is not None or p.password is not None or p.query or p.fragment or port is None or not 1 <= port <= 65535:
            raise ValueError('not explicit HTTP loopback')
        if provider and p.path != '/v1': raise ValueError('provider path must be /v1')
        return p, port
    except (ValueError, TypeError, AttributeError) as exc:
        raise SyncError('only explicit HTTP loopback URLs are supported by this local connector') from exc


def _request_json(url, key='', timeout=20.0, body=None):
    p, port = _local_url(url)
    headers = {'Authorization': f'Bearer {key}'} if key else {}
    if body is not None: headers['Content-Type'] = 'application/json'
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=timeout)
    try:
        connection.request('POST' if body is not None else 'GET', p.path, body=body, headers=headers)
        response = connection.getresponse()
        if response.status == 404: raise EndpointMissing(f'local endpoint {p.path}: HTTP 404')
        if response.status != 200: raise SyncError(f'local endpoint {p.path}: HTTP {response.status}')
        raw = response.read(32*1024*1024+1)
        if len(raw)>32*1024*1024: raise SyncError('local API response too large')
        return json.loads(raw.decode('utf-8'))
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise SyncError(f'local endpoint {p.path}: request failed ({type(exc).__name__})') from exc
    finally: connection.close()


def probe_server(host=DEFAULT_HOST, port=DEFAULT_PORT, key='', *, model_id=None, context=None, timeout=20.0):
    """Read the live model id, context window and chat-template capabilities."""
    base = f'http://{host}:{int(port)}'
    try:
        props = _request_json(base + '/props', key, timeout)
    except EndpointMissing:
        props = {}
    if not isinstance(props, dict):
        raise SyncError('/props must return an object')
    inventory = _request_json(base + '/v1/models', key, timeout)
    models = inventory.get('data') if isinstance(inventory, dict) else None
    if not isinstance(models, list) or not models or any(
        not isinstance(item, dict) or not isinstance(item.get('id'), str) or not item['id'].strip()
        for item in models
    ):
        raise SyncError('/v1/models did not report a valid non-empty list of model IDs')
    ids = {item['id'] for item in models}
    declared_id = props.get('model_alias')
    # Список моделей подтверждает alias, а не только наличие ответа от порта.
    if declared_id is not None and (not isinstance(declared_id, str) or declared_id not in ids):
        raise SyncError('/props model alias does not match /v1/models')
    model_id = model_id if model_id is not None else (declared_id or (next(iter(ids)) if len(ids) == 1 else None))
    if not isinstance(model_id, str) or model_id not in ids:
        raise SyncError(f'{base}: no unambiguous active model id; pass an ID from /v1/models')
    defaults = props.get('default_generation_settings', {})
    if not isinstance(defaults, dict):
        raise SyncError('/props default_generation_settings must be an object')
    found_ctx = defaults.get('n_ctx', props.get('n_ctx'))
    if found_ctx is not None and (type(found_ctx) is not int or found_ctx <= 0):
        raise SyncError('/props n_ctx must be a positive integer')
    context = found_ctx if context is None else context
    if type(context) is not int or context <= 0:
        raise SyncError(f'{base}: server did not report a positive integer n_ctx; pass --context')
    caps = props.get('chat_template_caps', {})
    if not isinstance(caps, dict):
        raise SyncError('/props chat_template_caps must be an object')
    modalities = props.get('modalities')
    try:
        adapters = _request_json(base + '/lora-adapters', key, timeout)
    except EndpointMissing:
        # Legacy backends may have no adapter endpoint.
        adapters = None
    else:
        if not isinstance(adapters, list) or any(
            not isinstance(a, dict) or not isinstance(a.get('path'), str) or not a['path']
            or type(a.get('scale')) not in (int, float) for a in adapters
        ):
            raise SyncError('Invalid /lora-adapters response; cannot determine LoRA state')
    multilingual = None if adapters is None else any(
        adapter['scale'] == 1
        and str(adapter.get('path', '')).replace('\\', '/').rsplit('/', 1)[-1]
        == 'qwen4-35b-a3b-multilingual-fix.gguf'
        for adapter in adapters
    )
    return {
        'multilingual_lora': multilingual,
        'vision': isinstance(modalities, dict) and modalities.get('vision') is True,
        'base_url': base + '/v1',
        'model_id': str(model_id),
        'context': int(context),
        'caps': caps,
    }


def output_limits(context):
    return min(8192, max(1024, context // 2)), min(4096, max(1024, context - 2048))


def build_provider(*, port, key_ref='', model_id, context, caps=None, display=DEFAULT_DISPLAY,
                   host=DEFAULT_HOST, vision=False, multilingual_lora=False):
    high_output, fast_output = output_limits(context)
    capabilities = {'tools': True, 'input': ['text', 'image'] if vision else ['text'], 'output': ['text']}
    settings = {
        'baseURL': f'http://{host}:{int(port)}/v1',
        'headerTimeout': HEADER_TIMEOUT_MS,
        'chunkTimeout': CHUNK_TIMEOUT_MS,
    }
    if key_ref:
        settings['apiKey'] = key_ref

    high = {
        'modelID': model_id,
        'name': f'{display} (Thinking HIGH)',
        'limit': {'context': context, 'output': high_output},
        'capabilities': dict(capabilities),
    }
    fast = {
        'modelID': model_id,
        'name': f'{display} (Thinking OFF)',
        'limit': {'context': context, 'output': fast_output},
        'capabilities': dict(capabilities),
    }
    caps = caps or {}
    if caps.get('supports_reasoning_effort', True):
        levels = caps.get('reasoning_effort_levels') or ['low', 'high', 'xhigh']
        effort = 'high' if 'high' in levels else levels[-1]
        high['body'] = {'chat_template_kwargs': {'reasoning_effort': effort, 'enable_thinking': True}}
        fast['body'] = {'chat_template_kwargs': {'reasoning_effort': 'off', 'enable_thinking': False}}

    defaults = {'temperature': 0.5}
    if multilingual_lora:
        preset_file = Path(__file__).resolve().parents[2] / 'config' / 'lora-sampling.json'
        presets = json.loads(preset_file.read_text(encoding='utf-8'))
        defaults = presets['thinking']
        for model, preset in ((high, defaults), (fast, presets['non_thinking'])):
            model.setdefault('body', {}).update(preset)

    return {
        'name': f'Qwen4 Abliterated (llama.cpp {int(port)})',
        'package': PACKAGE,
        'settings': settings,
        'body': defaults,
        'compatibility': {'reasoningField': 'reasoning_content', 'maxTokensField': 'max_tokens'},
        'models': {MODEL_KEYS[0]: high, MODEL_KEYS[1]: fast},
    }


@dataclasses.dataclass(frozen=True)
class SyncResult:
    config_path: Path
    provider_id: str
    model_id: str
    context: int
    changed: bool
    backup_path: Path | None
    key_reference: str


def _has_lora_preset(provider):
    if not isinstance(provider, dict):
        return False
    models = provider.get('models')
    items = [provider, *models.values()] if isinstance(models, dict) else [provider]
    return any(isinstance(item, dict) and isinstance(item.get('body'), dict)
               and 'repeat_penalty' in item['body'] for item in items)


def sync(*, config_path=None, host=DEFAULT_HOST, port=DEFAULT_PORT, provider_id=DEFAULT_PROVIDER_ID,
         key_file=default_key_path(), context=None, model_id=None, display=DEFAULT_DISPLAY,
         set_default=False, check=False, allow_comment_loss=False, backup_config=True,
         offline=False, timeout=20.0):
    path = Path(config_path).expanduser() if config_path else default_config_path()
    initial_snapshot = _config_bytes(path)
    initial, _ = _parse_config(path, initial_snapshot)
    _local_url(f'http://{host}:{int(port)}/v1', provider=True)

    key_path = Path(key_file).expanduser() if key_file is not None else None
    key = read_key(key_path)
    key_ref = key_reference(key_path) if key else ''

    if offline:
        if not model_id or not context:
            raise SyncError('--offline requires both --model-id and --context')
        info = {'model_id': model_id, 'context': int(context), 'caps': {}, 'multilingual_lora': None}
    else:
        info = probe_server(host, port, key, model_id=model_id, context=context, timeout=timeout)
        info['model_id'] = model_id or info['model_id']
        info['context'] = int(context or info['context'])

    provider = build_provider(port=port, key_ref=key_ref, model_id=info['model_id'],
                              context=info['context'], caps=info['caps'], display=display, host=host,
                              vision=info.get('vision', False),
                              multilingual_lora=info.get('multilingual_lora', False))

    # Probe can take seconds. Merge into the newest config without overwriting
    # a competing edit to the managed provider or explicitly requested default.
    snapshot = _config_bytes(path)
    if initial_snapshot is not None and snapshot is None:
        raise SyncError(f'{path}: config was removed during probe; retry synchronization')
    config, had_comments = _parse_config(path, snapshot)
    initial_providers = initial.get('providers')
    before = initial_providers.get(provider_id) if isinstance(initial_providers, dict) else None
    providers = config.get('providers')
    if providers is None:
        providers = {}
    if not isinstance(providers, dict):
        raise SyncError(f'{path}: "providers" must be an object')
    previous = providers.get(provider_id)
    if (not _json_equal(previous, before) or (set_default and initial.get('model') != config.get('model'))):
        raise SyncError(f'{path}: managed provider or default changed during probe; retry synchronization')
    if info['multilingual_lora'] is None and isinstance(previous, dict):
        # A legacy 404 is not evidence that the adapter was unloaded. Refresh
        # known fields but retain sampling, including explicit zero values.
        if 'body' in previous:
            provider['body'] = previous['body']
        prior_models = previous.get('models')
        for name, model in provider['models'].items():
            old = prior_models.get(name) if isinstance(prior_models, dict) else None
            if not isinstance(old, dict):
                continue
            if offline:
                for field in ('body', 'capabilities'):
                    if field in old:
                        model[field] = old[field]
                    else:
                        model.pop(field, None)
            elif isinstance(old.get('body'), dict):
                sampling = {k: v for k, v in old['body'].items() if k != 'chat_template_kwargs'}
                if sampling:
                    model.setdefault('body', {}).update(sampling)
    desired_default = f'{provider_id}/{MODEL_KEYS[0]}' if set_default else None
    changed = not _json_equal(providers.get(provider_id), provider) or (
        desired_default is not None and config.get('model') != desired_default)

    saved = None
    if changed and not check:
        if had_comments and not allow_comment_loss:
            raise SyncError(f'{path}: contains JSONC comments; rewriting would drop them '
                            '(pass --allow-comment-loss to accept that)')
        if snapshot is None:
            config.setdefault('$schema', SCHEMA)
        providers[provider_id] = provider
        config['providers'] = providers
        if desired_default is not None:
            config['model'] = desired_default
        text = json.dumps(config, ensure_ascii=False, indent=2, allow_nan=False) + '\n'
        if backup_config and snapshot is not None:
            saved = backup(path, snapshot=snapshot)
        # Even with atomic replacement, external writers do not participate in
        # an atomic compare-and-swap. Check as late as the filesystem permits.
        atomic_text(path, text, before_replace=lambda: _require_unchanged(path, snapshot))

    return SyncResult(path, provider_id, info['model_id'], info['context'], changed, saved, key_ref)


def _json_equal(left, right):
    # JSON различает true/false и числа; Python считает True == 1.
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_json_equal(value, right[key]) for key, value in left.items())
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_json_equal(a, b) for a, b in zip(left, right))
    if type(left) in (int, float) and type(right) in (int, float):
        return left == right
    return type(left) is type(right) and left == right



def verify(*, config_path=None, provider_id=DEFAULT_PROVIDER_ID, strict_context=True,
           chat=False, timeout=20.0, expected_port=None):
    path = Path(config_path).expanduser() if config_path else default_config_path()
    config, _ = read_config(path)
    providers = config.get('providers')
    provider = providers.get(provider_id) if isinstance(providers, dict) else None
    if not isinstance(provider, dict):
        raise SyncError(f'{path}: provider {provider_id!r} is not registered')
    settings = provider.get('settings')
    if not isinstance(settings, dict):
        raise SyncError(f'provider {provider_id}: settings must be an object')
    base_url = settings.get('baseURL')
    if not base_url:
        raise SyncError(f'provider {provider_id}: settings.baseURL is missing')
    parts, port = _local_url(base_url, provider=True)
    if expected_port is not None and port != expected_port:
        raise SyncError(f'provider {provider_id} port {port} does not match the managed server ({expected_port}); run sync')
    key = resolve_secret(settings.get('apiKey', ''))
    info = probe_server(parts.hostname, port, key, timeout=timeout)

    models = provider.get('models')
    if not isinstance(models, dict):
        raise SyncError(f'provider {provider_id}: models must be an object')
    expected_input = ['text', 'image'] if info.get('vision') else ['text']
    for model_key in MODEL_KEYS:
        model = models.get(model_key)
        capabilities = model.get('capabilities') if isinstance(model, dict) else None
        configured_input = capabilities.get('input') if isinstance(capabilities, dict) else None
        if configured_input != expected_input:
            raise SyncError(f'provider {provider_id} model {model_key} input capabilities '
                            f'{configured_input!r} do not match live vision={bool(info.get("vision"))}; '
                            'run sync_opencode.py')

    mapped_ids = {entry.get('modelID') for entry in models.values() if isinstance(entry, dict)}
    if mapped_ids != {info['model_id']}:
        raise SyncError(f'provider {provider_id} maps {sorted(x for x in mapped_ids if x)} '
                        f'but the server serves {info["model_id"]!r}')
    limits = [entry.get('limit') for entry in models.values() if isinstance(entry, dict)]
    if any(not isinstance(limit, dict) or type(limit.get('context')) is not int or limit['context'] <= 0 for limit in limits):
        raise SyncError(f'provider {provider_id}: model limits must contain a positive integer context')
    configured_ctx = {limit['context'] for limit in limits}
    if strict_context and configured_ctx != {info['context']}:
        raise SyncError(f'provider {provider_id} context {sorted(x for x in configured_ctx if x)} '
                        f'does not match the live server context {info["context"]} '
                        '(run sync_opencode.py; or pass --allow-context-mismatch)')

    if info['multilingual_lora']:
        expected = build_provider(port=port, model_id=info['model_id'], context=info['context'],
                                  caps=info['caps'], multilingual_lora=True)
        for label, actual, wanted in [(provider_id, provider, expected)] + [
                (k, models[k], expected['models'][k]) for k in MODEL_KEYS]:
            body = actual.get('body')
            if not isinstance(body, dict) or any(k not in body or not _json_equal(body[k], v) for k, v in wanted['body'].items()):
                raise SyncError(f'{label}: LoRA sampling preset mismatch; run sync_opencode.py')
    elif _has_lora_preset(provider):
        raise SyncError('LoRA presets configured but active adapter not confirmed; check server before sync_opencode.py')

    answer = None
    if chat:
        slots = _request_json(f'http://{parts.hostname}:{port}/slots', key, timeout)
        if not isinstance(slots, list) or not slots or any(not isinstance(slot, dict) or slot.get('is_processing') is not False for slot in slots):
            raise SyncError('cannot prove all server slots idle; chat smoke not sent')
        body = json.dumps({'model': info['model_id'], 'max_tokens': 32, 'temperature': 0, 'stream': False,
                           'chat_template_kwargs': {'enable_thinking': False},
                           'messages': [{'role': 'user', 'content': 'Reply with exactly: OK'}]}).encode()
        raw = _request_json(base_url + '/chat/completions', key, timeout, body)
        choices = raw.get('choices') if isinstance(raw, dict) else None
        if not isinstance(choices, list) or len(choices)!=1 or not isinstance(choices[0],dict):
            raise SyncError('chat completion returned invalid choices')
        choice=choices[0]; message=choice.get('message')
        if not isinstance(message, dict): raise SyncError('chat completion returned an invalid message')
        answer=message.get('content')
        if raw.get('model')!=info['model_id'] or choice.get('finish_reason')!='stop' or message.get('role')!='assistant' or answer!='OK' or message.get('tool_calls'):
            raise SyncError('chat smoke did not return exact OK with stop and expected model')

    return {'path': path, 'provider_id': provider_id, 'base_url': base_url,
            'model_id': info['model_id'], 'context': info['context'], 'answer': answer}
