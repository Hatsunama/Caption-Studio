"""Bounded private transport for an already signed build envelope.

This module does not verify signatures. The caller supplies the complete context
and filenames, then verifies the signed contents after successful unsealing.
The caller owns exact source-directory membership validation: seal archives only
the trusted supplied names and ignores other source entries. Unseal always
requires exactly those archive members plus the internal context.json.
AES256 + mandatory MDC is deliberately used across GnuPG 2.4 installations.
Temporary plaintext is unlinked, not securely erased; use a trusted runner disk.
"""
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import tempfile
import threading
import zipfile

CHUNK = 1024 * 1024
MAX_PAYLOAD = 1024 ** 3
MAX_TOTAL = 3 * MAX_PAYLOAD + 2 * CHUNK
MAX_CONTEXT = 65536
TIMEOUT = 600
FIELDS = {'repository', 'workflow_sha', 'run_id', 'producer_attempt', 'request'}


class TransferError(Exception):
    """Transfer rejected; messages intentionally contain no subprocess text."""


def _find_gpg():
    if os.name == 'nt':
        candidate = Path(r'C:\Program Files\Git\usr\bin\gpg.exe')
        return str(candidate) if candidate.is_file() else None
    return shutil.which('gpg')


def _environment():
    # An allowlist also excludes secrets whose variable names are not known here.
    allowed = {'SYSTEMROOT', 'WINDIR', 'PATH', 'TEMP', 'TMP', 'LANG', 'LC_ALL'}
    return {k: v for k, v in os.environ.items() if k.upper() in allowed}


def _gpg_path(path):
    path = Path(path).resolve()
    if os.name == 'nt':
        # Git's bundled executable is a Cygwin GnuPG, not a Win32 GnuPG.
        return '/cygdrive/' + path.drive[0].lower() + path.as_posix()[2:]
    return str(path)


def _crypt(source, target, key, decrypt, home):
    executable = _find_gpg()
    if not executable:
        raise TransferError('GnuPG is unavailable')
    gpgconf = Path(executable).with_name('gpgconf.exe' if os.name == 'nt' else 'gpgconf')
    if not gpgconf.is_file():
        raise TransferError('GnuPG cleanup tool is unavailable')
    args = [executable, '--no-options', '--homedir', _gpg_path(home), '--batch',
            '--no-tty', '--pinentry-mode', 'loopback',
            '--no-symkey-cache', '--passphrase-fd', '0', '--status-fd', '1',
            '--no-auto-key-retrieve', '--auto-key-locate', 'clear',
            '--output', _gpg_path(target)]
    if decrypt:
        args += ['--max-output', str(MAX_TOTAL), '--decrypt', _gpg_path(source)]
    else:
        args += ['--cipher-algo', 'AES256', '--force-mdc', '--compress-algo',
                 'none', '--s2k-mode', '3', '--symmetric', _gpg_path(source)]
    # GnuPG may start an agent even with loopback and symmetric caching disabled.
    # Kill only the agent attached to our isolated home in the finally block.
    process = None
    readers = []
    buffers = [bytearray(), bytearray()]
    overflow = threading.Event()

    def drain(pipe, buffer):
        try:
            while True:
                block = pipe.read(4096)
                if not block:
                    break
                if len(buffer) + len(block) > 65536:
                    overflow.set()
                    process.kill()
                    break
                buffer.extend(block)
        except (OSError, ValueError):
            overflow.set()
        finally:
            pipe.close()

    try:
        process = subprocess.Popen(args, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   env=_environment())
        for pipe, buffer in zip((process.stdout, process.stderr), buffers):
            reader = threading.Thread(target=drain, args=(pipe, buffer), daemon=True)
            reader.start()
            readers.append(reader)
        process.stdin.write((key + '\n').encode('ascii'))
        process.stdin.close()
        code = process.wait(timeout=TIMEOUT)
        for reader in readers:
            reader.join(timeout=5)
        if code or overflow.is_set() or any(reader.is_alive() for reader in readers):
            raise TransferError('GnuPG transfer failed')
        statuses = [line.split()[1:] for line in bytes(buffers[0]).splitlines()
                    if line.startswith(b'[GNUPG:] ')]
        if decrypt:
            # A successful exit alone is insufficient: require an authenticated
            # MDC packet, AES256, and both explicit integrity/success statuses.
            if ([b'GOODMDC'] not in statuses or [b'DECRYPTION_OKAY'] not in statuses
                    or [b'DECRYPTION_INFO', b'2', b'9', b'0'] not in statuses
                    or any(s and s[0] in {b'BADMDC', b'ERRMDC', b'DECRYPTION_FAILED'}
                           for s in statuses)):
                raise TransferError('Encrypted envelope integrity rejected')
    finally:
        if process is not None:
            try:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
            finally:
                try:
                    if process.stdin is not None and not process.stdin.closed:
                        process.stdin.close()
                    for reader in readers:
                        reader.join(timeout=5)
                finally:
                    cleanup = subprocess.run([str(gpgconf), '--homedir', _gpg_path(home),
                                              '--kill', 'gpg-agent'], stdin=subprocess.DEVNULL,
                                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                             env=_environment(), timeout=15)
                    if cleanup.returncode:
                        raise TransferError('Isolated GnuPG cleanup failed')


