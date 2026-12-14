#!/usr/bin/env python3
"""Idempotently register the running Qwen4 llama.cpp server in OpenCode.

Reads the live model id and context window from the server, then merges one
provider block (qwen4-abl by default) into ~/.config/opencode/opencode.json.
Other providers, the default model and unrelated settings are preserved.
Re-running with unchanged server state performs no write.
"""
from __future__ import annotations
from core.qwen_console import print_console
import argparse, sys
from pathlib import Path
from opencode_provider import (DEFAULT_DISPLAY, DEFAULT_HOST, DEFAULT_PORT, DEFAULT_PROVIDER_ID,
                               SyncError, default_config_path, default_key_path, sync)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, help='OpenCode config (default: existing ~/.config/opencode/opencode.json[c])')
    parser.add_argument('--host', default=DEFAULT_HOST)
    parser.add_argument('--port', type=int, default=DEFAULT_PORT)
    parser.add_argument('--provider-id', default=DEFAULT_PROVIDER_ID)
    parser.add_argument('--key-file', type=Path, default=default_key_path(),
                        help='llama-server API key file (default: data/secrets/api-key.txt in the project root)')
    parser.add_argument('--no-api-key', action='store_true', help='register a server that runs without auth')
    parser.add_argument('--context', type=int, help='override context from the live server')
    parser.add_argument('--model-id', help='override model id from the live server')
    parser.add_argument('--display-name', default=DEFAULT_DISPLAY)
    parser.add_argument('--set-default', action='store_true', help='also set the top-level "model"')
    parser.add_argument('--check', action='store_true', help='report only; exit 2 when a write is needed')
    parser.add_argument('--no-backup', action='store_true')
    parser.add_argument('--allow-comment-loss', action='store_true')
    parser.add_argument('--offline', action='store_true', help='skip probing; needs --model-id and --context')
    parser.add_argument('--timeout', type=float, default=20.0)
    args = parser.parse_args(argv)

    try:
        result = sync(
            config_path=args.config, host=args.host, port=args.port, provider_id=args.provider_id,
            key_file=None if args.no_api_key else args.key_file, context=args.context,
            model_id=args.model_id, display=args.display_name, set_default=args.set_default,
            check=args.check, allow_comment_loss=args.allow_comment_loss,
            backup_config=not args.no_backup, offline=args.offline, timeout=args.timeout)
    except SyncError as exc:
        print_console(f'ERROR: {exc}', file=sys.stderr)
        return 1

    state = 'changed' if result.changed else 'up to date'
    if args.check:
        state += ' (check mode, not written)' if result.changed else ' (check mode)'
    print_console(f'[{state}] {result.config_path}')
    print_console(f'  provider: {result.provider_id}')
    print_console(f'  model:    {result.model_id}')
    print_console(f'  context:  {result.context}')
    print(f'  auth:     {result.key_reference or "none"}')
    if result.backup_path:
        print(f'  backup:   {result.backup_path}')
    return 2 if args.check and result.changed else 0


if __name__ == '__main__':
    sys.exit(main())
