#!/usr/bin/env python3
"""Verify that OpenCode's Qwen4 provider block matches the running server.

Checks the provider exists, the mapped model id equals the live server id and
the configured context equals the live n_ctx. --chat additionally performs one
small authenticated completion through the same baseURL.
"""
from __future__ import annotations
from core.qwen_console import print_console
import argparse, sys
from pathlib import Path
from opencode_provider import DEFAULT_PROVIDER_ID, SyncError, verify


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path)
    parser.add_argument('--provider-id', default=DEFAULT_PROVIDER_ID)
    parser.add_argument('--allow-context-mismatch', action='store_true')
    parser.add_argument('--expected-port', type=int, help='require this managed loopback port before contacting the provider')
    parser.add_argument('--chat', action='store_true', help='also run one tiny completion')
    parser.add_argument('--timeout', type=float, default=20.0)
    args = parser.parse_args(argv)

    try:
        result = verify(config_path=args.config, provider_id=args.provider_id,
                        strict_context=not args.allow_context_mismatch,
                        chat=args.chat, timeout=args.timeout, expected_port=args.expected_port)
    except SyncError as exc:
        print_console(f'FAIL: {exc}', file=sys.stderr)
        return 1

    print(f'config:   {result["path"]}')
    print_console(f'provider: {result["provider_id"]} -> {result["base_url"]}')
    print_console(f'model:    {result["model_id"]}')
    print_console(f'context:  {result["context"]}')
    if args.chat:
        answer = result['answer']
        print_console(f'chat:     OK' + (f' ({answer!r})' if answer else ''))
    print_console('PASS — direct endpoint/config check; OpenCode CLI itself was not executed')
    return 0


if __name__ == '__main__':
    sys.exit(main())
