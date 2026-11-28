"""Small, real-GnuPG behavioral regressions; run with python -B this-file."""
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import tempfile
import unittest
import warnings
import zipfile
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('transfer', ROOT / 'scripts/runtime_private_transfer.py')
transfer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(transfer)
KEY = 'ab' * 32
CONTEXT = dict(repository='example/private', workflow_sha='a' * 40,
               run_id='123', producer_attempt='2', request={'nonce': 'one'})
NAMES = ('build.bin', 'request.json', 'receipt.json')
GPG = r'C:\Program Files\Git\usr\bin\gpg.exe' if os.name == 'nt' else shutil.which('gpg')


class TransferTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.shared = tempfile.TemporaryDirectory()
        cls.root = Path(cls.shared.name)
        cls.source = cls.root / 'source'
        cls.source.mkdir()
        cls.payloads = {'build.bin': b'PRIVATE-MARKER-DO-NOT-PUBLISH\x00\xff' * 4096,
                        'request.json': b'{"request":1}', 'receipt.json': b'{"receipt":1}'}
        for name, value in cls.payloads.items():
            (cls.source / name).write_bytes(value)
        cls.envelope = cls.root / 'sealed.gpg'
        transfer.seal(cls.source, cls.envelope, CONTEXT, KEY, NAMES)

    @classmethod
    def tearDownClass(cls):
        cls.shared.cleanup()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.out = self.base / 'output'

    def reject(self, envelope=None, context=None, key=KEY):
        with self.assertRaises(transfer.TransferError):
            transfer.unseal(envelope or self.envelope, self.out,
                            CONTEXT if context is None else context, key, NAMES)
        self.assertFalse(self.out.exists(), 'failure left plaintext output')

    def archive(self, entries=None, context=CONTEXT, compression=zipfile.ZIP_STORED):
        buffer = io.BytesIO()
        with warnings.catch_warnings(), zipfile.ZipFile(buffer, 'w', compression=compression) as archive:
            warnings.simplefilter('ignore', UserWarning)
            archive.writestr('context.json', json.dumps(context))
            for name, data in (entries if entries is not None else self.payloads.items()):
                archive.writestr(name, data)
        return buffer.getvalue()

    def encrypt(self, data):
        plain = self.base / 'test.zip'
        plain.write_bytes(data)
        encrypted = self.base / 'test.gpg'
        def gpg_path(path):
            path = Path(path).resolve()
            return ('/cygdrive/' + path.drive[0].lower() + path.as_posix()[2:]
                    if os.name == 'nt' else str(path))
        with tempfile.TemporaryDirectory() as home:
            result = subprocess.run([GPG, '--no-options', '--homedir', gpg_path(home), '--batch',
                '--no-tty', '--pinentry-mode', 'loopback', '--no-symkey-cache',
                '--passphrase-fd', '0', '--cipher-algo', 'AES256',
                '--force-mdc', '--compress-algo', 'none', '--output', gpg_path(encrypted),
                '--symmetric', gpg_path(plain)], input=(KEY + '\n').encode(),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
                env={k: v for k, v in os.environ.items() if k.upper() in
                     {'SYSTEMROOT', 'WINDIR', 'PATH', 'TEMP', 'TMP'}})
            subprocess.run([str(Path(GPG).with_name('gpgconf.exe' if os.name == 'nt' else 'gpgconf')),
                            '--homedir', gpg_path(home), '--kill', 'gpg-agent'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
            self.assertEqual(result.returncode, 0, 'Synthetic archive encryption failed')
        return encrypted

    def test_real_roundtrip_confidentiality_and_exact_bytes(self):
        ciphertext = self.envelope.read_bytes()
        self.assertNotIn(b'PRIVATE-MARKER', ciphertext)
        self.assertNotIn(b'context.json', ciphertext)
        transfer.unseal(self.envelope, self.out, CONTEXT, KEY, list(NAMES))
        self.assertEqual(set(p.name for p in self.out.iterdir()), set(NAMES))
        for name, value in self.payloads.items():
            self.assertEqual((self.out / name).read_bytes(), value)
            self.assertEqual((self.out / name).stat().st_nlink, 1)

    def test_wrong_key(self):
        self.reject(key='cd' * 32)

    def test_invalid_keys(self):
        for key in ('', KEY.upper(), 'a' * 63, 'a' * 65, 'g' * 64, KEY + '\n', None):
            with self.subTest(key=repr(key)):
                self.reject(key=key)

    def test_corruption(self):
        data = bytearray(self.envelope.read_bytes())
        data[len(data) // 2] ^= 1
        bad = self.base / 'corrupt.gpg'
        bad.write_bytes(data)
        self.reject(bad)

    def test_truncation(self):
        bad = self.base / 'truncated.gpg'
        bad.write_bytes(self.envelope.read_bytes()[:-24])
        self.reject(bad)

    def test_every_context_field_binds(self):
        for field in CONTEXT:
            altered = dict(CONTEXT, **{field: 'different'})
            with self.subTest(field=field):
                self.reject(context=altered)

    def test_context_type_not_coerced(self):
        self.reject(context=dict(CONTEXT, producer_attempt=2))

    def test_existing_destinations_preserved(self):
        self.out.mkdir()
        (self.out / 'keep').write_bytes(b'keep')
        with self.assertRaises(transfer.TransferError):
            transfer.unseal(self.envelope, self.out, CONTEXT, KEY, NAMES)
        self.assertEqual((self.out / 'keep').read_bytes(), b'keep')
        before = self.envelope.read_bytes()
        with self.assertRaises(transfer.TransferError):
            transfer.seal(self.source, self.envelope, CONTEXT, KEY, NAMES)
        self.assertEqual(self.envelope.read_bytes(), before)

    def test_missing_envelope(self):
        self.reject(self.base / 'missing')

    def test_authenticated_archive_rejections(self):
        cases = {
            'duplicate': list(self.payloads.items()) + [('build.bin', b'duplicate')],
            'traversal': list(self.payloads.items()) + [('../escape', b'escape')],
            'extra': list(self.payloads.items()) + [('extra', b'extra')],
            'missing': [('build.bin', b'x')],
            'empty': [(n, b'' if n == 'build.bin' else v) for n, v in self.payloads.items()],
            'request-limit': [(n, b'x' * (65536 + 1) if n == 'request.json' else v)
                              for n, v in self.payloads.items()],
        }
        for label, entries in cases.items():
            with self.subTest(label=label):
                target = self.base / 'test.gpg'
                if target.exists():
                    target.unlink()
                self.reject(self.encrypt(self.archive(entries)))
        self.assertFalse((self.base / 'escape').exists())

    def test_authenticated_symlink_rejected(self):
        link = zipfile.ZipInfo('build.bin')
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        self.reject(self.encrypt(self.archive([(link, b'/etc/passwd'),
                    ('request.json', b'{}'), ('receipt.json', b'{}')])))

    def test_authenticated_compression_rejected(self):
        self.reject(self.encrypt(self.archive(compression=zipfile.ZIP_DEFLATED)))

    def test_authenticated_claimed_size_limits_without_large_fixtures(self):
        for name, claimed in [('build.bin', 1024 ** 3 + 1),
                              ('request.json', 65537), ('receipt.json', 1024 ** 2 + 1)]:
            with self.subTest(name=name):
                data = bytearray(self.archive())
                start = 0
                while True:
                    start = data.index(b'PK\x01\x02', start)
                    length = struct.unpack_from('<H', data, start + 28)[0]
                    if data[start + 46:start + 46 + length] == name.encode():
                        struct.pack_into('<II', data, start + 20, claimed, claimed)
                        break
                    start += 4
                target = self.base / 'test.gpg'
                if target.exists():
                    target.unlink()
                self.reject(self.encrypt(data))

    def test_authenticated_total_limit(self):
        encrypted = self.encrypt(self.archive())
        with mock.patch.object(transfer, 'MAX_TOTAL', 64):
            self.reject(encrypted)

    def test_unbounded_zip_directory_rejected_before_parser(self):
        data = bytearray(self.archive())
        end = data.rfind(b'PK\x05\x06')
        struct.pack_into('<I', data, end + 12, 256 * 1024 + 1)
        encrypted = self.encrypt(data)
        with mock.patch.object(zipfile, 'ZipFile', side_effect=AssertionError('parser reached')) as parser:
            self.reject(encrypted)
        parser.assert_not_called()

    def test_authenticated_invalid_and_duplicate_context(self):
        for raw in (b'{"repository":1,"repository":2}', b'{invalid', b'{}'):
            with self.subTest(raw=raw):
                buffer = io.BytesIO()
                with zipfile.ZipFile(buffer, 'w') as archive:
                    archive.writestr('context.json', raw)
                    for name, value in self.payloads.items():
                        archive.writestr(name, value)
                target = self.base / 'test.gpg'
                if target.exists():
                    target.unlink()
                self.reject(self.encrypt(buffer.getvalue()))

    def test_missing_integrity_status_and_hostile_stderr_fail_closed(self):
        class FakeProcess:
            def __init__(self, *args, **kwargs):
                self.stdin = io.BytesIO()
                self.stdout = io.BytesIO(b'[GNUPG:] DECRYPTION_OKAY\n')
                self.stderr = io.BytesIO((KEY + ' credential-canary').encode())
            def wait(self, timeout=None):
                return 0
            def poll(self):
                return 0
        with mock.patch.object(subprocess, 'Popen', FakeProcess), \
             mock.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)), \
             mock.patch.object(zipfile, 'ZipFile') as parser:
            with self.assertRaises(transfer.TransferError) as failure:
                transfer.unseal(self.envelope, self.out, CONTEXT, KEY, NAMES)
        parser.assert_not_called()
        self.assertNotIn(KEY, str(failure.exception))
        self.assertNotIn('credential-canary', str(failure.exception))
        self.assertFalse(self.out.exists())

    def test_symlink_source_rejected(self):
        source = self.base / 'source'
        shutil.copytree(self.source, source)
        (source / 'build.bin').unlink()
        try:
            (source / 'build.bin').symlink_to(self.source / 'build.bin')
        except OSError:
            # Windows accounts often cannot create symlinks; still exercise
            # rejection through the actual lstat boundary instead of skipping.
            original = Path.lstat
            def link_stat(path, *args, **kwargs):
                if path == source / 'build.bin':
                    values = list((self.source / 'build.bin').stat())
                    values[0] = stat.S_IFLNK | 0o777
                    return os.stat_result(values)
                return original(path, *args, **kwargs)
            with mock.patch.object(Path, 'lstat', link_stat):
                with self.assertRaises(transfer.TransferError):
                    transfer.seal(source, self.base / 'sealed', CONTEXT, KEY, NAMES)
        else:
            with self.assertRaises(transfer.TransferError):
                transfer.seal(source, self.base / 'sealed', CONTEXT, KEY, NAMES)
        self.assertFalse((self.base / 'sealed').exists())

    def test_invalid_names_rejected(self):
        for names in (('../escape',), ('a/b',), ('a\\b',), ('C:evil',),
                      ('build.bin', 'build.bin'), ('A', 'a'), ('CON.txt',),
                      ('context.json',), (), 'build.bin'):
            with self.subTest(names=names):
                with self.assertRaises(transfer.TransferError):
                    transfer.seal(self.source, self.base / 'sealed', CONTEXT, KEY, names)
                self.assertFalse((self.base / 'sealed').exists())

    def test_copy_uses_bounded_reads(self):
        class BoundedReader(io.BytesIO):
            def read(self, size=-1):
                self_test.assertGreater(size, 0)
                self_test.assertLessEqual(size, 1024 * 1024)
                return super().read(size)
        self_test = self
        output = io.BytesIO()
        value = b'x' * (1024 * 1024)
        self.assertEqual(transfer._copy(BoundedReader(value), output, len(value)), len(value))
        self.assertEqual(output.getvalue(), value)

    def test_zip64_directory_cannot_override_bounded_directory(self):
        data = bytearray(self.archive())
        end = data.rfind(b'PK\x05\x06')
        length = struct.unpack_from('<I', data, end + 12)[0]
        locator = struct.pack('<4sIQI', b'PK\x06\x07', 0, 0, 1)
        data[end:end] = locator
        struct.pack_into('<I', data, end + 20 + 12, length + 20)
        encrypted = self.encrypt(data)
        with mock.patch.object(zipfile, 'ZipFile') as parser:
            self.reject(encrypted)
        parser.assert_not_called()

    def test_context_checked_before_any_payload_open(self):
        original = zipfile.ZipFile.open
        opened = []
        def track(archive, name, *args, **kwargs):
            opened.append(name.filename if isinstance(name, zipfile.ZipInfo) else name)
            return original(archive, name, *args, **kwargs)
        with mock.patch.object(zipfile.ZipFile, 'open', track):
            self.reject(context=dict(CONTEXT, run_id='replay'))
        self.assertEqual(opened, ['context.json'])

    def test_source_hardlinks_and_nonregular_rejected(self):
        source = self.base / 'source'
        shutil.copytree(self.source, source)
        os.link(source / 'build.bin', source / 'alias')
        with self.assertRaises(transfer.TransferError):
            transfer.seal(source, self.base / 'sealed', CONTEXT, KEY, NAMES)
        self.assertFalse((self.base / 'sealed').exists())
        (source / 'alias').unlink()
        (source / 'build.bin').unlink()
        (source / 'build.bin').mkdir()
        with self.assertRaises(transfer.TransferError):
            transfer.seal(source, self.base / 'sealed', CONTEXT, KEY, NAMES)

    def test_credentials_not_in_args_env_or_errors(self):
        original = subprocess.Popen
        observed = []
        def inspect(args, **kwargs):
            observed.append(args)
            self.assertNotIn(KEY, repr(args))
            self.assertNotIn('credential-canary', repr(kwargs.get('env')))
            self.assertIn(kwargs['stdin'], (subprocess.PIPE, subprocess.DEVNULL))
            return original(args, **kwargs)
        with mock.patch.dict(os.environ, {'GH_TOKEN': 'credential-canary',
             'GITHUB_TOKEN': 'credential-canary', 'PRIVATE_TRANSFER_SECRET': 'credential-canary'}), \
             mock.patch.object(subprocess, 'Popen', side_effect=inspect):
            transfer.unseal(self.envelope, self.out, CONTEXT, KEY, NAMES)
        self.assertTrue(observed)
        shutil.rmtree(self.out)
        with mock.patch.object(subprocess, 'Popen', side_effect=OSError(KEY + ' credential-canary')):
            with self.assertRaises(transfer.TransferError) as failure:
                transfer.unseal(self.envelope, self.out, CONTEXT, KEY, NAMES)
        self.assertNotIn(KEY, str(failure.exception))
        self.assertNotIn('credential-canary', str(failure.exception))
        self.assertIsNone(failure.exception.__cause__)
        self.assertFalse(self.out.exists())

    def test_extraction_failure_removes_owned_directory(self):
        with mock.patch.object(transfer, '_copy', side_effect=OSError('disk full')):
            self.reject()

    def test_seal_cancellation_removes_owned_envelope_and_temp(self):
        original_temp = tempfile.TemporaryDirectory
        for exception in (KeyboardInterrupt, SystemExit):
            with self.subTest(exception=exception.__name__):
                temporary_paths = []
                def temporary(*args, **kwargs):
                    result = original_temp(*args, **kwargs)
                    temporary_paths.append(Path(result.name))
                    return result
                cancelled = exception('cancelled')
                envelope = self.base / ('cancelled-' + exception.__name__)
                with mock.patch.object(tempfile, 'TemporaryDirectory', temporary), \
                     mock.patch.object(transfer, '_copy', side_effect=cancelled):
                    with self.assertRaises(exception) as failure:
                        transfer.seal(self.source, envelope, CONTEXT, KEY, NAMES)
                self.assertIs(failure.exception, cancelled)
                self.assertFalse(envelope.exists(), 'cancellation left reserved envelope')
                self.assertTrue(temporary_paths)
                self.assertTrue(all(not p.exists() for p in temporary_paths))

    def test_unseal_cancellation_removes_owned_plaintext_and_temp(self):
        original_temp = tempfile.TemporaryDirectory
        for exception in (KeyboardInterrupt, SystemExit):
            with self.subTest(exception=exception.__name__):
                self.out = self.base / ('cancelled-' + exception.__name__)
                temporary_paths = []
                def temporary(*args, **kwargs):
                    result = original_temp(*args, **kwargs)
                    temporary_paths.append(Path(result.name))
                    return result
                cancelled = exception('cancelled')
                original_copy = transfer._copy
                calls = []
                def interrupt_after_payload(*args, **kwargs):
                    if calls:
                        raise cancelled
                    calls.append(True)
                    return original_copy(*args, **kwargs)
                with mock.patch.object(tempfile, 'TemporaryDirectory', temporary), \
                     mock.patch.object(transfer, '_copy', interrupt_after_payload):
                    with self.assertRaises(exception) as failure:
                        transfer.unseal(self.envelope, self.out, CONTEXT, KEY, NAMES)
                self.assertIs(failure.exception, cancelled)
                self.assertFalse(self.out.exists(), 'cancellation left usable plaintext')
                self.assertTrue(temporary_paths)
                self.assertTrue(all(not p.exists() for p in temporary_paths))

    def test_missing_tool_and_timeout_fail_closed(self):
        with mock.patch.object(transfer, '_find_gpg', return_value=None):
            self.reject()
        original_wait = subprocess.Popen.wait
        timed_out = []
        def timeout_once(process, timeout=None):
            if timeout == transfer.TIMEOUT and not timed_out:
                timed_out.append(True)
                raise subprocess.TimeoutExpired('gpg', timeout)
            return original_wait(process, timeout=timeout)
        with mock.patch.object(subprocess.Popen, 'wait', timeout_once):
            self.reject()
        self.assertTrue(timed_out)


if __name__ == '__main__':
    unittest.main(verbosity=2)
