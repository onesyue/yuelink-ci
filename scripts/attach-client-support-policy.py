#!/usr/bin/env python3
"""Attach reviewed observation policy before the existing manifest signer.

Does not sign, fetch, promote or mutate the input candidate. Previous manifest
signature is authenticated using the existing builder verifier, including for
expired historical roots; its current time/expiry is not a new trust anchor.
Reattachment requires the identical reviewed policy, including its source
digest. An existing output must already contain the exact serialized bytes.
"""

import argparse
import hashlib
import importlib.util
import json
import os
import runpy
import sys
import tempfile
from pathlib import Path

MAX_BYTES = runpy.run_path(str(Path(__file__).with_name('constants.py')))['MAX_UPDATE_MANIFEST_BYTES']


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ValueError('cannot load policy or manifest verifier')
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


def read_input(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError('expected a regular JSON file')
    with path.open('rb') as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError('input exceeds manifest size limit')
    return raw


def reject_number(_value):
    # The updater's canonical JSON supports only integer numbers.
    raise ValueError('expected an integer JSON number')


def decode(raw):
    return json.loads(
        raw.decode('utf-8'),
        object_pairs_hook=no_duplicates,
        parse_constant=reject_number,
        parse_float=reject_number,
    )


def attach(candidate, source, previous, verifier):
    policy = load_module(
        'builder_compatibility', Path(__file__).parent / 'lib/client_support_policy.py'
    )
    if not isinstance(candidate, dict) or 'sig' in candidate:
        raise ValueError('only an unsigned candidate without compatibility conflicts can be attached')
    policy.version(candidate.get('version'))
    if 'schemaVersion' in candidate and (
        type(candidate['schemaVersion']) is not int or candidate['schemaVersion'] != 1
    ):
        raise ValueError('candidate schemaVersion must be integer 1')
    if candidate.get('channel', 'stable') != 'stable':
        raise ValueError('candidate channel must be stable')
    # Authenticity comes from the existing updater trust root, never an input key.
    old = verifier.verify_historical_archive(previous)
    floor = verifier._verify_signed_manifest(read_input(verifier.MINIMUM_MANIFEST))
    verifier._enforce_minimum(old, floor)
    if verifier._stable_version(candidate.get('version')) < verifier._stable_version(old.get('version')):
        raise ValueError('candidate version is below previous manifest version')
    candidate_published = policy.timestamp(candidate.get('publishedAt'))
    if candidate_published < verifier._published_at(old.get('publishedAt')):
        raise ValueError('candidate publishedAt is below previous manifest publishedAt')
    if 'generation' in candidate:
        verifier._generation(candidate['generation'], 'generation')
    if 'generation' in old:
        old_gen = verifier._generation(old['generation'], 'previous generation')
        if 'generation' not in candidate:
            raise ValueError('candidate cannot omit generation once established by previous manifest')
        if candidate['generation'] < old_gen:
            raise ValueError('candidate generation is below previous manifest generation')
    if 'compatibility' in old:
        policy.validate(old['compatibility'], published_at=old['publishedAt'])
    source_value = decode(source)
    policy.shape(source_value, policy.POLICY_KEYS - {'policySourceSha256'}, 'source')
    result = {**source_value, 'policySourceSha256': hashlib.sha256(source).hexdigest()}
    policy.validate(result, published_at=candidate.get('publishedAt'))
    policy.validate_transition(result, old.get('compatibility'))
    # Compare JSON types too (in Python True == 1). Never skip prior-root checks on retry.
    if 'compatibility' in candidate and policy.canonical(
        candidate['compatibility']
    ) != policy.canonical(result):
        raise ValueError('only an unsigned candidate without compatibility conflicts can be attached')
    return {**candidate, 'compatibility': result}


def write_output(path, result):
    encoded = json.dumps(result, ensure_ascii=False, sort_keys=True, allow_nan=False, indent=2)
    raw = (encoded + '\n').encode('utf-8')
    if len(raw) > MAX_BYTES:
        raise ValueError('attached manifest exceeds size limit')
    if (
        not path.is_symlink()
        and path.is_file()
        and path.stat().st_size == len(raw)
        and read_input(path) == raw
    ):
        return
    # Publish a complete file exclusively. A concurrent creator must never be overwritten.
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        staged = Path(directory) / 'attached.json'
        staged.write_bytes(raw)
        os.link(staged, path)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--candidate', required=True, type=Path)
    parser.add_argument('--policy', required=True, type=Path)
    parser.add_argument('--previous-manifest', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument(
        '--verifier', type=Path, default=Path(__file__).with_name('verify-update-manifest.py')
    )
    args = parser.parse_args()
    verifier = load_module('existing_manifest_verifier', args.verifier)
    candidate = decode(read_input(args.candidate))
    result = attach(candidate, read_input(args.policy), read_input(args.previous_manifest), verifier)
    write_output(args.output, result)


if __name__ == '__main__':
    try:
        main()
    except FileExistsError:
        sys.exit(
            'FileExistsError: output already exists with different content or is not a regular file'
        )
    except (ValueError, OSError, RecursionError) as exc:
        sys.exit(f'cannot attach client support policy: {exc}')
