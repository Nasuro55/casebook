import io
import json
import os
import sqlite3
import stat
import tempfile
import time
import unittest
import zipfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from casebook.filing import FOLDER, PATIENT_FOLDER, organize_patient_folders, prepare_materials
from casebook.intake import import_source
from casebook.parsing import save_parse
from casebook.store import Store
from casebook.web import archive_time, create_app
from test_filing import HEADERS, sample_pdf


def sample_library(root, *, marker):
    source = root / 'input'
    source.mkdir(parents=True)
    (source / 'report.pdf').write_bytes(sample_pdf() + b'\n% ' + marker + b'\n')
    (source / 'notes.txt').write_text(marker.decode('ascii'), encoding='utf-8')
    store = Store(root / 'data')
    batch = import_source(store, source)
    with store.connect() as db:
        file_id = db.execute("SELECT file_id FROM files WHERE kind='pdf'").fetchone()[0]
    text = '患者：测试甲\n日期：2026-01-02'
    payload = {'markdown': text, 'content_list': [{'type': 'text', 'page_idx': 0, 'text': text}],
               'tooth_notation': {'schema_version': 1, 'pages_checked': [1], 'detections': []}}
    save_parse(store, file_id, 'fdi', json.dumps(payload).encode())
    assert prepare_materials(store, batch['batch_id'], name='测试甲', day='2026-01-02', ocr=False)['filed'] == 2
    return store


