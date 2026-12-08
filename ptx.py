"""Read a Pro Tools .ptx session and package it for a mix engineer.

Decryption is ported from ptformat (https://github.com/zamaudio/ptformat, LGPL-2.1+).
"""
import os
from collections import Counter
import struct
import sys
import unicodedata
import zipfile

AUDIO_EXT = ('.wav', '.aif', '.aiff', '.mxf')
SKIP_DIRS = {'Session File Backups'}


def decrypt(data):
    """Return the decrypted session bytes, or None if the format is unknown."""
    if len(data) < 0x14:
        return None
    xor_type, xor_value = data[0x12], data[0x13]
    if xor_type == 0x01:    # PT 5-9
        mul, neg = 53, False
    elif xor_type == 0x05:  # PT 10+
        mul, neg = 11, True
    else:
        return None
    delta = next((i for i in range(256) if (i * mul) & 0xff == xor_value), 0)
    if neg:
        delta = -delta & 0xff
    key = bytes((i * delta) & 0xff for i in range(256))
    out = bytearray(data)
    if xor_type == 0x01:
        for i in range(0x14, len(out)):
            out[i] ^= key[i & 0xff]
    else:
        # key byte changes every 4096 bytes, so xor whole chunks at once
        for start in [0x14] + list(range(0x1000, len(out), 0x1000)):
            end = min((start | 0xfff) + 1, len(out))
            k = key[(start >> 12) & 0xff]
            out[start:end] = out[start:end].translate(bytes(i ^ k for i in range(256)))
    return bytes(out)


def _blocks(b, pos, end):
    """Yield (content_type, body_start, body_end) for blocks at one level."""
    while pos + 9 <= end:
        if b[pos] != 0x5a:
            pos += 1
            continue
        size, ctype = struct.unpack_from('<IH', b, pos + 3)
        if size < 2 or pos + 7 + size > end:
            pos += 1
            continue
        yield ctype, pos + 9, pos + 7 + size
        pos += 7 + size


def _s(raw):
    try:
        return unicodedata.normalize('NFC', raw.decode('utf-8'))
    except UnicodeDecodeError:
        return raw.decode('latin-1')


def file_table(plain):
    """Parse the audio file table (block 0x1004 > 0x103a).

    Returns (files, session_path): files is a list of (name, original_dir_parts),
    session_path is the parts of the folder the session was saved in.
    Each table entry is <u8 kind><u32 parent><u32 len><name><4cc>;
    kind 0 = volume, 1 = folder, 2 = file.
    """
    for ct, s, e in _blocks(plain, 0x14, len(plain)):
        if ct != 0x1004:
            continue
        for ct2, s2, e2 in _blocks(plain, s, e):
            if ct2 != 0x103a:
                continue
            count, = struct.unpack_from('<I', plain, s2)
            pos, entries = s2 + 4, []
            for _ in range(count):
                kind, parent, n = struct.unpack_from('<BII', plain, pos)
                pos += 9
                entries.append((kind, parent, _s(plain[pos:pos + n])))
                pos += n + 4
                if pos > e2:
                    raise ValueError('file table overruns its block')

            def path(i):
                parts = []
                while 0 <= i < len(entries) and len(parts) < 64:
                    parts.append(entries[i][2])
                    i = entries[i][1]
                return parts[::-1]

            files, seen = [], set()
            for kind, parent, name in entries:
                if kind == 2 and name.lower().endswith(AUDIO_EXT):
                    parts = path(parent)
                    key = (name, tuple(parts))
                    if key not in seen:
                        seen.add(key)
                        files.append((name, parts))
            # the session folder is the one 'Audio Files' sits in
            session = next((path(p) for k, p, n in entries if k == 1 and n == 'Audio Files'), [])
            return files, session
    raise ValueError('no audio file table found')


def _real_path(parts):
    """Turn stored [volume, folder, ...] into a path on this computer."""
    if not parts:
        return None
    vol, rest = parts[0], parts[1:]
    if os.name == 'nt':
        root = vol if vol.endswith(('\\', ':')) else None
        return os.path.join(root, *rest) if root else None
    # /Volumes/<boot disk> is a link to / on macOS
    return os.path.join('/Volumes', vol, *rest) if _safe_component(vol) else None


def _portable_key(name):
    return unicodedata.normalize('NFC', name).casefold()


def _walk_files(folder, skip=SKIP_DIRS):
    for root, dirs, names in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if d not in skip and not d.startswith('.'))
        for name in sorted(names):
            if not name.startswith('.'):
                yield os.path.join(root, name)


def _index(folder, skip=SKIP_DIRS):
    """Keep all candidates rather than silently picking the first basename."""
    found = {}
    for path in _walk_files(folder, skip):
        found.setdefault(_portable_key(os.path.basename(path)), []).append(path)
    return found


def _distinct(paths):
    return list({os.path.normcase(os.path.realpath(p)): p for p in paths}.values())


def _safe_component(part):
    return bool(part) and part not in ('.', '..') and not any(c in part for c in '/\\:')


def _parent_suffix(path, stored_parts):
    actual = os.path.normpath(os.path.dirname(path)).split(os.sep)
    count = 0
    # The first stored component is the original volume, not a directory.
    for left, right in zip(reversed(actual), reversed(stored_parts[1:])):
        if _portable_key(left) != _portable_key(right):
            break
        count += 1
    return count


