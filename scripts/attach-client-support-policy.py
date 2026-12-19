#!/usr/bin/env python3
"""Attach reviewed observation policy before the existing manifest signer.

Does not sign, fetch, promote or mutate the input candidate. Previous manifest
signature is authenticated using the existing builder verifier, including for
expired historical roots; its current time/expiry is not a new trust anchor.
"""
import argparse
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

CHECKS = {
    'candidate': '请检查未签名候选清单的 JSON 格式、版本号和发布时间。',
    'previous_manifest': '请检查上一份清单的格式、签名和最低版本要求。',
    'policy': '请检查支持策略的 JSON 格式、版本号和生效时间。',
    'transition': '请检查策略修订号和历史记录。',
}


def report(checks, error=None, **summary):
    print(json.dumps({
        'check': 'client-support-policy', 'ok': error is None,
        'checks': checks, 'summary': summary, 'errors': [error] if error else [],
    }, ensure_ascii=False, sort_keys=True))


class DiagnosticParser(argparse.ArgumentParser):
    def error(self, message):
        if '--json' in sys.argv[1:]:
            report({}, '参数错误，请提供候选清单、支持策略和上一份清单。')
            self.exit(2)
        super().error(message)


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ValueError('无法加载校验模块。')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key: ' + key)
        result[key] = value
    return result


def reject_constant(_value):
    raise ValueError('JSON 中不能包含非有限数值。')


def read_json(raw):
    try:
        return json.loads(raw, object_pairs_hook=no_duplicates, parse_constant=reject_constant)
    except (json.JSONDecodeError, UnicodeError, RecursionError) as exc:
        raise ValueError('JSON 格式无效。') from exc


def attach(candidate, source, previous, verifier, *, checks=None):
    if checks is None:
        checks = {}
    policy = load_module('builder_compatibility', Path(__file__).parent / 'lib/client_support_policy.py')
    if not isinstance(candidate, dict) or 'sig' in candidate or 'compatibility' in candidate:
        raise ValueError('only an unsigned candidate without compatibility can be attached')
    # Older custom verifiers only provide the signature and floor checks.
    validate_version = getattr(verifier, '_stable_version', policy.version)
    try:
        validate_version(candidate.get('version'))
    except ValueError as exc:
        raise ValueError('候选清单必须包含有效的 X.Y.Z 版本号。') from exc
    policy.timestamp(candidate.get('publishedAt'))
    checks['candidate'] = True
    # Authenticity comes from the existing updater trust root, never an input key.
    old = verifier._verify_signed_manifest(previous)
    floor = verifier._verify_signed_manifest(verifier.MINIMUM_MANIFEST.read_bytes())
    verifier._enforce_minimum(old, floor)
    if 'compatibility' in old:
        policy.validate(old['compatibility'], published_at=old['publishedAt'])
    checks['previous_manifest'] = True
    source_value = read_json(source)
    policy.shape(source_value, policy.POLICY_KEYS - {'policySourceSha256'}, 'source')
    result = {**source_value, 'policySourceSha256': hashlib.sha256(source).hexdigest()}
    policy.validate(result, published_at=candidate['publishedAt'])
    checks['policy'] = True
    policy.validate_transition(result, old.get('compatibility'))
    checks['transition'] = True
    return {**candidate, 'compatibility': result}


def main():
    diagnostic = '--json' in sys.argv[1:]
    default_verifier = Path(__file__).with_name('verify-update-manifest.py')
    parser = DiagnosticParser(description=__doc__, add_help=not diagnostic)
    parser.add_argument('--json', action='count', help='只读校验并输出 JSON 诊断。')
    parser.add_argument('--candidate', required=True, type=Path)
    parser.add_argument('--policy', required=True, type=Path)
    parser.add_argument('--previous-manifest', required=True, type=Path)
    parser.add_argument('--output', required=not diagnostic, type=Path)
    parser.add_argument('--verifier', type=Path, default=default_verifier)
    args = parser.parse_args()
    if args.json and (args.json != 1 or not diagnostic):
        parser.error('请只指定一次 --json。')
    checks = {}
    try:
        # A caller-supplied Python module can write files or print arbitrary data.
        if diagnostic and args.verifier.resolve() != default_verifier.resolve():
            report({}, '只读诊断仅支持内置清单校验器。')
            return 1
        verifier = load_module('existing_manifest_verifier', default_verifier if diagnostic else args.verifier)
        candidate = read_json(args.candidate.read_bytes())
        result = attach(candidate, args.policy.read_bytes(), args.previous_manifest.read_bytes(),
                        verifier, checks=checks)
        payload = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False).encode('utf-8')
    except (ValueError, OSError, KeyError, TypeError, RuntimeError) as exc:
        if not diagnostic:
            print(exc, file=sys.stderr)
        elif isinstance(exc, OSError):
            report(checks, '无法读取输入文件或校验模块。')
        else:
            failed = next((key for key in CHECKS if key not in checks), 'candidate')
            checks[failed] = False
            report(checks, CHECKS[failed])
        return 1
    if diagnostic:
        policy = result['compatibility']
        report(checks, policy_revision=policy['policyRevision'], release_count=len(policy['releases']))
        return 0
    # Do not overwrite an input, a signed root or a previous result.
    with args.output.open('xb') as stream:
        stream.write(payload + b'\n')
    return 0


if __name__ == '__main__':
    sys.dont_write_bytecode = True
    sys.exit(main())
