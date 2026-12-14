import json, os, subprocess, sys, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from opencode_provider import *
import opencode_provider as provider_module

KEY = 'unit-test-key'
ALIAS = 'qwen4-test-model'


class FakeServer:
    def __init__(self, alias=ALIAS, context=32768, caps=None, key=KEY):
        self.alias, self.context, self.key = alias, context, key
        self.modalities = None
        self.adapters = 404
        self.caps = caps if caps is not None else {
            'supports_reasoning_effort': True, 'reasoning_effort_levels': ['low', 'high']}
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                outer.handle(self)

            def do_POST(self):
                outer.handle(self)

        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.port = self.httpd.server_address[1]
        # shutdown() waits for the next poll even when the last request is done.
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       kwargs={'poll_interval': 0.01}, daemon=True)
        self.thread.start()

    def handle(self, request):
        if self.key and request.headers.get('Authorization') != f'Bearer {self.key}':
            request.send_error(401)
            return
        if request.path == '/props':
            payload = {'model_alias': self.alias,
                       'default_generation_settings': {'n_ctx': self.context},
                       'chat_template_caps': self.caps}
            if self.modalities is not None:
                payload['modalities'] = self.modalities
        elif request.path == '/v1/models':
            payload = {'data': [{'id': self.alias}]}
        elif request.path == '/lora-adapters':
            if isinstance(self.adapters, int):
                request.send_error(self.adapters)
                return
            payload = self.adapters
        elif request.path == '/slots':
            payload = [{'is_processing': False}]
        elif request.path == '/v1/chat/completions':
            length = int(request.headers.get('Content-Length', 0))
            request.rfile.read(length)
            payload = {'model': self.alias, 'choices': [{'finish_reason': 'stop', 'message': {'role': 'assistant', 'content': 'OK'}}]}
        else:
            request.send_error(404)
            return
        body = json.dumps(payload).encode()
        request.send_response(200)
        request.send_header('Content-Type', 'application/json')
        request.send_header('Content-Length', str(len(body)))
        request.end_headers()
        request.wfile.write(body)

    def close(self):
        self.httpd.shutdown()
        self.thread.join()
        self.httpd.server_close()


class ProviderTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.config = self.root / 'opencode.json'
        self.key = self.root / 'api-key.txt'
        self.key.write_text(KEY, encoding='ascii')
        self.server = FakeServer()

    def tearDown(self):
        self.server.close()
        self.temp.cleanup()

    def seed(self, extra=''):
        self.config.write_text(json.dumps({
            '$schema': SCHEMA,
            'model': 'lmstudio/keep',
            'providers': {'lmstudio': {'name': 'Keep me',
                                       'settings': {'baseURL': 'http://127.0.0.1:18081/v1'}}},
        }, indent=2) + extra + '\n', encoding='utf-8')

    def sync(self, **kwargs):
        options = dict(config_path=self.config, port=self.server.port, key_file=self.key, timeout=5)
        options.update(kwargs)
        return sync(**options)

    def test_verify_rejects_stale_managed_port_before_api_request(self):
        self.sync()
        with mock.patch.object(provider_module, '_request_json') as request:
            with self.assertRaisesRegex(SyncError, 'does not match the managed server'):
                verify(config_path=self.config, expected_port=self.server.port + 1, chat=True)
        request.assert_not_called()

    def test_live_probe_requires_consistent_model_inventory_and_typed_context(self):
        self.seed()
        before = self.config.read_bytes()
        good_props = {'model_alias': ALIAS, 'default_generation_settings': {'n_ctx': 32768}}
        good_inventory = {'data': [{'id': ALIAS}]}
        cases = [(good_props, {'data': []}), (good_props, {'data': [{'id': 'other'}]}),
                 ([], good_inventory), (good_props, []),
                 *[({'model_alias': ALIAS, 'n_ctx': value}, good_inventory) for value in (True, -16, 123.6)],
                 (dict(good_props, chat_template_caps=[]), good_inventory)]
        for props, inventory in cases:
            with self.subTest(props=props, inventory=inventory):
                with mock.patch.object(provider_module, '_request_json', side_effect=[props, inventory, []]):
                    with self.assertRaises(SyncError):
                        self.sync()
                self.assertEqual(self.config.read_bytes(), before)

    def test_probe_preserves_concurrent_unrelated_provider_and_theme(self):
        self.seed()
        def probe(*args, **kwargs):
            current=json.loads(self.config.read_text(encoding='utf-8'))
            current['theme']='new-theme'
            current['providers']['other']={'name':'new-provider'}
            self.config.write_text(json.dumps(current),encoding='utf-8')
            return {'model_id':ALIAS,'context':32768,'caps':{},'multilingual_lora':False}
        with mock.patch.object(provider_module,'probe_server',side_effect=probe):
            result=self.sync()
        final=json.loads(self.config.read_text(encoding='utf-8'))
        self.assertEqual(final['theme'],'new-theme')
        self.assertEqual(final['providers']['other'],{'name':'new-provider'})
        self.assertIn(DEFAULT_PROVIDER_ID,final['providers'])
        self.assertEqual(json.loads(result.backup_path.read_text(encoding='utf-8'))['theme'],'new-theme')

    def test_managed_provider_change_during_probe_stops(self):
        self.seed()
        def probe(*args, **kwargs):
            current=json.loads(self.config.read_text(encoding='utf-8'))
            current['providers'][DEFAULT_PROVIDER_ID]={'name':'manual'}
            self.config.write_text(json.dumps(current),encoding='utf-8')
            return {'model_id':ALIAS,'context':32768,'caps':{},'multilingual_lora':False}
        with mock.patch.object(provider_module,'probe_server',side_effect=probe):
            with self.assertRaisesRegex(SyncError,'changed during probe'):
                self.sync()
        self.assertEqual(json.loads(self.config.read_text(encoding='utf-8'))['providers'][DEFAULT_PROVIDER_ID],{'name':'manual'})

    def test_late_write_conflict_stops_without_replacing_config(self):
        self.seed()
        real=provider_module.atomic_text
        def atomic(path,text,*,before_replace):
            def race():
                path.write_bytes(b'{"theme":"late edit"}')
                before_replace()
            return real(path,text,before_replace=race)
        with mock.patch.object(provider_module,'atomic_text',side_effect=atomic):
            with self.assertRaisesRegex(SyncError,'config changed during sync'):
                self.sync(offline=True,model_id=ALIAS,context=32768)
        self.assertEqual(self.config.read_bytes(),b'{"theme":"late edit"}')
        self.assertEqual(len(list(self.root.glob('.opencode.json.*'))),0)

    def test_strip_jsonc(self):
        text = '''{
          // keep this string intact: "http://example.test/a//b"
          "url": "http://example.test/a/*b*/",
          "list": [1, 2,],
        }'''
        clean, had_comments = strip_jsonc(text)
        self.assertTrue(had_comments)
        self.assertEqual(json.loads(clean), {'url': 'http://example.test/a/*b*/', 'list': [1, 2]})

    def test_output_limits(self):
        self.assertEqual(output_limits(131072), (8192, 4096))
        self.assertEqual(output_limits(16384), (8192, 4096))
        self.assertEqual(output_limits(4096), (2048, 2048))

    def test_build_provider_uses_host(self):
        provider = build_provider(port=1234, model_id='m', context=8192, host='gpu-box')
        self.assertEqual(provider['settings']['baseURL'], 'http://gpu-box:1234/v1')
        self.assertEqual(provider['models']['qwen4-abliterated-fast']['limit']['output'], 4096)

    def test_sync_is_idempotent(self):
        self.seed()
        first = self.sync()
        self.assertTrue(first.changed)
        self.assertEqual(first.model_id, ALIAS)
        self.assertEqual(first.context, 32768)
        text = self.config.read_text(encoding='utf-8')

        second = self.sync()
        self.assertFalse(second.changed)
        self.assertIsNone(second.backup_path)
        self.assertEqual(self.config.read_text(encoding='utf-8'), text)

        config = read_config(self.config)[0]
        self.assertEqual(config['model'], 'lmstudio/keep')
        self.assertIn('lmstudio', config['providers'])
        provider = config['providers']['qwen4-abl']
        self.assertEqual(provider['settings']['baseURL'], f'http://127.0.0.1:{self.server.port}/v1')
        self.assertEqual(provider['settings']['apiKey'], key_reference(self.key))
        high = provider['models']['qwen4-abliterated']
        self.assertEqual(high['limit'], {'context': 32768, 'output': 8192})
        self.assertEqual(high['body']['chat_template_kwargs']['reasoning_effort'], 'high')
        self.assertEqual(len(list(self.root.glob('opencode.json.bak-*'))), 1)

    def test_sync_cli_persists_config_and_second_sync_does_not_rewrite(self):
        self.seed()
        script = Path(__file__).resolve().parents[2] / 'integrations' / 'opencode' / 'sync_opencode.py'
        command = [sys.executable, '-B', str(script), '--config', str(self.config),
                   '--port', str(self.server.port), '--key-file', str(self.key), '--no-backup']
        first = subprocess.run(command, cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, encoding='utf-8', errors='replace', check=False)
        self.assertEqual(first.returncode, 0, first.stdout)
        self.assertIn('[changed]', first.stdout)
        first_bytes = self.config.read_bytes()
        first_mtime = self.config.stat().st_mtime_ns
        second = subprocess.run(command, cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding='utf-8', errors='replace', check=False)
        self.assertEqual(second.returncode, 0, second.stdout)
        self.assertIn('[up to date]', second.stdout)
        self.assertEqual(self.config.read_bytes(), first_bytes)
        self.assertEqual(self.config.stat().st_mtime_ns, first_mtime)

    def test_sync_tracks_live_vision_for_both_models(self):
        self.seed()
        for modalities, expected in (
            (None, ['text']),
            ({'vision': True}, ['text', 'image']),
            ({'vision': False}, ['text']),
        ):
            with self.subTest(modalities=modalities):
                self.server.modalities = modalities
                self.assertTrue(self.sync().changed)
                provider = read_config(self.config)[0]['providers']['qwen4-abl']
                models = provider['models']
                self.assertEqual(provider['body'], {'temperature': 0.5})
                for name in MODEL_KEYS:
                    self.assertEqual(models[name]['capabilities'],
                                     {'tools': True, 'input': expected, 'output': ['text']})
                self.assertFalse(self.sync().changed)

    def test_lora_probe_failure_preserves_config_and_verify_rejects_drift(self):
        self.seed()
        active = [{'path':'qwen4-35b-a3b-multilingual-fix.gguf','scale':1.0}]
        self.server.adapters = active
        self.sync()
        verify(config_path=self.config)
        original = self.config.read_bytes()
        for bad in (503, {}, [{}]):
            self.server.adapters = bad
            with self.assertRaises(SyncError): self.sync()
            with self.assertRaises(SyncError): verify(config_path=self.config)
            self.assertEqual(self.config.read_bytes(), original)
        self.server.adapters = active
        for key in MODEL_KEYS:
            config = read_config(self.config)[0]
            del config['providers'][DEFAULT_PROVIDER_ID]['models'][key]['body']['min_p']
            self.config.write_text(json.dumps(config), encoding='utf-8')
            with self.assertRaisesRegex(SyncError, key): verify(config_path=self.config)
            self.sync()
        self.server.adapters = []
        with self.assertRaises(SyncError): verify(config_path=self.config)
        self.assertTrue(self.sync().changed)
        verify(config_path=self.config)
        self.assertFalse(self.sync().changed)

    def test_lora_rejects_boolean_in_numeric_sampling_and_repairs_it(self):
        self.seed()
        self.server.adapters = [{'path':'qwen4-35b-a3b-multilingual-fix.gguf','scale':1.0}]
        self.sync()
        data = read_config(self.config)[0]
        body = data['providers'][DEFAULT_PROVIDER_ID]['models'][MODEL_KEYS[0]]['body']
        self.assertEqual(body['min_p'], 0.0)
        body['min_p'] = False
        self.config.write_text(json.dumps(data), encoding='utf-8')
        with self.assertRaisesRegex(SyncError, 'sampling preset mismatch'):
            verify(config_path=self.config)
        self.assertTrue(self.sync().changed)
        verify(config_path=self.config)

    def test_unknown_lora_preserves_sampling_but_allows_sync(self):
        self.seed()
        self.server.adapters = [{'path': 'qwen4-35b-a3b-multilingual-fix.gguf', 'scale': 1}]
        self.server.modalities = {'vision': True}
        self.sync()
        def current():
            return read_config(self.config)[0]['providers'][DEFAULT_PROVIDER_ID]
        original = current()
        self.server.adapters = 404
        before = self.config.read_bytes()
        with self.assertRaises(SyncError):
            verify(config_path=self.config)
        for offline in (False, True):
            with self.subTest(offline=offline):
                opts = dict(offline=offline, model_id=ALIAS, context=32768)
                self.assertFalse(self.sync(**opts).changed)
                self.assertEqual(self.config.read_bytes(), before)
                opts['context'] = 16384
                self.assertTrue(self.sync(check=True, **opts).changed)
                self.assertEqual(self.config.read_bytes(), before)
                self.assertTrue(self.sync(**opts).changed)
                updated = current()
                self.assertEqual(updated['body'], original['body'])
                for key in MODEL_KEYS:
                    model = updated['models'][key]
                    self.assertEqual(model['limit']['context'], 16384)
                    self.assertEqual(model['body'], original['models'][key]['body'])
                    self.assertEqual(model['capabilities']['input'], ['text', 'image'])
                self.assertFalse(self.sync(**opts).changed)
                self.sync(context=32768)
                before = self.config.read_bytes()
        self.server.adapters = []
        self.assertTrue(self.sync().changed)
        self.assertEqual(current()['body'], {'temperature': 0.5})
        for key in MODEL_KEYS:
            self.assertNotIn('repeat_penalty', current()['models'][key]['body'])
        verify(config_path=self.config)

    def test_check_does_not_write(self):
        self.seed()
        before = self.config.read_text(encoding='utf-8')
        result = self.sync(check=True)
        self.assertTrue(result.changed)
        self.assertEqual(self.config.read_text(encoding='utf-8'), before)
        self.assertEqual(list(self.root.glob('opencode.json.bak-*')), [])

    def test_no_key(self):
        self.server.close()
        self.server = FakeServer(key=None)
        self.seed()
        self.sync(key_file=None)
        provider = read_config(self.config)[0]['providers']['qwen4-abl']
        self.assertNotIn('apiKey', provider['settings'])

    def test_offline_requires_overrides(self):
        self.seed()
        with self.assertRaises(SyncError):
            self.sync(offline=True)
        result = self.sync(offline=True, model_id='offline-model', context=8192)
        self.assertTrue(result.changed)
        provider = read_config(self.config)[0]['providers']['qwen4-abl']
        self.assertEqual(provider['models']['qwen4-abliterated']['modelID'], 'offline-model')
        self.assertEqual(provider['models']['qwen4-abliterated']['limit']['context'], 8192)

    def test_comments_are_protected(self):
        self.seed('// hand-written comment')
        with self.assertRaises(SyncError):
            self.sync()
        self.assertIn('hand-written comment', self.config.read_text(encoding='utf-8'))
        self.assertNotIn('qwen4-abl', read_config(self.config)[0]['providers'])

        self.sync(allow_comment_loss=True)
        self.assertIn('qwen4-abl', read_config(self.config)[0]['providers'])

    def test_set_default(self):
        self.seed()
        self.sync(set_default=True)
        self.assertEqual(read_config(self.config)[0]['model'], 'qwen4-abl/qwen4-abliterated')
        self.assertFalse(self.sync(set_default=True).changed)

    def test_caps_without_reasoning_effort(self):
        self.server.close()
        self.server = FakeServer(caps={'supports_reasoning_effort': False})
        self.seed()
        self.sync()
        for model in read_config(self.config)[0]['providers']['qwen4-abl']['models'].values():
            self.assertNotIn('body', model)

    def test_verify_and_chat(self):
        self.seed()
        self.sync()
        result = verify(config_path=self.config, chat=True, timeout=5)
        self.assertEqual(result['model_id'], ALIAS)
        self.assertEqual(result['context'], 32768)

        config = read_config(self.config)[0]
        for model in config['providers']['qwen4-abl']['models'].values():
            model['limit']['context'] = 16384
        self.config.write_text(json.dumps(config, indent=2) + '\n', encoding='utf-8')
        with self.assertRaises(SyncError):
            verify(config_path=self.config, timeout=5)
        verify(config_path=self.config, strict_context=False, timeout=5)

    def test_verify_tracks_live_vision_for_both_models_without_writing(self):
        self.seed()
        self.server.modalities = None
        self.sync()
        original = self.config.read_bytes()
        verify(config_path=self.config, timeout=5)
        self.assertEqual(self.config.read_bytes(), original)

        self.server.modalities = {'vision': True}
        with self.assertRaisesRegex(SyncError, 'vision=True.*sync_opencode.py'):
            verify(config_path=self.config, strict_context=False, timeout=5)
        self.assertEqual(self.config.read_bytes(), original)

        self.sync()
        self.assertTrue(all(read_config(self.config)[0]['providers']['qwen4-abl']['models'][key]
                            ['capabilities']['input'] == ['text', 'image'] for key in MODEL_KEYS))
        vision_config = self.config.read_bytes()
        verify(config_path=self.config, timeout=5)
        self.assertEqual(self.config.read_bytes(), vision_config)

        self.server.modalities = {'vision': False}
        with self.assertRaisesRegex(SyncError, 'vision=False.*sync_opencode.py'):
            verify(config_path=self.config, timeout=5)
        self.assertEqual(self.config.read_bytes(), vision_config)

    def test_verify_rejects_high_fast_vision_drift_independently_and_sync_repairs_it(self):
        self.seed()
        self.server.modalities = {'vision': True}
        self.sync()
        for model_key in MODEL_KEYS:
            with self.subTest(model_key=model_key):
                config = read_config(self.config)[0]
                config['providers']['qwen4-abl']['models'][model_key]['capabilities']['input'] = ['text']
                self.config.write_text(json.dumps(config, indent=2) + '\n', encoding='utf-8')
                before = self.config.read_bytes()
                with self.assertRaisesRegex(SyncError, model_key):
                    verify(config_path=self.config, timeout=5)
                self.assertEqual(self.config.read_bytes(), before, 'verify modified the configuration')
                self.sync()
                verify(config_path=self.config, timeout=5)

        config = read_config(self.config)[0]
        del config['providers']['qwen4-abl']['models'][MODEL_KEYS[1]]['capabilities']
        self.config.write_text(json.dumps(config, indent=2) + '\n', encoding='utf-8')
        before = self.config.read_bytes()
        with self.assertRaisesRegex(SyncError, MODEL_KEYS[1]):
            verify(config_path=self.config, timeout=5)
        self.assertEqual(self.config.read_bytes(), before, 'verify modified the configuration')

    def test_probe_rejects_wrong_key(self):
        with self.assertRaises(SyncError) as caught:
            probe_server('127.0.0.1', self.server.port, 'wrong', timeout=5)
        self.assertIn('401', str(caught.exception))

    def test_remote_endpoint_rejected_before_key_resolution(self):
        self.seed(); self.sync()
        config=read_config(self.config)[0]
        config['providers']['qwen4-abl']['settings']['baseURL']='http://example.test:18082/v1'
        self.config.write_text(json.dumps(config))
        with mock.patch('opencode_provider.resolve_secret',side_effect=AssertionError('secret accessed')):
            with self.assertRaises(SyncError): verify(config_path=self.config)
        with self.assertRaises(SyncError): self.sync(host='example.test')
    def test_duplicate_and_invalid_jsonc(self):
        for content in ('{"a":1,"a":2}', '{"a":1/*x*/2}', '{} /*'):
            self.config.write_text(content)
            with self.assertRaises(SyncError): read_config(self.config)
    def test_nonfinite_json_does_not_replace_foreign_settings(self):
        for number in ('NaN', 'Infinity', '1e999'):
            with self.subTest(number=number):
                original = ('{"unrelated":' + number + '}').encode()
                self.config.write_bytes(original)
                with self.assertRaisesRegex(SyncError, 'non-finite'):
                    self.sync()
                self.assertEqual(self.config.read_bytes(), original)

    def test_resolve_secret(self):
        self.assertEqual(resolve_secret(key_reference(self.key)), KEY)
        self.assertEqual(resolve_secret('literal-key'), 'literal-key')
        with mock.patch.dict(os.environ, {'Q4_TEST_KEY': KEY}):
            self.assertEqual(resolve_secret('{env:Q4_TEST_KEY}'), KEY)
        self.assertEqual(resolve_secret('{file:' + (self.root / 'missing').as_posix() + '}'), '')


if __name__ == '__main__':
    unittest.main()
