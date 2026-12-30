"""Exercise release signature/version admission and drift failure classes offline."""
import json
import os
from pathlib import Path
import subprocess
import shutil
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ReleaseChangelogTests(unittest.TestCase):
    def lint(self, body):
        return subprocess.run(
            ['python3', str(ROOT / 'scripts/check-release-changelog.py'), 'v1.2.3'],
            input=body, capture_output=True,
        )

    def test_exact_heading_with_optional_date_or_eof(self):
        for body in (b'## v1.2.3', b'# Releases\r\n## v1.2.3 - 2026-12-01\r\n',
                     b'~~~md\n## v1.2.3\n~~~~\n## v1.2.3\n## v1.2.2'):
            with self.subTest(body=body):
                result = self.lint(body)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_ambiguous_or_non_heading_entries_fail(self):
        for body in (b'', b'## v1.2.30', b'## v1.2.3-pre.1', b'## v1.2.3+1',
                     b'### v1.2.3', b'## v1.2.3\n## v1.2.3 - duplicate',
                     b'  ```markdown\n## v1.2.3\n  ```', b'<!--\n## v1.2.3\n-->',
                     b'## v1.2.3\n\xff'):
            with self.subTest(body=body):
                result = self.lint(body)
                self.assertEqual(result.returncode, 1)
                self.assertIn(b'CHANGELOG.md', result.stderr)


class SourceVersionTests(unittest.TestCase):
    def parse(self, body):
        return subprocess.run(
            ['python3', str(ROOT / 'scripts/source_version.py')],
            input=body, capture_output=True, check=False,
        )

    def test_stable_version_and_decimal_build(self):
        for body, expected in (
            (b'version: 0.0.0+0', b'0.0.0+0'),
            (b'name: yuelink\r\nversion:\t10.2.30+1234567890\r\n', b'10.2.30+1234567890'),
            (b'# version: old\nversion: 1.2.3+4\ndependency:\n  version: 2\n', b'1.2.3+4'),
        ):
            with self.subTest(body=body):
                result = self.parse(body)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, expected + b'\n')

    def test_malformed_semver_or_build_is_rejected(self):
        for version in (
            '1.2+4', '1.2.3.4+5', '01.2.3+4', '1.02.3+4', '1.2.03+4',
            'v1.2.3+4', '1.2.3-pre.1+4', '1.2.3', '1.2.3+', '1.2.3+04',
            '1.2.3+-1', '1.2.3++4', '1.2.3+4.0', '1.2.3+4+5', '1.2.3+4x',
            '１.2.3+4', '1.2.3+４', '1.2.3+ 4', '1.2.3+4\x00', '1.2.3+4\rjunk',
        ):
            with self.subTest(version=version):
                result = self.parse(f'version: {version}\n'.encode())
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, b'')
                self.assertIn(b'pubspec.yaml', result.stderr)

    def test_missing_ambiguous_or_non_utf8_version_is_rejected(self):
        for body in (
            b'', b'name: yuelink', b'  version: 1.2.3+4', b'version:\n  1.2.3+4',
            b'version: 1.2.3+4\nversion : bad', b'"version": bad\nversion: 1.2.3+4',
            b'version: 1.2.3+4\n\xff', b'version: 1.2.3+4\n  junk\n',
            b'version: 1.2.3+4\n\n  # comment\n  +5\n',
        ):
            with self.subTest(body=body):
                result = self.parse(body)
                self.assertEqual(result.returncode, 1)
                self.assertIn(b'::error::pubspec.yaml', result.stderr)


class SourceTagTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.git('init', '-q')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.invalid')
        self.git('config', 'commit.gpgsign', 'false')
        self.git('config', 'core.hooksPath', '/dev/null')
        # Ephemeral SSH signing key; real git verify-tag, no developer keys.
        self.key = self.repo / 'test_key'
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(self.key)], check=True)
        allowed = self.repo / 'allowed_signers'
        allowed.write_text('test@example.invalid ' + self.key.with_suffix('.pub').read_text())
        self.git('config', 'gpg.format', 'ssh')
        self.git('config', 'user.signingkey', str(self.key))
        self.git('config', 'gpg.ssh.allowedSignersFile', str(allowed))
        (self.repo / 'pubspec.yaml').write_text('version: 1.2.3+4\n')
        (self.repo / 'CHANGELOG.md').write_text('## v1.2.3 - 2026-12-01\n')
        self.git('add', 'pubspec.yaml', 'CHANGELOG.md')
        self.git('commit', '-qm', 'fixture')
        self.sha = self.git('rev-parse', 'HEAD')

    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.repo, stderr=subprocess.PIPE).decode().strip()

    def verify(self, tag, sha=None, env=None, *, as_json=False):
        command = ['bash', str(ROOT / 'scripts/verify-source-version.sh')]
        if as_json:
            command.append('--json')
        return subprocess.run([*command, str(self.repo), tag, sha or self.sha],
                              text=True, capture_output=True, env=env, check=False)

    def assert_summary(self, result, stage, *, code=1, tag='v1.2.3', version=''):
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 1)
        self.assertEqual(json.loads(result.stdout), {
            'check': 'source-version', 'stage': stage, 'ok': code == 0, 'exit_code': code,
            'tag': tag, 'pubspec_version': version,
        })

    def test_signed_matching_tag_passes(self):
        self.git('tag', '-s', 'v1.2.3', '-m', 'release')
        (self.repo / 'CHANGELOG.md').unlink()
        plain = self.verify('v1.2.3')
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertEqual(plain.stdout, 'Source release identity verified: v1.2.3\n')
        result = self.verify('v1.2.3', as_json=True)
        self.assert_summary(result, 'verified', code=0, version='1.2.3+4')
        trailing = subprocess.run([*plain.args, '--json'], text=True, capture_output=True, check=False)
        self.assertEqual(trailing.returncode, 0, trailing.stderr)
        self.assertEqual(trailing.stdout, result.stdout)

    def test_json_reports_early_failures_without_echoing_bad_inputs(self):
        missing = subprocess.run(['bash', str(ROOT / 'scripts/verify-source-version.sh'), '--json'],
                                 text=True, capture_output=True, check=False)
        self.assert_summary(missing, 'usage', tag='')
        for tag in ('v1.2.3+4', 'v1.2.03', 'v1.2.3-rc.1', 'v1.2.3\n"secret"'):
            with self.subTest(tag=tag):
                self.assert_summary(self.verify(tag, as_json=True), 'tag', tag='')
        self.assert_summary(self.verify('v1.2.3', 'abc', as_json=True), 'source_sha')
        self.assert_summary(self.verify('v1.2.3', as_json=True), 'tag_lookup')
        self.repo = self.repo / 'missing'
        self.assert_summary(self.verify('v1.2.3', as_json=True), 'source_repo')

    def test_json_rejects_a_missing_build_even_with_a_matching_tag(self):
        (self.repo / 'pubspec.yaml').write_text('version: 1.2.3\n')
        self.git('commit', '-qam', 'missing build')
        self.git('tag', '-s', 'v1.2.3', '-m', 'release')
        result = self.verify('v1.2.3', self.git('rev-parse', 'HEAD'), as_json=True)
        self.assert_summary(result, 'pubspec_version')
        self.assertIn('X.Y.Z+N', result.stderr)

    def assert_missing_input(self, name, stage, version=''):
        self.git('rm', name)
        self.git('commit', '-qm', 'missing release metadata')
        self.git('tag', '-s', 'v1.2.3', '-m', 'release')
        self.git('restore', '--source=HEAD^', '--worktree', name)
        # Keep real failed git reads, skipping only the retry delays.
        sleep = self.repo / 'sleep'
        sleep.write_text('#!/bin/sh\nexit 0\n')
        sleep.chmod(0o755)
        env = dict(os.environ, PATH=f'{self.repo}{os.pathsep}{os.environ["PATH"]}')
        result = self.verify('v1.2.3', self.git('rev-parse', 'HEAD'), env=env, as_json=True)
        self.assert_summary(result, stage, version=version)
        self.assertIn(f'cannot read {name}', result.stderr)

    def test_missing_signed_pubspec(self):
        self.assert_missing_input('pubspec.yaml', 'pubspec_read')

    def test_missing_signed_changelog(self):
        self.assert_missing_input('CHANGELOG.md', 'changelog_read', '1.2.3+4')

    def test_uncommitted_changelog_cannot_supply_the_release_heading(self):
        changelog = self.repo / 'CHANGELOG.md'
        changelog.write_text('## v1.2.30\n')
        self.git('commit', '-qam', 'wrong release')
        self.git('tag', '-s', 'v1.2.3', '-m', 'release')
        changelog.write_text('## v1.2.3\n')
        result = self.verify('v1.2.3', self.git('rev-parse', 'HEAD'), as_json=True)
        self.assert_summary(result, 'changelog', version='1.2.3+4')
        self.assertIn('CHANGELOG.md requires exactly one', result.stderr)

    def test_signed_alias_and_nested_tag_fail(self):
        self.git('tag', '-s', 'other', '-m', 'release')
        self.git('update-ref', 'refs/tags/v1.2.3', self.git('rev-parse', 'other'))
        alias = self.verify('v1.2.3', as_json=True)
        self.assert_summary(alias, 'tag_binding')
        self.assertIn('signed tag name', alias.stderr)
        self.git('tag', '-s', 'v1.2.4', 'other', '-m', 'nested')
        self.assertIn('direct commit binding', self.verify('v1.2.4').stderr)

    def test_duplicate_version_declaration_is_rejected(self):
        (self.repo / 'pubspec.yaml').write_text('version: 1.2.3+4\nversion: invalid\n')
        self.git('commit', '-qam', 'ambiguous fixture')
        self.git('tag', '-s', 'v1.2.3', '-m', 'release')
        result = self.verify('v1.2.3', self.git('rev-parse', 'HEAD'))
        self.assertEqual(result.returncode, 1)
        self.assertIn('multiple version declarations', result.stderr)

    def test_failed_metadata_read_cannot_accept_stdout(self):
        self.git('tag', '-s', 'v1.2.3', '-m', 'release')
        bin_dir = self.repo / 'bin'
        bin_dir.mkdir()
        git = bin_dir / 'git'
        git.write_text('''#!/bin/sh
for arg do
    if [ "$arg" = "$FAILED_BLOB" ]; then
        "$REAL_GIT" "$@"
        exit 1
    fi
done
exec "$REAL_GIT" "$@"
''')
        sleep = bin_dir / 'sleep'
        sleep.write_text('#!/bin/sh\nexit 0\n')
        for stub in (git, sleep):
            stub.chmod(0o755)
        real_git = shutil.which('git')
        assert real_git is not None
        env = dict(os.environ, PATH=f'{bin_dir}{os.pathsep}{os.environ["PATH"]}',
                   REAL_GIT=real_git)
        for name in ('pubspec.yaml', 'CHANGELOG.md'):
            with self.subTest(name=name):
                env['FAILED_BLOB'] = f'{self.sha}:{name}'
                result = self.verify('v1.2.3', env=env)
                self.assertEqual(result.returncode, 1)
                self.assertIn(f'cannot read {name}', result.stderr)

    def test_signed_wrong_version_and_wrong_sha_fail(self):
        self.git('tag', '-s', 'v1.2.4', '-m', 'release')
        mismatch = self.verify('v1.2.4', as_json=True)
        self.assert_summary(mismatch, 'version_mismatch', tag='v1.2.4', version='1.2.3+4')
        self.assertIn('differs from pubspec', mismatch.stderr)
        self.git('tag', '-s', 'v1.2.3', '-m', 'release')
        wrong_commit = self.verify('v1.2.3', '0' * 40, as_json=True)
        self.assert_summary(wrong_commit, 'attested_commit')
        self.assertIn('attested source SHA', wrong_commit.stderr)

    def test_unsigned_and_lightweight_tags_fail(self):
        for tag, flags in (('v1.2.3', ['-a', '-m', 'unsigned']), ('v1.2.4', ['--no-sign'])):
            self.git('tag', *flags, tag)
            result = self.verify(tag, as_json=True)
            self.assert_summary(result, 'signature', tag=tag)
            self.assertIn('signature verification failed', result.stderr)

    def test_missing_trust_fails(self):
        self.git('tag', '-s', 'v1.2.3', '-m', 'release')
        (self.repo / 'allowed_signers').unlink()
        self.assertEqual(self.verify('v1.2.3').returncode, 1)