def backup(store, location):
    with store.connect() as live, closing(sqlite3.connect(location)) as snapshot:
        live.backup(snapshot)
        digests = {row[0] for row in live.execute('SELECT sha256 FROM original_objects UNION SELECT raw_sha256 FROM parses')}
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.write(location, 'cases.sqlite3')
        for digest in digests:
            archive.write(store.object_path(digest), f'objects/{digest[:2]}/{digest[2:]}')
    return stream.getvalue()


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.main = sample_library(self.root / 'master', marker=b'one')
        self.client = self.enterContext(TestClient(create_app(self.root / 'jobs', self.main.root),
                                                    base_url='http://127.0.0.1', headers=HEADERS))

    def wait(self, job):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            result = self.client.get('/api/jobs/' + job['job_id']).raise_for_status().json()
            if result['status'] in ('failed', 'complete', 'needs_review'):
                return result
            time.sleep(.025)
        self.fail('Job did not finish')

    def upload_backup(self, filename, payload):
        job = self.client.post('/api/jobs', json={'operation': 'merge_database',
            'files': [{'name': filename, 'size': len(payload)}]}).raise_for_status().json()
        path = '/api/jobs/' + job['job_id']
        self.client.put(path + '/files/0', content=payload).raise_for_status()
        self.client.post(path + '/start').raise_for_status()
        return self.wait(job)

    def items(self, **params):
        return self.client.get('/api/materials', params=params).raise_for_status().json()['items']

    def test_type_filter_patient_folder_and_shanghai_time(self):
        [pdf] = self.items(type='pdf')
        [text] = self.items(type='text')
        self.assertEqual([pdf['type'], text['type']], ['pdf', 'text'])
        self.assertEqual(self.items(type='dicom'), [])
        self.assertEqual(pdf['patient_folder'], text['patient_folder'])
        self.assertEqual(len(self.items(patient=pdf['archive_patient_id'])), 2)
        self.assertEqual(self.items(type='pdf', patient=pdf['archive_patient_id'])[0]['entry_id'], pdf['entry_id'])
        for item in (pdf, text):
            expected = self.main.root / FOLDER / item['archive_path']
            actual = self.main.root / PATIENT_FOLDER / item['patient_folder'] / item['archive_path']
            self.assertTrue(os.path.samefile(expected, actual))
            instant = datetime.fromisoformat(item['filed_at'])
            self.assertEqual(instant.utcoffset(), timedelta(hours=8))
            self.assertLess(abs((datetime.now(timezone.utc) - instant).total_seconds()), 60)
            self.assertFalse(item['filed_at_historical'])
        self.assertEqual(archive_time('2025-12-31 18:59:59'), '2026-01-01T02:59:59+08:00')

    def test_patient_folder_check_recreates_missing_and_verifies_copies(self):
        pdf, notes = self.items(type='pdf')[0], self.items(type='text')[0]
        folder = self.main.root / PATIENT_FOLDER / pdf['patient_folder']
        missing, copy = (folder / item['archive_path'] for item in (pdf, notes))
        original = self.main.root / FOLDER / notes['archive_path']
        for path in (missing, copy):
            path.chmod(stat.S_IREAD | stat.S_IWRITE)
            path.unlink()
        copy.write_bytes(original.read_bytes())
        self.assertEqual(organize_patient_folders(self.main),
                         {'folders': 1, 'files': 2, 'added': 1, 'reused': 1, 'failed': 0})
        copy.write_bytes(b'bad')
        self.assertEqual(organize_patient_folders(self.main),
                         {'folders': 1, 'files': 2, 'added': 0, 'reused': 1, 'failed': 1})
        self.assertEqual(copy.read_bytes(), b'bad')
        self.assertEqual(original.read_bytes(), b'one')

    def test_complete_zip_merge_preserves_parses_and_separates_homonyms(self):
        incoming = sample_library(self.root / 'incoming', marker=b'two')
        zipped = backup(incoming, self.root / 'snapshot.sqlite3')
        first = self.upload_backup('source.zip', zipped)
        self.assertEqual(first['status'], 'complete', first['message'])
        self.assertEqual(first['result']['merge']['files_added'], 2)
        self.assertEqual(first['result']['merge']['parses_added'], 1)
        self.assertEqual(first['result']['merge']['filings_added'], 2)
        [new_pdf] = self.items(job_id=first['job_id'], type='pdf')
        self.assertIsNotNone(self.client.get(f"/api/materials/{new_pdf['entry_id']}").json()['fdi'])
        folders = {item['patient_folder'] for item in self.items(type='pdf')}
        self.assertEqual(len(folders), 2)
        self.assertIn('测试甲', folders)
        repeated = self.upload_backup('again.zip', zipped)
        self.assertTrue(repeated['result']['merge']['duplicate'])
        self.assertEqual(len(self.items()), 4)

    def test_local_path_reads_source_objects_and_exact_files_reuse_identity(self):
        incoming = sample_library(self.root / 'incoming', marker=b'one')
        empty = self.upload_backup('source.sqlite3', incoming.db_path.read_bytes())
        self.assertEqual(empty['status'], 'complete', empty['message'])
        pdfs = self.items(type='pdf')
        self.assertEqual(len(pdfs), 2)
        self.assertEqual(len({item['patient_folder'] for item in pdfs}), 1)
        second = sample_library(self.root / 'new', marker=b'three')
        missing = self.upload_backup('missing.sqlite3', second.db_path.read_bytes())
        self.assertEqual(missing['status'], 'failed')
        self.assertIn('原件', missing['message'])
        local = self.client.post('/api/jobs/merge-local', json={'path': str(second.root)}).raise_for_status().json()
        imported = self.wait(local)
        self.assertEqual(imported['status'], 'complete', imported['message'])
        self.assertEqual(imported['result']['merge']['objects_added'], 2)
        self.assertEqual(len(self.items(type='pdf')), 3)

    def test_merge_filed_sources_without_uploading_and_keep_the_saved_view(self):
        batches = self.client.get('/api/knowledge-bases/sources?kind=batch').raise_for_status().json()['sources']
        patients = self.client.get('/api/knowledge-bases/sources?kind=patient').raise_for_status().json()['sources']
        [pdf] = self.items(type='pdf')
        before = len(self.items())
        result = self.client.post('/api/knowledge-bases', json={'name': '合并资料', 'entries': [pdf['entry_id']],
            'sources': [{'kind': 'batch', 'id': batches[0]['id']}, {'kind': 'patient', 'id': patients[0]['id']}]})
        self.assertEqual(result.status_code, 201, result.text)
        library = result.json()
        self.assertEqual(library['file_count'], 2)
        self.assertEqual(len(self.items()), before)
        self.assertEqual(len(self.items(knowledge=library['knowledge_id'], type='pdf')), 1)
        saved = self.client.get('/api/knowledge-bases').raise_for_status().json()['libraries']
        self.assertEqual(saved[0]['knowledge_id'], library['knowledge_id'])

        with self.main.connect(write=True) as db:
            db.execute('DELETE FROM inventory_heads WHERE batch_id=?', (int(batches[0]['id']),))
        self.assertEqual(self.items(), [])
        self.assertEqual(len(self.items(knowledge=library['knowledge_id'])), 2)
        self.client.get(f"/api/materials/{pdf['entry_id']}").raise_for_status()
        combined = self.client.post('/api/knowledge-bases', json={'name': '再合并',
            'sources': [{'kind': 'library', 'id': library['knowledge_id']}]})
        self.assertEqual(combined.raise_for_status().json()['file_count'], 2)

    def test_merge_prefix_paginates_and_deduplicates_file_occurrences(self):
        source = self.root / 'prefix-source'
        source.mkdir()
        for number in range(51):
            (source / f'{number}.txt').write_text(f'file {number}', encoding='utf-8')
        (source / 'alias.txt').write_bytes(b'one')
        batch = import_source(self.main, source)
        prepare_materials(self.main, batch['batch_id'], name='测试甲', day='2026-01-02', ocr=False)
        distractor = self.root / 'prefix-distractor'
        distractor.mkdir()
        (distractor / 'extra.txt').write_bytes(b'someone else')
        different = import_source(self.main, distractor)
        prepare_materials(self.main, different['batch_id'], name='范测试甲', day='2026-01-02', ocr=False)
        pending = self.root / 'prefix-pending'
        pending.mkdir()
        (pending / '测试甲-附件.txt').write_bytes(b'unfiled')
        unfinished = import_source(self.main, pending)
        prepare_materials(self.main, unfinished['batch_id'], ocr=False)

        url = '/api/knowledge-bases/files'
        first = self.client.get(url, params={'prefix': '测 试甲'}).raise_for_status().json()
        second = self.client.get(url, params={'prefix': '测试甲', 'offset': first['next']}).raise_for_status().json()
        self.assertEqual((first['total'], len(first['items']), len(second['items'])), (53, 50, 3))
        self.assertNotIn('范测试甲', [item['patient_name'] for item in first['items'] + second['items']])
        self.assertEqual(first['revision'], second['revision'])
        search = {'prefix': '测 试甲', 'revision': first['revision']}
        merged = self.client.post('/api/knowledge-bases', json={'name': '按患者查找', 'file_searches': [search],
            'entries': [first['items'][0]['entry_id']]}).raise_for_status().json()
        self.assertEqual(merged['file_count'], 53)

        new = self.items(query='测试甲-附件', state='pending')[0]
        completed = self.client.post(f"/api/materials/{new['entry_id']}/complete",
                                     json={'patient_name': '测试甲', 'material_date': '2026-01-02'})
        completed.raise_for_status()
        stale = self.client.post('/api/knowledge-bases', json={'name': '过期选择', 'file_searches': [search]})
        self.assertEqual(stale.status_code, 422)
        self.assertIn('结果已变化', stale.json()['detail'])

    def test_search_uses_normalized_names_original_filenames_and_paths(self):
        [report] = self.items(type='pdf')
        [notes] = self.items(type='text')
        with self.main.connect(write=True) as db:
            db.execute('UPDATE manifest_entries SET raw_name=?,relative_path=? WHERE entry_id=?',
                       ('首诊_ＣＡＳＥ－Ｋ.pdf', '案卷Ｇ９/首诊_ＣＡＳＥ－Ｋ.pdf', report['entry_id']))
            db.execute('UPDATE manifest_entries SET raw_name=? WHERE entry_id=?',
                       ('林ＣＡＳＥ－Ｋ.txt', notes['entry_id']))
        expected = {report['entry_id'], notes['entry_id']}
        for query in ('测试甲', '测 试甲', '2026-01-02'):
            self.assertEqual({item['entry_id'] for item in self.items(query=query)}, expected)
        self.assertEqual([item['entry_id'] for item in self.items(query='案卷g9')], [report['entry_id']])
        result = self.client.get('/api/knowledge-bases/files', params={'prefix': 'case-k'}).raise_for_status().json()
        self.assertEqual([item['entry_id'] for item in result['items']], [report['entry_id']])

    def test_time_sort_across_pages_with_ties_and_pending_items(self):
        source = self.root / 'several'
        source.mkdir()
        for i in range(55):
            (source / f'{i}.txt').write_text(str(i), encoding='utf-8')
        batch = import_source(self.main, source)
        prepare_materials(self.main, batch['batch_id'], name='示例乙', day='2026-05-02', ocr=False)
        pending_source = self.root / 'missing'
        pending_source.mkdir()
        (pending_source / 'pending.txt').write_text('pending', encoding='utf-8')
        pending_batch = import_source(self.main, pending_source)
        prepare_materials(self.main, pending_batch['batch_id'], ocr=False)

        with self.main.connect(write=True) as db:
            ids = [row[0] for row in db.execute("""SELECT entry_id FROM manifest_entries m
                JOIN material_filing f USING(entry_id) WHERE f.type='text' AND f.state='filed' ORDER BY m.entry_id""")]
            values = [(f'2026-03-01 17:{i % 5:02d}:05', entry_id) for i, entry_id in enumerate(ids)]
            db.executemany('UPDATE material_filing SET filed_at=? WHERE entry_id=?', values)
            timestamp, oldest = min(values)
            db.execute('UPDATE material_filing SET filed_at=NULL,updated_at=? WHERE entry_id=?', (timestamp, oldest))
            pending = db.execute("SELECT entry_id FROM material_filing WHERE state='pending'").fetchone()[0]

        for sort in ('newest', 'oldest'):
            first = self.client.get('/api/materials', params={'type': 'text', 'sort': sort}).raise_for_status().json()
            self.assertEqual(len(first['items']), 50)
            second = self.client.get('/api/materials', params={'type': 'text', 'sort': sort,
                                                              'after': first['next']}).raise_for_status().json()
            expected = [entry for _, entry in sorted(values, reverse=sort == 'newest')] + [pending]
            self.assertEqual([item['entry_id'] for item in first['items'] + second['items']], expected)
            self.assertIsNone(second['next'])
        failed = self.client.post('/api/knowledge-bases', json={'name': '待确认', 'entries': [pending]})
        self.assertEqual(failed.status_code, 422)
