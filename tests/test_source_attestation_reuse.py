from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SOURCE, BUILDER, RUN, TAG = 'a' * 40, 'b' * 40, '123', 'v1.3.139'
GATES = ['source-master-ancestry', 'android-release-signing-contract', 'unreleased-dart-format',
         'flutter-analyze', 'architecture-imports', 'cocoapods-residue', 'workflow-policy',
         'security-scan', 'wintun-bundle', 'release-metadata', 'manifest-schema',
         'flutter-tests-floor-2044', 'gitleaks-full-history', 'govulncheck-core-service',
         'macos-integration', 'windows-durability', 'windows-native-core-runtime']


class SharedVerifierBehaviorTests(unittest.TestCase):
    """Actual shell/jq/read-policy consumer; the remote GH service is controlled."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name); self.bin = self.root / 'bin'; self.bin.mkdir()
        self.env = dict(os.environ, PATH=str(self.bin) + os.pathsep + os.environ['PATH'],
                        FIXTURE=str(self.root), PYTHON=sys.executable)
        self.run_metadata = dict(id=123, workflow_id=789, name='Source attestation',
                        display_title='Source attestation ' + SOURCE,
                        path='.github/workflows/source-attestation.yml', event='workflow_dispatch',
                        status='completed', conclusion='success', head_sha=BUILDER,
                        head_branch='master', repository={'full_name': 'onesyue/yuelink-ci'}, run_attempt=1)
        self.proof = dict(schemaVersion=2, sourceRepository='onesyue/yuelink', sourceSha=SOURCE,
                          releaseTag=TAG, builderRepository='onesyue/yuelink-ci', workflowSha=BUILDER,
                          runId=RUN, runAttempt='1', gates=GATES,
                          reuse={'schemaVersion': 1, **{
                              kind: dict(schemaVersion=1, kind=kind, sourceSha=SOURCE,
                                         workflowSha=BUILDER, runId=RUN, runAttempt='1',
                                         gates=gates, toolchain={'version': 'fixture'})
                              for kind, gates in [('flutter', ['flutter-analyze', 'flutter-tests-coverage']),
                                                  ('service', ['service-go-race'])]}})
        self.write_json('workflow.json', dict(id=789, name='Source attestation',
            path='.github/workflows/source-attestation.yml', state='active'))
        self.write_json('run.json', self.run_metadata); self.write_json('proof.json', self.proof)
        self.write_json('runs.json', {'workflow_runs': [{
            'id': 123, 'display_title': 'Source attestation ' + SOURCE,
            'name': 'Source attestation',
            'path': '.github/workflows/source-attestation.yml',
            'event': 'workflow_dispatch', 'conclusion': 'success',
            'status': 'completed',
            'repository': {'full_name': 'onesyue/yuelink-ci'},
            'head_branch': 'master', 'workflow_id': 789,
            'created_at': '2026-11-12T00:00:00Z', 'head_sha': BUILDER}]})
        self.env['SIGNED_DIGEST'] = hashlib.sha256((self.root / 'proof.json').read_bytes()).hexdigest()
        for name in ['verify-source-attestation.sh', 'gh-read-retry.py', 'constants.py']:
            shutil.copyfile(ROOT / 'scripts' / name, self.root / name)
        gh = self.bin / 'gh'
        gh.write_text('#!' + sys.executable + '\n' + r'''
import hashlib,json,os,pathlib,shutil,sys
p=pathlib.Path(os.environ['FIXTURE']); a=sys.argv[1:]
if a[:1]==['api']:
    url=a[1]
    name='runs.json' if '/runs?' in url else 'workflow.json' if '/workflows/' in url else 'run.json'
    print((p/name).read_text()); sys.exit(0)
if a[:2]==['run','download']:
    shutil.copyfile(p/'proof.json', pathlib.Path(a[a.index('--dir')+1])/'source-attestation.json')
    sys.exit(0)
if a[:2]==['attestation','verify']:
    (p/'crypto-args.json').write_text(json.dumps(a))
    expected={'--repo':'onesyue/yuelink-ci',
      '--cert-oidc-issuer':'https://token.actions.githubusercontent.com',
      '--predicate-type':'https://slsa.dev/provenance/v1',
      '--signer-workflow':'onesyue/yuelink-ci/.github/workflows/source-attestation.yml',
      '--source-ref':'refs/heads/master','--source-digest':'b'*40,'--signer-digest':'b'*40}
    okay=all(k in a and a[a.index(k)+1]==v for k,v in expected.items())
    okay=okay and '--deny-self-hosted-runners' in a and os.environ.get('SIGNATURE_FAIL')!='1'
    okay=okay and hashlib.sha256(pathlib.Path(a[2]).read_bytes()).hexdigest()==os.environ['SIGNED_DIGEST']
    if not okay: print('signature verification failed',file=sys.stderr)
    sys.exit(0 if okay else 1)
sys.exit(9)
''', encoding='utf-8'); gh.chmod(0o755)

    def write_json(self, name, value):
        (self.root / name).write_text(json.dumps(value), encoding='utf-8')

    def verify(self, *, export=True, builder=BUILDER, source=SOURCE):
        output = self.root / 'export.json'
        output.unlink(missing_ok=True)
        command = ['bash', str(self.root / 'verify-source-attestation.sh'), 'proof', TAG, source, builder, RUN]
        if export: command += ['--export-proof', str(output)]
        return subprocess.run(command, env=self.env, capture_output=True, text=True, timeout=20)

    def test_default_tag_admission_passes_exact_annotation_to_receipt_gate(self):
        admission = self.root / 'release_candidate.py'
        admission.write_text(
            'import os, sys\n'
            'from pathlib import Path\n'
            'Path(os.environ["FIXTURE"], "admission-args").write_text(" ".join(sys.argv[1:]))\n'
            'sys.exit(int(os.environ["RECEIPT_STATUS"]))\n'
        )
        command = ['bash', str(self.root / 'verify-source-attestation.sh'), TAG, SOURCE, BUILDER, RUN]
        for status in (0, 1):
            with self.subTest(status=status):
                result = subprocess.run(command, env={**self.env, 'RECEIPT_STATUS': str(status)},
                                        capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, status, 'receipt must control public tag admission')
                self.assertEqual((self.root / 'admission-args').read_text(),
                                 f'require {TAG} {SOURCE} {BUILDER} {RUN}')

    def test_explicit_proof_bytes_keep_identity_crypto_and_export_contract(self):
        proof = self.root / 'proof.json'
        bundle = self.root / 'bundle.jsonl'
        bundle.write_text('public bundle')
        output = self.root / 'durable.json'
        command = ['bash', str(self.root / 'verify-source-attestation.sh'), TAG,
                   SOURCE, BUILDER, RUN, '--proof-file', str(proof),
                   '--bundle-file', str(bundle), '--export-verified-proof', str(output)]
        result = subprocess.run(command, env=self.env, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output.read_bytes(), proof.read_bytes())
        self.assertIn('--bundle', json.loads((self.root/'crypto-args.json').read_text()))
        output.unlink()
        self.env['SIGNATURE_FAIL'] = '1'
        result = subprocess.run(command, env=self.env, capture_output=True, text=True, timeout=20)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(output.exists())
        del self.env['SIGNATURE_FAIL']
        command[3] = 'c' * 40
        result = subprocess.run(command, env=self.env, capture_output=True, text=True, timeout=20)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(output.exists())

    def test_exact_v2_proof_is_exported_only_after_signature_validation(self):
        result = self.verify(); self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root/'export.json').read_bytes(), (self.root/'proof.json').read_bytes())
        self.assertTrue((self.root/'crypto-args.json').exists())

    def test_wrong_source_builder_and_failed_run_never_export(self):
        for kwargs in [{'source':'c'*40}, {'builder':'c'*40}]:
            with self.subTest(kwargs=kwargs): self.assertNotEqual(self.verify(**kwargs).returncode,0)
        for field, value in [('conclusion','failure'), ('conclusion','cancelled'),
                             ('status','in_progress'), ('head_branch','other'),
                             ('workflow_id',790), ('run_attempt',2), ('event','push')]:
            with self.subTest(field=field,value=value):
                run=copy.deepcopy(self.run_metadata); run[field]=value; self.write_json('run.json',run)
                self.assertNotEqual(self.verify().returncode,0)
                self.assertFalse((self.root/'export.json').exists())
        self.write_json('run.json',self.run_metadata)

    def test_bad_gate_schema_or_missing_runtime_facts_never_export(self):
        for mutation in ['missing', 'extra', 'empty_toolchain', 'wrong_attempt']:
            with self.subTest(mutation=mutation):
                proof=copy.deepcopy(self.proof)
                item=proof['reuse']['service']
                if mutation=='missing': item['gates']=[]
                elif mutation=='extra': item['gates'].append('core-race')
                elif mutation=='empty_toolchain': item['toolchain']={}
                else: item['runAttempt']='2'
                self.write_json('proof.json',proof)
                self.assertNotEqual(self.verify().returncode,0)
                self.assertFalse((self.root/'export.json').exists())

    def _write_signed(self, proof):
        self.write_json('proof.json', proof)
        self.env['SIGNED_DIGEST'] = hashlib.sha256((self.root/'proof.json').read_bytes()).hexdigest()

    def test_b5_analyze_only_closure_is_exported(self):
        # 2026-10-30 (plan B5): attestation no longer runs the full Flutter suite.
        proof=copy.deepcopy(self.proof)
        proof['gates']=[g for g in GATES if g!='flutter-tests-floor-2044']
        proof['reuse']['flutter']['gates']=['flutter-analyze']
        self._write_signed(proof)
        result=self.verify(); self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root/'export.json').read_bytes(), (self.root/'proof.json').read_bytes())

    def test_mixed_flutter_closures_never_export(self):
        for floor, flutter in [(False, ['flutter-analyze', 'flutter-tests-coverage']),
                               (True, ['flutter-analyze']),
                               (False, ['flutter-tests-coverage']),
                               (False, [])]:
            with self.subTest(floor=floor, flutter=flutter):
                proof=copy.deepcopy(self.proof)
                if not floor: proof['gates']=[g for g in GATES if g!='flutter-tests-floor-2044']
                proof['reuse']['flutter']['gates']=flutter
                self._write_signed(proof)
                self.assertNotEqual(self.verify().returncode,0)
                self.assertFalse((self.root/'export.json').exists())

    def test_legacy_identity_without_floor_is_rejected(self):
        proof=copy.deepcopy(self.proof); proof['schemaVersion']=1; del proof['reuse']
        proof['gates']=[g for g in GATES if g!='flutter-tests-floor-2044']
        self._write_signed(proof)
        self.assertNotEqual(self.verify(export=False).returncode,0)

    def test_valid_legacy_identity_can_be_verified_but_never_reused(self):
        proof=copy.deepcopy(self.proof); proof['schemaVersion']=1; del proof['reuse']
        self.write_json('proof.json',proof)
        self.env['SIGNED_DIGEST']=hashlib.sha256((self.root/'proof.json').read_bytes()).hexdigest()
        self.assertEqual(self.verify(export=False).returncode,0)
        self.assertNotEqual(self.verify(export=True).returncode,0)
        self.assertFalse((self.root/'export.json').exists())

    def test_tampered_subject_and_signature_rejection_never_export(self):
        self.env['SIGNATURE_FAIL']='1'
        self.assertNotEqual(self.verify().returncode,0)
        self.assertFalse((self.root/'export.json').exists())
        self.env.pop('SIGNATURE_FAIL')
        with (self.root/'proof.json').open('a') as stream: stream.write('\n')
        self.assertNotEqual(self.verify().returncode,0)
        self.assertFalse((self.root/'export.json').exists())

    def test_wrong_issuer_or_workflow_policy_is_not_an_approved_read(self):
        verifier = self.root / 'verify-source-attestation.sh'
        original = verifier.read_text()
        constants = self.root / 'constants.py'
        original_constants = constants.read_text()
        with self.subTest(new='https://wrong.example'):
            constants.write_text(original_constants.replace(
                'https://token.actions.githubusercontent.com', 'https://wrong.example'))
            self.assertNotEqual(self.verify().returncode, 0)
            self.assertFalse((self.root / 'export.json').exists())
            constants.write_text(original_constants)
        for old, new in [
                ('WORKFLOW_IDENTITY=onesyue/yuelink-ci/.github/workflows/source-attestation.yml',
                 'WORKFLOW_IDENTITY=onesyue/yuelink-ci/.github/workflows/build.yml'),
                ('--deny-self-hosted-runners', '--allow-self-hosted-runners')]:
            with self.subTest(new=new):
                verifier.write_text(original.replace(old, new))
                self.assertNotEqual(self.verify().returncode, 0)
                self.assertFalse((self.root / 'export.json').exists())
        verifier.write_text(original)

    def test_same_run_earlier_receipt_attempt_is_exported(self):
        proof=copy.deepcopy(self.proof)
        proof['runAttempt']='2'
        for kind in ('flutter', 'service'):
            proof['reuse'][kind]['runAttempt']='1'
        run=copy.deepcopy(self.run_metadata); run['run_attempt']=2
        self.write_json('run.json', run)
        self._write_signed(proof)
        result=self.verify(); self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root/'export.json').read_bytes(), (self.root/'proof.json').read_bytes())

    def test_later_or_foreign_receipt_attempt_never_exports(self):
        cases=[]
        higher=copy.deepcopy(self.proof); higher['runAttempt']='2'
        for kind in ('flutter', 'service'):
            higher['reuse'][kind]['runAttempt']='3'
        cases.append((2, higher))
        padded=copy.deepcopy(self.proof)
        padded['reuse']['service']['runAttempt']='01'
        cases.append((1, padded))
        foreign=copy.deepcopy(self.proof)
        foreign['reuse']['flutter']['runId']='999'
        cases.append((1, foreign))
        other_builder=copy.deepcopy(self.proof)
        other_builder['reuse']['service']['workflowSha']='c'*40
        cases.append((1, other_builder))
        lowered=copy.deepcopy(self.proof)
        lowered['runAttempt']='1'
        cases.append((2, lowered))
        for run_attempt, proof in cases:
            with self.subTest(run_attempt=run_attempt, proof_attempt=proof['runAttempt'],
                              service_attempt=proof['reuse']['service']['runAttempt']):
                run=copy.deepcopy(self.run_metadata); run['run_attempt']=run_attempt
                self.write_json('run.json', run)
                self._write_signed(proof)
                self.assertNotEqual(self.verify().returncode, 0)
                self.assertFalse((self.root/'export.json').exists())
        self.write_json('run.json', self.run_metadata)

    def same_source(self, source=SOURCE):
        output = self.root / 'export.json'
        output.unlink(missing_ok=True)
        env = dict(self.env, GITHUB_SHA='c' * 40)
        command = ['bash', str(self.root / 'verify-source-attestation.sh'),
                   '--same-source', source, '--export-proof', str(output)]
        return subprocess.run(command, env=env, capture_output=True, text=True, timeout=20)

    def test_same_source_reuses_an_older_builder_for_the_current_workflow(self):
        result = self.same_source()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / 'export.json').read_bytes(), (self.root / 'proof.json').read_bytes())
        crypto = json.loads((self.root / 'crypto-args.json').read_text())
        self.assertEqual(crypto[crypto.index('--source-digest') + 1], BUILDER)
        self.assertEqual(crypto[crypto.index('--signer-digest') + 1], BUILDER)
        self.assertNotIn('c' * 40, crypto)

    def test_same_source_without_a_green_run_fails_closed(self):
        self.write_json('runs.json', {'workflow_runs': [{
            'id': 123, 'display_title': 'Source attestation ' + ('d' * 40),
            'name': 'Source attestation',
            'path': '.github/workflows/source-attestation.yml',
            'event': 'workflow_dispatch', 'conclusion': 'success',
            'status': 'completed',
            'repository': {'full_name': 'onesyue/yuelink-ci'},
            'head_branch': 'master', 'workflow_id': 789,
            'created_at': '2026-11-12T00:00:00Z', 'head_sha': BUILDER}]})
        result = self.same_source()
        self.assertEqual(result.returncode, 1)
        self.assertIn('no green Source attestation', result.stderr)
        self.assertFalse((self.root / 'export.json').exists())

    def test_same_source_picks_the_newest_green_run(self):
        self.write_json('runs.json', {'workflow_runs': [
            {'id': 111, 'display_title': 'Source attestation ' + SOURCE,
             'name': 'Source attestation',
             'path': '.github/workflows/source-attestation.yml',
             'event': 'workflow_dispatch', 'conclusion': 'success',
             'status': 'completed',
             'repository': {'full_name': 'onesyue/yuelink-ci'},
             'head_branch': 'master', 'workflow_id': 789,
             'created_at': '2026-11-11T00:00:00Z', 'head_sha': BUILDER},
            {'id': 123, 'display_title': 'Source attestation ' + SOURCE,
             'name': 'Source attestation',
             'path': '.github/workflows/source-attestation.yml',
             'event': 'workflow_dispatch', 'conclusion': 'success',
             'status': 'completed',
             'repository': {'full_name': 'onesyue/yuelink-ci'},
             'head_branch': 'master', 'workflow_id': 789,
             'created_at': '2026-11-12T00:00:00Z', 'head_sha': BUILDER}]})
        result = self.same_source()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_same_source_refuses_a_builder_that_does_not_match_the_proof(self):
        mismatched = 'd' * 40
        runs = json.loads((self.root / 'runs.json').read_text())
        runs['workflow_runs'][0]['head_sha'] = mismatched
        self.write_json('runs.json', runs)
        run = copy.deepcopy(self.run_metadata)
        run['head_sha'] = mismatched
        self.write_json('run.json', run)
        result = self.same_source()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('proof is not the exact source/tag/builder/run/gate closure', result.stderr)
        self.assertFalse((self.root / 'export.json').exists())

    def test_multi_document_proof_stream_is_rejected(self):
        valid_bytes = (self.root / 'proof.json').read_bytes()
        multi = b'{"rogue":true}\n' + valid_bytes
        (self.root / 'proof.json').write_bytes(multi)
        self.env['SIGNED_DIGEST'] = hashlib.sha256(multi).hexdigest()
        result = self.verify()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('single JSON document', result.stderr)
        self.assertFalse((self.root / 'export.json').exists())

    def test_same_source_rejects_symlinked_or_extra_proof_files(self):
        gh = self.bin / 'gh'
        original = gh.read_text(encoding='utf-8')
        try:
            extra = original.replace(
                "shutil.copyfile(p/'proof.json', pathlib.Path(a[a.index('--dir')+1])/'source-attestation.json')",
                "d=pathlib.Path(a[a.index('--dir')+1]); shutil.copyfile(p/'proof.json', d/'source-attestation.json'); (d/'extra.json').write_text('{}')",
            )
            gh.write_text(extra, encoding='utf-8')
            result = self.same_source()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('same-source attestation proof directory is invalid', result.stderr)
            self.assertFalse((self.root / 'export.json').exists())

            symlinked = original.replace(
                "shutil.copyfile(p/'proof.json', pathlib.Path(a[a.index('--dir')+1])/'source-attestation.json')",
                "(pathlib.Path(a[a.index('--dir')+1])/'source-attestation.json').symlink_to(p/'proof.json')",
            )
            gh.write_text(symlinked, encoding='utf-8')
            result = self.same_source()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('same-source attestation proof directory is invalid', result.stderr)
            self.assertFalse((self.root / 'export.json').exists())
        finally:
            gh.write_text(original, encoding='utf-8')


class ReuseWorkflowTests(unittest.TestCase):
    def test_receipts_follow_real_gates_and_are_required_before_signing(self):
        workflow=(ROOT/'.github/workflows/source-attestation.yml').read_text(encoding='utf-8')
        self.assertLess(workflow.index('flutter analyze --no-fatal-infos'),
                        workflow.index('attested_preflight.py capture --kind flutter'))
        self.assertLess(workflow.index('CGO_ENABLED=1 go test -mod=readonly -race ./...'),
                        workflow.index('attested_preflight.py capture --kind service'))
        attest=workflow[workflow.index('  attest:'):]
        top=workflow.split('jobs:', 1)[0]
        self.assertIn('permissions:\n  contents: read\n', top)
        self.assertNotIn('actions: read', top)
        self.assertIn('actions: read', attest)
        self.assertIn('scripts/select-source-reuse-artifact.py', attest)
        self.assertIn('persist-credentials: false', attest)
        for name in ['source-reuse-flutter-${{ github.run_id }}-${{ github.run_attempt }}',
                     'source-reuse-service-${{ github.run_id }}-${{ github.run_attempt }}']:
            self.assertIn(name, workflow)
            self.assertNotIn(name, attest)
        self.assertLess(attest.index('Select executed gate receipts'),
                        attest.index('Read executed Flutter gate receipt'))
        self.assertLess(attest.index('Read executed service race receipt'),
                        attest.index('Sign source proof provenance'))
        self.assertIn('reuse: {schemaVersion: 1, flutter: $flutter[0], service: $service[0]}',attest)



if __name__ == '__main__': unittest.main()
