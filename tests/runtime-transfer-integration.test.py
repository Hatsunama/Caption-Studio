"""Exercise the public-artifact boundary, with no GitHub or real build inputs."""
import importlib.util
import json
import os
import shlex
import subprocess
import sys
import zipfile
from pathlib import Path
import unittest
from unittest.mock import patch
import yaml

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('transfer_fixtures', HERE/'runtime-download-diagnostics.test.py')
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)


class PrivateTransferIntegration(unittest.TestCase):
    setUp = fixtures.Diagnostics.setUp
    imported_fixture = fixtures.Diagnostics.imported_fixture
    metadata = fixtures.Diagnostics.metadata

    def prepare_transfer(self, legacy=False):
        source, _ = self.imported_fixture()
        prefix = 'final-signed-inputs-' if legacy else getattr(self.m, 'TRANSFER_PREFIX', 'final-signed-inputs-')
        name = prefix+'456-1'
        self.env.update(GITHUB_RUN_ID='456', GITHUB_RUN_ATTEMPT='2',
                        PREPARE_ARTIFACT_ID='789', PREPARE_ARTIFACT_NAME=name)
        artifact = dict(id=789, name=name, expired=False,
                        workflow_run=dict(id=456, head_sha='b'*40))
        def plaintext_download(args, **kwargs):
            target = Path(args[args.index('--dir')+1])
            for item in source.iterdir():
                (target/item.name).write_bytes(item.read_bytes())
        return artifact, plaintext_download

    def test_legacy_plaintext_artifacts_cannot_be_received(self):
        artifact, download = self.prepare_transfer(legacy=True)
        with patch.dict(os.environ, self.env, clear=True), \
             patch.object(self.m, 'http_open', side_effect=[fixtures.Response(json.dumps(artifact).encode()),
                 self.metadata()[1], self.metadata()[2]]), \
             patch.object(self.m, 'run', side_effect=download):
            with self.assertRaises(self.m.RuntimeFailure):
                self.m.receive(self.root/'received')
        self.assertFalse((self.root/'received').exists())

    def test_missing_transfer_key_fails_before_any_artifact_download(self):
        artifact, download = self.prepare_transfer()
        with patch.dict(os.environ, self.env, clear=True), \
             patch.object(self.m, 'http_open', side_effect=[fixtures.Response(json.dumps(artifact).encode()),
                 self.metadata()[1], self.metadata()[2]]), \
             patch.object(self.m, 'run', side_effect=download) as fetched:
            with self.assertRaises(self.m.RuntimeFailure):
                self.m.receive(self.root/'received')
            fetched.assert_not_called()
        self.assertFalse((self.root/'received').exists())

    def test_plaintext_is_rejected_even_with_the_valid_transfer_key(self):
        artifact, download = self.prepare_transfer()
        self.env['FINAL_RUNTIME_TRANSFER_KEY'] = '12'*32
        with patch.dict(os.environ, self.env, clear=True), \
             patch.object(self.m, 'http_open', side_effect=[fixtures.Response(json.dumps(artifact).encode()),
                 self.metadata()[1], self.metadata()[2]]), \
             patch.object(self.m, 'run', side_effect=download):
            with self.assertRaises(self.m.RuntimeFailure):
                self.m.receive(self.root/'received')
        self.assertFalse((self.root/'received').exists())

    def test_transfer_key_must_not_reach_app_execution(self):
        env = {k:v for k,v in self.env.items() if k != 'GH_TOKEN'}
        env['FINAL_RUNTIME_TRANSFER_KEY'] = '12'*32
        with patch.dict(os.environ, env, clear=True), \
             patch.object(self.m, 'verify_files') as verified, \
             patch.object(self.m, 'run') as child:
            with self.assertRaises(ValueError):
                self.m.emulate(self.root/'assets', self.root/'evidence', 24, 'x86', self.root)
            verified.assert_not_called()
            child.assert_not_called()

    def encrypted_receive(self, producer='1', changed=False, public_source_failure=False):
        source, _ = self.imported_fixture()
        self.env.update(GITHUB_RUN_ID='456', GITHUB_RUN_ATTEMPT='2',
                        PREPARE_ARTIFACT_ID='789', FINAL_RUNTIME_TRANSFER_KEY='12'*32,
                        PREPARE_ARTIFACT_NAME='final-encrypted-inputs-456-'+producer)
        with patch.dict(os.environ, self.env, clear=True):
            context = self.m.transfer_context(self.m.workflow_request(), producer)
        if changed:
            (source/self.m.ASSETS['solana']).write_bytes(b'changed private bytes')
        envelope = self.root/'source.gpg'
        self.m.private_transfer().seal(source, envelope, context, '12'*32,
                                      (*self.m.ASSETS.values(), 'request.json'))
        artifact = dict(id=789, name=self.env['PREPARE_ARTIFACT_NAME'], expired=False,
                        workflow_run=dict(id=456, head_sha='b'*40))
        def encrypted_download(args, **kwargs):
            self.assertNotIn('FINAL_RUNTIME_TRANSFER_KEY', kwargs['env'])
            target = Path(args[args.index('--dir')+1])
            (target/self.m.TRANSFER_FILE).write_bytes(envelope.read_bytes())
        responses = [fixtures.Response(json.dumps(artifact).encode()), self.metadata()[1],
                     fixtures.Response(b'{"status":"behind"}') if public_source_failure else self.metadata()[2]]
        with patch.dict(os.environ, self.env, clear=True), \
             patch.object(self.m, 'http_open', side_effect=responses), \
             patch.object(self.m, 'run', side_effect=encrypted_download):
            self.m.receive(self.root/'received')
        self.assertEqual({p.name:p.read_bytes() for p in source.iterdir()},
                         {p.name:p.read_bytes() for p in (self.root/'received').iterdir()})
        self.assertFalse(list(self.root.glob('caption-private-transfer-*')))

    def test_real_encrypted_receive_preserves_exact_bytes(self):
        self.encrypted_receive(producer='2')

    def test_failed_job_rerun_can_use_earlier_encrypted_prepare(self):
        self.encrypted_receive(producer='1')

    def test_hash_failure_after_decryption_removes_the_plaintext(self):
        with self.assertRaises(self.m.RuntimeFailure):
            self.encrypted_receive(changed=True)
        self.assertFalse((self.root/'received').exists())

    def test_public_source_failure_after_decryption_removes_the_plaintext(self):
        with self.assertRaises(self.m.RuntimeFailure):
            self.encrypted_receive(public_source_failure=True)
        self.assertFalse((self.root/'received').exists())

    def test_actual_prepare_command_produces_only_ciphertext_for_upload(self):
        workflow = yaml.load((HERE.parent/'.github/workflows/verify-private-android-runtime.yml').read_text(),
                             Loader=yaml.BaseLoader)
        steps = workflow['jobs']['prepare']['steps']
        seal = next(s for s in steps if 'runtime.py seal ' in s.get('run', ''))
        upload = next(s for s in steps if s.get('id') == 'signed_inputs')
        source, _ = self.imported_fixture()
        source.rename(self.root/'final-assets')
        env = {**os.environ, **self.env, 'GITHUB_RUN_ID':'456', 'GITHUB_RUN_ATTEMPT':'1',
               'RUNNER_TEMP':str(self.root), 'FINAL_RUNTIME_TRANSFER_KEY':'12'*32}
        command = shlex.split(seal['run'].replace('$RUNNER_TEMP', self.root.as_posix()))
        command[0] = sys.executable
        result = subprocess.run(command, cwd=HERE.parent, env=env, capture_output=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stdout.decode()+result.stderr.decode())
        envelope = Path(upload['with']['path'].replace('${{ runner.temp }}', str(self.root)))
        self.assertTrue(envelope.is_file())
        self.assertFalse(zipfile.is_zipfile(envelope))
        public_zip = self.root/'public-actions-artifact.zip'
        with zipfile.ZipFile(public_zip, 'w') as z:
            z.write(envelope, envelope.name)
        with zipfile.ZipFile(public_zip) as z:
            self.assertEqual(z.namelist(), ['signed-inputs.gpg'])
        self.assertNotIn(b'release_id', envelope.read_bytes())
        self.assertNotIn(('12'*32).encode(), result.stdout+result.stderr+envelope.read_bytes())

    def test_workflow_keeps_reports_separate_and_credentials_scoped(self):
        workflow = yaml.load((HERE.parent/'.github/workflows/verify-private-android-runtime.yml').read_text(),
                             Loader=yaml.BaseLoader)
        jobs = workflow['jobs']
        self.assertEqual(jobs['prepare']['permissions'], {'contents':'write'})
        for name in ('runtime','transfer_check'):
            self.assertEqual(jobs[name]['permissions'], {'contents':'read','actions':'read'})
        self.assertEqual(workflow['on']['workflow_dispatch']['inputs']['transfer_only']['default'], 'false')
        for name,job in jobs.items():
            for step in job['steps']:
                if 'upload-artifact@' in step.get('uses',''):
                    expected = '${{ runner.temp }}/signed-inputs.gpg' if step.get('id')=='signed_inputs' else 'evidence/final-runtime/'
                    self.assertEqual(step['with']['path'], expected)
                key = step.get('env',{}).get('FINAL_RUNTIME_TRANSFER_KEY')
                if key and key.startswith('${{ secrets.'):
                    self.assertTrue('runtime.py seal ' in step.get('run','') or
                                    'runtime.py receive ' in step.get('run','') or
                                    'Require private transfer' in step.get('name',''))
        retired = yaml.load((HERE.parent/'.github/workflows/verify-final-android-runtime.yml').read_text(),
                            Loader=yaml.BaseLoader)
        self.assertEqual(retired['permissions'], {})
        self.assertEqual(len(retired['jobs']), 1)
        steps = retired['jobs']['retired']['steps']
        self.assertEqual(len(steps), 1)
        self.assertIn('exit 1', steps[0]['run'])
        self.assertNotIn('uses', steps[0])


if __name__ == '__main__':
    unittest.main()