class OpenPGPTrustTests(unittest.TestCase):
    """Use separate keyrings so a valid signature does not imply owner trust."""

    git = SourceTagTests.git
    verify = SourceTagTests.verify

    def setUp(self):
        SourceTagTests.setUp(self)
        from unittest.mock import patch
        signing = self.repo / 'signing'
        verifying = self.repo / 'verifying'
        for home in (signing, verifying):
            home.mkdir(mode=0o700)
        self.addCleanup(subprocess.run, ['gpgconf', '--homedir', str(signing), '--kill', 'all'],
                        capture_output=True)
        self.addCleanup(subprocess.run, ['gpgconf', '--homedir', str(verifying), '--kill', 'all'],
                        capture_output=True)
        self.gpg(signing, '--passphrase', '', '--quick-generate-key',
                 'Gate Test <test@example.invalid>', 'ed25519', 'sign', '0')
        records = self.gpg(signing, '--with-colons', '--list-keys').stdout.decode()
        fingerprint = next(line.split(':')[9] for line in records.splitlines()
                           if line.startswith('fpr:'))
        self.fingerprint = fingerprint
        self.git('config', 'gpg.format', 'openpgp')
        self.git('config', 'user.signingkey', fingerprint)
        # Explicitly permissive local config must not weaken release admission.
        self.git('config', 'gpg.minTrustLevel', 'undefined')
        with patch.dict(os.environ, GNUPGHOME=str(signing)):
            self.git('tag', '-s', 'v1.2.3', '-m', 'release')
        public = self.gpg(signing, '--export', fingerprint).stdout
        self.gpg(verifying, '--import', input=public)
        self.verifying = verifying
        self.env_patch = patch.dict(os.environ, GNUPGHOME=str(verifying))
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def gpg(self, home, *args, input=None):
        return subprocess.run(['gpg', '--homedir', str(home), '--batch', '--pinentry-mode',
                               'loopback', *args], input=input, capture_output=True, check=True)

    def test_untrusted_openpgp_signature_fails_then_authorized_signer_passes(self):
        raw = subprocess.run(['git', 'verify-tag', '--raw', 'v1.2.3'], cwd=self.repo,
                             text=True, capture_output=True)
        self.assertEqual(raw.returncode, 0, raw.stderr)
        self.assertIn('TRUST_UNDEFINED', raw.stderr)
        result = self.verify('v1.2.3')
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('signature verification failed', result.stderr)
        self.gpg(self.verifying, '--import-ownertrust',
                 input=f'{self.fingerprint}:6:\n'.encode())
        self.assertEqual(self.verify('v1.2.3').returncode, 0)