def resolve(session_dir, files, session_parts, extra_dirs=()):
    """Return archive-relative audio paths and readable labels for unresolved references."""
    counts = Counter(_portable_key(name) for name, _ in files)
    whole = None
    found, missing = {}, []
    selected = set()
    deferred = []
    n = len(session_parts)

    # Resolve every exact path before trying to match any relocated references.
    for i, (name, parts) in enumerate(files):
        hit = None
        if _safe_component(name) and all(_safe_component(p) for p in parts[1:]):
            if session_parts and parts[:n] == session_parts:
                candidate = os.path.join(session_dir, *parts[n:], name)
                if os.path.isfile(candidate):
                    hit = candidate
            if hit is None:
                real = _real_path(parts)
                if real:
                    candidate = os.path.join(real, name)
                    if os.path.isfile(candidate):
                        hit = candidate
        if hit is not None:
            identity = os.path.normcase(os.path.realpath(hit))
            if identity not in selected:
                selected.add(identity)
                found[i] = hit
                continue
        deferred.append(i)

    proposed = {}
    for i in deferred:
        name, parts = files[i]
        key = _portable_key(name)
        if whole is None:
            whole = [_index(session_dir), *(_index(d, skip=()) for d in extra_dirs)]
        paths = [p for p in _distinct(p for index in whole for p in index.get(key, ()))
                 if os.path.normcase(os.path.realpath(p)) not in selected]
        ranked = [(_parent_suffix(p, parts), p) for p in paths]
        score = max((rank for rank, _ in ranked), default=0)
        best = [p for rank, p in ranked if rank == score]
        if _safe_component(name) and len(best) == 1 and (score > 0 or counts[key] == 1):
            proposed[i] = best[0]

    claims = Counter(os.path.normcase(os.path.realpath(p)) for p in proposed.values())
    for i in deferred:
        name, parts = files[i]
        hit = proposed.get(i)
        if hit is not None and claims[os.path.normcase(os.path.realpath(hit))] == 1:
            found[i] = hit
        else:
            missing.append('/'.join([*parts, name]) if counts[_portable_key(name)] > 1 else name)

    archive = {}
    for i, hit in sorted(found.items()):
        name, _ = files[i]
        if counts[_portable_key(name)] > 1:
            # Keep the original basename so Pro Tools can relink by name and ID.
            name = f'OTW Same-Name Audio/{i + 1}/{name}'
        archive[name] = hit
    return archive, missing


def scan(ptx_path, extra_dirs=()):
    """Return (found, missing, ok). ok=False means the session couldn't be read
    and found holds the whole Audio Files folder instead."""
    session_dir = os.path.dirname(os.path.abspath(ptx_path))
    with open(ptx_path, 'rb') as f:
        plain = decrypt(f.read())
    try:
        if plain is None:
            raise ValueError('unknown encryption')
        files, session_parts = file_table(plain)
        if not files:
            raise ValueError('no audio files listed')
    except (ValueError, struct.error):
        audio_dir = os.path.join(session_dir, 'Audio Files')
        return {os.path.relpath(p, audio_dir).replace(os.sep, '/'): p
                for p in _walk_files(audio_dir)}, [], False
    found, missing = resolve(session_dir, files, session_parts, extra_dirs)
    return found, missing, True


def build_zip(ptx_path, found, out_path, progress=lambda done, total: None):
    """Write <Session>/<Session>.ptx, Audio Files/ and Bounced Files/ into a zip."""
    session_dir = os.path.dirname(os.path.abspath(ptx_path))
    top = os.path.splitext(os.path.basename(ptx_path))[0]
    items = [(ptx_path, f'{top}/{os.path.basename(ptx_path)}')]
    items += [(p, f'{top}/Audio Files/{name}') for name, p in sorted(found.items())]
    bounced = os.path.join(session_dir, 'Bounced Files')
    for root, dirs, names in os.walk(bounced):
        dirs[:] = [d for d in dirs if not d.startswith('.')]
        for n in sorted(names):
            if not n.startswith('.'):
                rel = os.path.relpath(os.path.join(root, n), bounced).replace(os.sep, '/')
                items.append((os.path.join(root, n), f'{top}/Bounced Files/{rel}'))
    total = sum(os.path.getsize(p) for p, _ in items) or 1
    done, tmp = 0, out_path + '.part'
    try:
        with zipfile.ZipFile(tmp, 'w', zipfile.ZIP_STORED, allowZip64=True) as z:
            for src, arc in items:
                with open(src, 'rb') as fi, z.open(zipfile.ZipInfo.from_file(src, arc), 'w', force_zip64=True) as fo:
                    while chunk := fi.read(1 << 20):
                        fo.write(chunk)
                        done += len(chunk)
                        progress(done, total)
        os.replace(tmp, out_path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


if __name__ == '__main__':
    # self-check: python ptx.py <session.ptx> ...
    for p in sys.argv[1:]:
        found, missing, ok = scan(p)
        print(f'{os.path.basename(p)}: ok={ok} found={len(found)} missing={len(missing)} {missing[:5]}')
        assert ok, 'session could not be read'
        assert 'com.wav' not in found
        if p.endswith('j1hunnit side missions 1.ptx'):
            assert len(found) == 204, len(found)  # 209 on disk, 5 unused
            assert not {'INPUT_114.wav', 'INPUT_140.wav', 'INPUT_208.wav'} & set(found)
    print('ok')