def _context_bytes(context):
    if not isinstance(context, dict) or set(context) != FIELDS:
        raise TransferError('Invalid transfer context')
    try:
        encoded = json.dumps(context, sort_keys=True, separators=(',', ':'),
                             ensure_ascii=True, allow_nan=False).encode('ascii')
        # Reject objects JSON would silently coerce (e.g. tuple or integer keys).
        if json.loads(encoded) != context or len(encoded) > MAX_CONTEXT:
            raise ValueError()
        return encoded
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise TransferError('Invalid transfer context') from None


def _validate(context, key, names):
    if not isinstance(key, str) or re.fullmatch('[0-9a-f]{64}', key) is None:
        raise TransferError('Invalid transfer key')
    if not isinstance(names, (tuple, list)) or not names or len(names) > 128:
        raise TransferError('Invalid transfer filenames')
    seen = {'context.json'}
    for name in names:
        if (not isinstance(name, str) or len(name) > 240
                or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', name)
                or name.endswith('.') or name.casefold() in seen
                or name.split('.')[0].upper() in
                {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(10)),
                 *(f'LPT{i}' for i in range(10))}):
            raise TransferError('Invalid transfer filenames')
        seen.add(name.casefold())
    return _context_bytes(context)


def _limit(name):
    if name == 'request.json':
        return 65536
    if 'receipt' in name.casefold():
        return CHUNK
    return MAX_PAYLOAD


def _regular(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.is_symlink():
        raise TransferError('Payload must be an independent regular file')
    return info


def _open_regular(path):
    before = _regular(path)
    descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
                         | getattr(os, 'O_BINARY', 0))
    stream = os.fdopen(descriptor, 'rb')
    after = os.fstat(stream.fileno())
    if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino) \
            or not stat.S_ISREG(after.st_mode) or after.st_nlink != 1:
        stream.close()
        raise TransferError('Payload changed during transfer')
    return stream, after


def _copy(source, target, limit):
    total = 0
    while True:
        block = source.read(min(CHUNK, limit - total + 1))
        if not block:
            break
        total += len(block)
        if total > limit:
            raise TransferError('Payload exceeds transfer limit')
        target.write(block)
    return total


def _info(name):
    info = zipfile.ZipInfo(name)
    info.create_system = 3
    info.external_attr = (stat.S_IFREG | 0o600) << 16
    info.compress_type = zipfile.ZIP_STORED
    return info


def seal(directory: Path, envelope: Path, context: dict, key: str, names):
    """Create a new encrypted envelope, exclusively; never replace an output."""
    owned = False
    reserved = None
    try:
        binding = _validate(context, key, names)
        directory, envelope = Path(directory), Path(envelope)
        if directory.is_symlink() or not directory.is_dir():
            raise TransferError('Invalid source directory')
        # Reserve ownership before work; GnuPG writes only to a private temp file.
        descriptor = os.open(envelope, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                             | getattr(os, 'O_BINARY', 0), 0o600)
        owned = True
        reserved = os.fdopen(descriptor, 'wb')
        with tempfile.TemporaryDirectory(prefix='runtime-transfer-') as temporary:
            home = Path(temporary)
            home.chmod(0o700)
            archive_path = home / 'payload.zip'
            total = len(binding)
            with zipfile.ZipFile(archive_path, 'w', compression=zipfile.ZIP_STORED) as archive:
                archive.writestr(_info('context.json'), binding)
                for name in names:
                    with _open_regular(directory / name)[0] as source:
                        info = os.fstat(source.fileno())
                        if not 0 < info.st_size <= _limit(name):
                            raise TransferError('Invalid payload size')
                        total += info.st_size
                        if total > MAX_TOTAL:
                            raise TransferError('Transfer exceeds total limit')
                        with archive.open(_info(name), 'w', force_zip64=True) as output:
                            if _copy(source, output, info.st_size) != info.st_size:
                                raise TransferError('Payload changed during transfer')
            if archive_path.stat().st_size > MAX_TOTAL:
                raise TransferError('Transfer exceeds total limit')
            encrypted = home / 'envelope.gpg'
            _crypt(archive_path, encrypted, key, False, home)
            with encrypted.open('rb') as source:
                _copy(source, reserved, MAX_TOTAL + CHUNK)
            reserved.close()
        owned = False
    except BaseException as failure:
        try:
            try:
                if reserved is not None:
                    reserved.close()
            finally:
                if owned:
                    envelope.unlink(missing_ok=True)
        finally:
            # Cleanup also runs for cancellation, which must retain its type
            # and identity even if an ordinary cleanup operation fails.
            if not isinstance(failure, Exception):
                raise failure
        raise TransferError('Unable to seal private runtime transfer') from None


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate context key')
        result[key] = value
    return result