class DriftTests(unittest.TestCase):
    def run_drift(self, *, age=None, channel='1.2.3', broken=None):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / 'scripts').mkdir()
            data = dict(sha='a' * 40, tag='v1.2.3', version='1.2.4',
                        first_shipped_at=None if age is None else int(time.time()) - age)
            helper = repo / 'scripts/check-version-bump.sh'
            helper.write_text("#!/bin/bash\n[[ \"$*\" == '--ref refs/remotes/origin/master --report-json' ]] || exit 2\n" +
                              ("exit 1\n" if broken == 'history' else "cat <<'JSON'\n" + json.dumps(data) + '\nJSON\n'))
            manifest = repo / 'manifest.json'
            manifest.write_text('invalid json' if broken == 'manifest' else json.dumps({'version': channel}))
            return subprocess.run(['bash', str(ROOT / 'scripts/release-drift.sh'), str(repo),
                                   '--no-fetch', '--manifest-file', str(manifest)], text=True, capture_output=True)

    def test_clean_or_recent_source_passes(self):
        clean = self.run_drift(age=None)
        self.assertEqual(clean.returncode, 0, clean.stderr)
        self.assertNotIn('WARN', clean.stderr)
        self.assertIn('yuelink master sha:', clean.stdout)
        self.assertIn('pubspec version: 1.2.4', clean.stdout)

        recent = self.run_drift(age=3600)
        self.assertEqual(recent.returncode, 0, recent.stderr)
        self.assertIn(
            'release drift: WARN: shipped source changed and remains untagged within 24h',
            recent.stderr,
        )
        self.assertIn('yuelink master sha:', recent.stdout)
        self.assertIn('pubspec version: 1.2.4', recent.stdout)

    def test_exactly_24h_stays_on_the_warn_side_of_the_boundary(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('release_drift_boundary', ROOT / 'scripts/release_drift.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        window = module._LIMITS['UNTAGGED_SHIPPED_SOURCE_SECONDS']
        self.assertEqual(module._source_reasons('v1.2.3', 1_000_000, 1_000_000 + window), ['untagged_recent'])
        self.assertEqual(module._source_reasons('v1.2.3', 1_000_000, 1_000_000 + window + 1), ['untagged_overdue'])

    def test_old_source_fails(self):
        result = self.run_drift(age=86401)
        self.assertEqual(result.returncode, 1)
        self.assertIn('more than 24h', result.stderr)
        self.assertNotIn('WARN', result.stderr)

    def test_channel_mismatch_fails(self):
        result = self.run_drift(channel='1.2.2')
        self.assertEqual(result.returncode, 1)
        self.assertIn('channel differs', result.stderr)
        recent = self.run_drift(channel='1.2.2', age=3600)
        self.assertEqual(recent.returncode, 1)
        self.assertIn('channel differs', recent.stderr)
        self.assertNotIn('WARN', recent.stderr)

    def test_missing_history_or_malformed_channel_is_unknown(self):
        history = self.run_drift(broken='history')
        self.assertEqual(history.returncode, 1)
        self.assertIn('UNKNOWN: unable to read source history', history.stderr)
        self.assertNotIn('update channel', history.stderr)

        manifest = self.run_drift(broken='manifest')
        self.assertEqual(manifest.returncode, 1)
        self.assertIn('UNKNOWN: unable to read update channel', manifest.stderr)
        self.assertNotIn('source history', manifest.stderr)

    def test_network_failure_is_unknown(self):
        # Exercise main with a failed transport without contacting production.
        import importlib.util
        from unittest.mock import patch
        spec = importlib.util.spec_from_file_location('release_drift', ROOT / 'scripts/release_drift.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        result = subprocess.CompletedProcess([], 0, json.dumps(dict(
            sha='a' * 40, tag='v1.2.3', version='1.2.3', first_shipped_at=None)))
        with patch('sys.argv', ['release_drift', '/unused', '--no-fetch']), \
             patch.object(module.subprocess, 'run', return_value=result), \
             patch.object(module.urllib.request, 'urlopen', side_effect=OSError('offline')):
            self.assertEqual(module.main(), 1)

    def test_fetch_passes_http_low_speed_guards_and_bounded_timeout(self):
        import importlib.util
        from unittest.mock import patch
        spec = importlib.util.spec_from_file_location('release_drift', ROOT / 'scripts/release_drift.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        report = subprocess.CompletedProcess([], 0, json.dumps(dict(
            sha='a' * 40, tag='v1.2.3', version='1.2.3', first_shipped_at=None)))
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            return report

        with tempfile.NamedTemporaryFile('w', suffix='.json') as manifest:
            manifest.write(json.dumps({'version': '1.2.3'}))
            manifest.flush()
            with patch('sys.argv', ['release_drift', '/unused', '--manifest-file', manifest.name]), \
                 patch.object(module.subprocess, 'run', side_effect=fake_run):
                self.assertEqual(module.main(), 0)
        self.assertGreaterEqual(len(calls), 3)
        fetch_cmd, fetch_kwargs = calls[0]
        self.assertEqual(
            fetch_cmd,
            [
                'git',
                '-c', 'http.connectTimeout=15',
                '-c', 'http.lowSpeedLimit=1024',
                '-c', 'http.lowSpeedTime=20',
                'fetch', '--quiet', '--tags', 'origin',
                'refs/heads/master:refs/remotes/origin/master',
            ],
        )
        self.assertEqual(fetch_kwargs.get('timeout'), 120)
        local_git = [
            (cmd, kwargs) for cmd, kwargs in calls if cmd[:1] == ['git'] and 'fetch' not in cmd
        ]
        self.assertTrue(local_git)
        for cmd, kwargs in local_git:
            self.assertNotIn('fetch', cmd)
            self.assertNotIn('https://', ' '.join(cmd))
            self.assertEqual(kwargs.get('timeout'), module._CORE_PIN_GIT_TIMEOUT_SECONDS)
            self.assertIs(kwargs.get('stdin'), subprocess.DEVNULL)
        version_calls = [cmd for cmd, _kwargs in calls if cmd[:1] == ['bash']]
        self.assertEqual(version_calls, [[
            'bash',
            str(Path('/unused').resolve() / 'scripts/check-version-bump.sh'),
            '--ref',
            'refs/remotes/origin/master',
            '--report-json',
        ]])


