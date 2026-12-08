import io
import json
import os
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing
from pathlib import Path

from PIL import Image

from casebook import catalog
from casebook.ingest import ingest
from casebook.store import Store


def png():
    data = io.BytesIO()
    Image.new('RGB', (4, 3)).save(data, 'PNG')
    return data.getvalue()


class IntakeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / 'source'
        self.source.mkdir()
        self.data = self.root / 'data'

    def test_migrate_legacy_ids_and_track_same_size_replacement(self):
        label, stage = 'Sample', 'Sample_治疗前_2024-01-01'
        folder = self.source / label / stage
        folder.mkdir(parents=True)
        filename = folder / 'image.png'
        filename.write_bytes(png())
        stamp = filename.stat()
        self.data.mkdir()
        with closing(sqlite3.connect(self.data/'cases.sqlite3')) as db:
            schema = (Path(__file__).resolve().parents[1]/'casebook'/'schema.sql').read_text('utf8')
            db.executescript(schema.replace(", 'archive'", ''))
            db.execute("INSERT INTO sources(source_id,source_key,kind,location) VALUES(1,?,'directory',?)",
                       ('dir:'+os.path.normcase(str(self.source)), str(self.source)))
            db.execute("INSERT INTO patients VALUES('legacy',1,?,?,?)", (label, label, label.casefold()))
            db.execute("INSERT INTO encounters VALUES(72,1,?,'legacy','pre','2024-01-01')", (f'{label}/{stage}',))
            db.execute("""INSERT INTO files(file_id,source_id,encounter_id,relative_path,fingerprint,kind,size_bytes)
                VALUES(91,1,72,?,?,'image',?)""", (filename.relative_to(self.source).as_posix(),
                f'{stamp.st_size}:{stamp.st_mtime_ns}', stamp.st_size))
            db.commit()
        store = Store(self.data)
        self.assertEqual(ingest(store, self.source)['new_files'], 0)
        snapshot = Path(store.file_location(91)['local_snapshot'])
        content = snapshot.read_bytes()
        self.assertEqual(content, filename.read_bytes())
        filename.write_bytes(content[:-1] + bytes([content[-1] ^ 1]))
        os.utime(filename, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertFalse(catalog.verify(store, hashes=True, sources=True)['ok'])
        second = ingest(store, self.source)
        self.assertEqual(second['new_files'], 1)
        self.assertFalse(store.file_location(91)['current'])
        self.assertEqual(snapshot.read_bytes(), content)
        self.assertEqual(store.patient_timeline('legacy')[0]['encounter_id'], 72)
        self.assertTrue(catalog.verify(store, hashes=True, sources=True)['ok'])

    def test_nested_archive_preserves_occurrences_and_office_container(self):
        office = io.BytesIO()
        with zipfile.ZipFile(office,'w') as zipout:
            zipout.writestr('[Content_Types].xml', '<Types/>')
            zipout.writestr('word/document.xml', '<document/>')
        inner = io.BytesIO()
        with zipfile.ZipFile(inner,'w') as zipout:
            zipout.writestr('no_extension', png())
            zipout.writestr('renamed.pdf', png())
            zipout.writestr('doc.bin', office.getvalue())
        top = self.source/'case.zip'
        with zipfile.ZipFile(top,'w') as zipout:
            zipout.writestr('inner.bin', inner.getvalue())
            zipout.writestr('incomplete.downloading', b'demo')
        store = Store(self.data)
        result = ingest(store, top)
        self.assertEqual(result['archives'], 2)
        self.assertEqual(result['regular_files'], 4)
        self.assertEqual(result['distinct_file_objects'], 3)
        self.assertEqual(result['issues'], {'incomplete_download': 1})
        self.assertEqual(result['files'], {'image':2, 'office':1, 'other':1})
        verified = catalog.verify(store, hashes=True, sources=True)
        self.assertTrue(verified['ok'])
        self.assertEqual(verified['archive_member_lists_checked'], 2)
        self.assertEqual(ingest(store, top)['new_files'], 0)
        self.assertEqual(catalog.summary(store)['file_occurrences'], 4)

    def test_source_evidence_remains_available(self):
        folder = self.source/'Example'
        folder.mkdir()
        data = {'basic': {}, 'clinical': {'field/name': 12}}
        (folder/'patient_clean.json').write_text(json.dumps(data), 'utf8')
        predicted = self.source/'AI_predict'/'Example'
        predicted.mkdir(parents=True)
        (predicted/'patient_clean.json').write_text(json.dumps(data), 'utf8')
        store = Store(self.data)
        ingest(store, self.source)
        assets = catalog.list_assets(store)
        published = next(r for r in assets if r['role']=='case_export')
        prediction = next(r for r in assets if r['role']=='prediction')
        self.assertEqual(published['sha256'], prediction['sha256'])
        field = catalog.source_values(store, published['entry_id'])[0]
        self.assertEqual((field['pointer'], field['value'], field['status']), ('/clinical/field~1name',12,'source_unreviewed'))
        self.assertFalse(catalog.source_values(store, prediction['entry_id']))
        self.assertNotIn('relative_path', catalog.asset(store, published['entry_id']))
        (folder/'patient_clean.json').unlink()
        ingest(store, self.source)
        self.assertEqual(catalog.summary(store)['unreviewed_source_fields'], 0)
        self.assertEqual(catalog.source_values(store, published['entry_id'])[0]['value'], 12)


if __name__ == '__main__':
    unittest.main()