def _bounded_zip_directory(path, count):
    # zipfile eagerly reads its entire central directory. Check its declared
    # bounds first so an authenticated, hostile archive cannot exhaust memory.
    # Our <4GiB/129-entry format needs no ZIP64 end-of-directory structures
    # (ZIP64 *local* headers remain supported for streaming large payloads).
    size = path.stat().st_size
    with path.open('rb') as source:
        source.seek(max(0, size - 65557))
        tail = source.read(65557)
    index = tail.rfind(b'PK\x05\x06')
    if index < 0 or len(tail) - index < 22:
        raise TransferError('Invalid ZIP directory')
    _, disk, start_disk, disk_count, total_count, length, offset, comment = \
        struct.unpack_from('<4s4H2LH', tail, index)
    absolute = size - len(tail) + index
    if (disk or start_disk or disk_count != count or total_count != count
            or length > 256 * 1024 or offset + length != absolute
            or tail[max(0, index - 20):index - 16] == b'PK\x06\x07'
            or index + 22 + comment != len(tail)):
        raise TransferError('Invalid ZIP directory bounds')


def _inspect(archive, names, binding):
    infos = archive.infolist()
    expected = set(names) | {'context.json'}
    if len(infos) != len(expected) or {info.filename for info in infos} != expected:
        raise TransferError('Unexpected archive entries')
    total = 0
    for info in infos:
        mode = info.external_attr >> 16
        if (info.compress_type != zipfile.ZIP_STORED or info.flag_bits & 1
                or info.is_dir() or stat.S_IFMT(mode) not in (0, stat.S_IFREG)
                or info.external_attr & 0x10
                or info.compress_size != info.file_size
                or not 0 < info.file_size <=
                (MAX_CONTEXT if info.filename == 'context.json' else _limit(info.filename))):
            raise TransferError('Invalid archive entry')
        total += info.file_size
    if total > MAX_TOTAL:
        raise TransferError('Transfer exceeds total limit')
    with archive.open('context.json') as source:
        raw = source.read(MAX_CONTEXT + 1)
    parsed = json.loads(raw, object_pairs_hook=_pairs)
    if _context_bytes(parsed) != binding:
        raise TransferError('Transfer context mismatch')


def unseal(envelope: Path, directory: Path, context: dict, key: str, names):
    """Authenticate and validate completely before extracting into a new folder."""
    owned = False
    try:
        binding = _validate(context, key, names)
        envelope, directory = Path(envelope), Path(directory)
        if os.path.lexists(directory):
            raise TransferError('Destination already exists')
        info = _regular(envelope)
        if not 0 < info.st_size <= MAX_TOTAL + CHUNK:
            raise TransferError('Invalid encrypted envelope size')
        with tempfile.TemporaryDirectory(prefix='runtime-transfer-') as temporary:
            home = Path(temporary)
            home.chmod(0o700)
            archive_path = home / 'payload.zip'
            _crypt(envelope, archive_path, key, True, home)
            if archive_path.stat().st_size > MAX_TOTAL:
                raise TransferError('Transfer exceeds total limit')
            _bounded_zip_directory(archive_path, len(names) + 1)
            with zipfile.ZipFile(archive_path) as archive:
                _inspect(archive, names, binding)
                directory.mkdir(mode=0o700)
                owned = True
                for name in names:
                    with archive.open(name) as source, (directory / name).open('xb') as output:
                        size = _copy(source, output, _limit(name))
                    if size != archive.getinfo(name).file_size:
                        raise TransferError('Payload length mismatch')
        owned = False
    except BaseException as failure:
        try:
            if owned:
                shutil.rmtree(directory)
        finally:
            if not isinstance(failure, Exception):
                raise failure
        raise TransferError('Unable to unseal private runtime transfer') from None