class SourceServiceIntegrationTests(unittest.TestCase):
    def test_service_only_change_fails_source_admission_and_old_change_fails_drift(self):
        source = os.environ.get('SOURCE_VERSION_GATE_REPO')
        scripts = Path(source) / 'scripts' if source else ROOT / 'tests/fixtures/source-version-gate'
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)

            def git(*args, env=None):
                return subprocess.check_output(['git', *args], cwd=repo, env=env,
                                               stderr=subprocess.PIPE).decode().strip()

            git('init', '-q')
            for key, value in (('user.name', 'Test'), ('user.email', 'test@example.invalid'),
                               ('commit.gpgsign', 'false'), ('tag.gpgsign', 'false'),
                               ('core.hooksPath', '/dev/null')):
                git('config', key, value)
            (repo / 'scripts').mkdir()
            for name in ('check-version-bump.sh', 'version_gate.py'):
                self.assertTrue((scripts / name).is_file(), f'Missing source gate fixture: {scripts / name}')
                shutil.copyfile(scripts / name, repo / 'scripts' / name)
            (repo / 'pubspec.yaml').write_text('version: 1.2.3+4\n')
            (repo / 'service').mkdir()
            service = repo / 'service/main.go'
            service.write_text('package main\n')
            git('add', '.')
            git('commit', '-qm', 'baseline')
            git('tag', 'v1.2.3')
            manifest = repo / 'manifest.json'
            manifest.write_text(json.dumps({'version': '1.2.3'}))
            gate = ['bash', str(repo / 'scripts/check-version-bump.sh'), '--ref', 'HEAD']
            drift = ['bash', str(ROOT / 'scripts/release-drift.sh'), str(repo),
                     '--no-fetch', '--manifest-file', str(manifest)]
            git('update-ref', 'refs/remotes/origin/master', 'HEAD')
            for command in (gate, drift):
                result = subprocess.run(command, cwd=repo, text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
            service.write_text('package main\nfunc main() {}\n')
            git('add', 'service/main.go')
            git('commit', '-qm', 'native service change', env=dict(
                os.environ, GIT_AUTHOR_DATE='2020-01-01T00:00:00Z',
                GIT_COMMITTER_DATE='2020-01-01T00:00:00Z'))
            git('update-ref', 'refs/remotes/origin/master', 'HEAD')
            result = subprocess.run(gate, cwd=repo, text=True, capture_output=True)
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn('bump pubspec version', result.stderr)
            report = subprocess.check_output(gate + ['--report-json'], cwd=repo, text=True)
            self.assertEqual(json.loads(report)['first_shipped_at'], 1577836800)
            result = subprocess.run(drift, cwd=repo, text=True, capture_output=True)
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn('more than 24h', result.stderr)


class WiringTests(unittest.TestCase):
    def test_noncanonical_tags_fail_before_remote_or_source_reads(self):
        sha = 'a' * 40
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / 'called'
            for name in ('gh', 'git'):
                stub = Path(tmp) / name
                stub.write_text('#!/bin/sh\ntouch "$MARKER"\nexit 1\n')
                stub.chmod(0o755)
            env = dict(os.environ, MARKER=str(marker), PATH=tmp + os.pathsep + os.environ['PATH'])
            for tag in ('v01.2.3', 'v1.02.3', 'v1.2.03', 'v1.2.3+4', 'v1.2.3\n'):
                for command in (
                    ['bash', 'release.sh', tag],
                    ['bash', 'scripts/verify-source-version.sh', tmp, tag, sha],
                    ['bash', 'scripts/verify-source-attestation.sh', 'proof', tag, sha, sha, '1'],
                    ['bash', 'scripts/resolve-release-tag.sh', tag, sha],
                    ['python3', 'scripts/preserve-source-proof.py', tag, sha, sha, '1'],
                ):
                    with self.subTest(tag=tag, entry=command[1]):
                        result = subprocess.run(command, env=env, cwd=ROOT, capture_output=True)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertFalse(marker.exists())

    def test_admission_precedes_public_tag_creation(self):
        source = (ROOT / 'release.sh').read_text()
        self.assertLess(source.index('bash scripts/verify-source-version.sh'), source.index('git tag -s'))

    def test_existing_validation_workflows_invoke_source_gate(self):
        for filename in ('policy-ci.yml', 'source-attestation.yml'):
            workflow = (ROOT / '.github/workflows' / filename).read_text()
            self.assertIn('run: bash scripts/check-version-bump.sh --ref HEAD', workflow)
            self.assertIn('fetch-depth: 0', workflow)


if __name__ == '__main__':
    unittest.main()
