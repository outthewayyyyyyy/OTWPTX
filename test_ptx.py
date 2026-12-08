import io
import struct
import tempfile
import unittest
import wave
import zipfile
from pathlib import Path

import ptx


def block(kind, body):
    return b'\x5a\0\0' + struct.pack('<IH', len(body) + 2, kind) + body


def session_bytes(entries):
    table = struct.pack('<I', len(entries))
    for kind, parent, name in entries:
        name = name.encode()
        table += struct.pack('<BII', kind, parent, len(name)) + name + b'\0' * 4
    # PT5-9 header with a zero XOR key, for a disposable parser fixture.
    return bytes(18) + b'\x01\x00' + block(0x1004, block(0x103a, table))


def wav(sample):
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as out:
        out.setparams((1, 2, 48000, 0, 'NONE', 'not compressed'))
        out.writeframes(struct.pack('<h', sample) * 16)
    return buf.getvalue()


class HandoffTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.session = self.root / 'Mix.ptx'
        self.archive = self.root / 'handoff.zip'
        self.entries = [
            (0, 0xffffffff, 'Old Volume'),
            (1, 0, 'Mix'),
            (1, 1, 'Audio Files'),
            (1, 2, 'vocals'),
            (1, 2, 'doubles'),
            (2, 3, 'Lead.wav'),
            (2, 4, 'Lead.wav'),
            (2, 3, 'Lead.wav'),  # repeated reference to the same source
            (2, 2, 'Beat.wav'),
        ]
        self.session.write_bytes(session_bytes(self.entries))

    def put(self, name, sample):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        data = wav(sample)
        path.write_bytes(data)
        return data

    def test_scan_to_zip_preserves_distinct_same_named_wavs(self):
        lead = self.put('Audio Files/vocals/Lead.wav', 100)
        double = self.put('Audio Files/doubles/Lead.wav', 200)
        beat = self.put('Audio Files/Beat.wav', 300)
        bounce = self.put('Bounced Files/Reference.wav', 400)
        found, missing, ok = ptx.scan(self.session)
        self.assertTrue(ok)
        self.assertEqual(missing, [])
        self.assertEqual(len(found), 3)
        ptx.build_zip(self.session, found, str(self.archive))
        with zipfile.ZipFile(self.archive) as zipped:
            self.assertIsNone(zipped.testzip())
            copies = [n for n in zipped.namelist() if n.endswith('/Lead.wav')]
            self.assertEqual(len(set(copies)), 2)
            self.assertCountEqual([zipped.read(n) for n in copies], [lead, double])
            self.assertEqual(zipped.read('Mix/Audio Files/Beat.wav'), beat)
            self.assertEqual(zipped.read('Mix/Bounced Files/Reference.wav'), bounce)
            self.assertEqual(zipped.read('Mix/Mix.ptx'), self.session.read_bytes())

    def test_missing_duplicate_does_not_reuse_the_other_source(self):
        self.put('Audio Files/vocals/Lead.wav', 100)
        self.put('Audio Files/Beat.wav', 300)
        found, missing, ok = ptx.scan(self.session)
        self.assertTrue(ok)
        self.assertEqual(len(found), 2)
        self.assertEqual(missing, ['Old Volume/Mix/Audio Files/doubles/Lead.wav'])

    def test_relocated_media_matches_stored_parent_suffix(self):
        self.put('Relocated/vocals/Lead.wav', 100)
        self.put('Relocated/doubles/Lead.wav', 200)
        self.put('Audio Files/Beat.wav', 300)
        found, missing, ok = ptx.scan(self.session, [self.root / 'Relocated'])
        self.assertTrue(ok)
        self.assertEqual(missing, [])
        self.assertEqual(len(found), 3)

    def test_case_only_filename_difference_gets_separate_zip_paths(self):
        self.entries[6] = (2, 4, 'lead.wav')
        self.session.write_bytes(session_bytes(self.entries))
        self.put('Audio Files/vocals/Lead.wav', 100)
        self.put('Audio Files/doubles/lead.wav', 200)
        self.put('Audio Files/Beat.wav', 300)
        found, missing, ok = ptx.scan(self.session)
        self.assertTrue(ok)
        self.assertEqual(missing, [])
        self.assertEqual(len({key.casefold() for key in found}), 3)

    def test_unreadable_session_fallback_keeps_both_audio_subfolders(self):
        self.session.write_bytes(b'invalid')
        self.put('Audio Files/vocals/Lead.wav', 100)
        self.put('Audio Files/doubles/Lead.wav', 200)
        found, missing, ok = ptx.scan(self.session)
        self.assertFalse(ok)
        self.assertEqual(missing, [])
        self.assertEqual(set(found), {'vocals/Lead.wav', 'doubles/Lead.wav'})


if __name__ == '__main__':
    unittest.main()
