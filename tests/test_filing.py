"""Exercise the shorter intake workflow with isolated files and SQLite."""

import io
import os
import struct
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image
from pydicom import dcmwrite
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian, generate_uid

from casebook.filing import FOLDER, prepare_materials
from casebook.formats import inspect_object
from casebook.material_identity import document_fields, filename_fields, material_day
from casebook.parsing import save_parse
from casebook.store import Store
from casebook.web import create_app


HEADERS = {'X-Casebook-Request': '1'}


def sample_pdf():
    text = b'BT /F1 13 Tf 40 300 Td (Patient Name: Demo Person) Tj 0 -22 Td (Study Date: 2026-12-03) Tj ET'
    objects = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 420 420] /Contents 4 0 R '
        b'/Resources << /Font << /F1 5 0 R >> >> >>',
        (b'<< /Length %d >>\nstream\n' % len(text)) + text + b'\nendstream',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
    ]
    pdf = bytearray(b'%PDF-1.4\n')
    positions = []
    for index, obj in enumerate(objects, 1):
        positions.append(len(pdf))
        pdf += b'%d 0 obj\n' % index + obj + b'\nendobj\n'
    xref = len(pdf)
    pdf += b'xref\n0 6\n0000000000 65535 f \n'
    for offset in positions:
        pdf += b'%010d 00000 n \n' % offset
    return bytes(pdf + b'trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % xref)


def png():
    content = io.BytesIO()
    Image.new('RGB', (240, 200), (252, 213, 200)).save(content, 'PNG')
    return content.getvalue()


def sample_dicom():
    ds = Dataset()
    ds.file_meta = FileMetaDataset()
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds.StudyInstanceUID = generate_uid()
    ds.SeriesInstanceUID = generate_uid()
    ds.SOPInstanceUID = generate_uid()
    ds.SOPClassUID = CTImageStorage
    ds.Modality = 'CT'
    ds.PatientName = 'Sample^Radiology'
    ds.PatientID = 'DEMO-CT-01'
    ds.StudyDate = '20261205'
    result = io.BytesIO()
    dcmwrite(result, ds, enforce_file_format=True)
    return result.getvalue()


class IntakeWorkflowTests(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(scratch)
        self.master = self.root / 'data'
        app = create_app(self.root / 'web', self.master)
        self.client = self.enterContext(TestClient(app, base_url='http://127.0.0.1', headers=HEADERS))

    def post_json(self, endpoint, body=None, code=200):
        response = self.client.post(endpoint, json=body)
        self.assertEqual(response.status_code, code, response.text[:500])
        return response.json()

    def upload(self, files, **metadata):
        job = self.post_json('/api/jobs', {'files': [
            {'name': name, 'size': len(content)} for name, content in files], **metadata}, 201)
        key = '/api/jobs/' + job['job_id']
        for slot, (_, content) in enumerate(files):
            response = self.client.put(f'{key}/files/{slot}', content=content)
            self.assertEqual(response.status_code, 200, response.text)
        self.post_json(key + '/start', code=202)
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            record = self.client.get(key).json()
            if record['status'] in ('complete','needs_review','failed'):
                self.assertNotEqual(record['status'], 'failed', record)
                break
            time.sleep(.12)
        else:
            self.fail('Upload did not reach its terminal state')
        self.last_job = record
        payload = self.client.get('/api/materials', params={'job_id': job['job_id']})
        self.assertEqual(payload.status_code, 200, payload.text)
        return payload.json()['items']

    def test_named_files_are_materialized_by_type_without_overwriting(self):
        items = self.upload([('a.txt', b'First'), ('b.txt', b'Second'), ('c.csv', b'size (mm)\n3')], 
                            patient_name='示例甲', material_date='2026-12-03')
        self.assertEqual([r['archive_path'] for r in items], [
            '文本/示例甲+2026-12-03.txt', '文本/示例甲+2026-12-03_002.txt',
            '结构化数据/示例甲+2026-12-03.csv'])
        self.assertEqual((self.master / FOLDER / items[1]['archive_path']).read_bytes(), b'Second')
        self.assertEqual(self.client.get(f"/api/materials/{items[2]['entry_id']}/file").content, b'size (mm)\n3')
        self.assertEqual(self.client.get('/api/graph/ontology.ttl').status_code, 404)

    def test_text_with_pdf_suffix_is_archived_as_text(self):
        text = '这是用于验证文件格式识别的文本。'
        [item] = self.upload([('report.pdf', text.encode('gb18030'))],
                             patient_name='示例甲', material_date='2026-12-03')
        self.assertEqual((item['raw_name'], item['type'], item['format']), ('report.pdf', 'text', 'txt'))
        self.assertEqual(item['archive_path'], '文本/示例甲+2026-12-03.txt')
        details = self.client.get(f"/api/materials/{item['entry_id']}").raise_for_status().json()
        self.assertEqual(details['detected_extension'], '.txt')
        self.assertTrue(any(text in record['text'] for record in details['analysis']['records']))

    def test_pdf_suffix_preserves_content_identification_and_damage(self):
        path = self.root / 'sample.pdf'
        for data, expected in (
            (png(), ('png', None)),
            (sample_pdf(), ('pdf', None)),
            (b'%PDF-1.4\n', ('pdf', 'invalid_pdf')),
            (b'\x01\x00unknown', ('unknown', 'unrecognized_format')),
            ('病例纯文本'.encode('utf-16'), ('txt', None)),
        ):
            with self.subTest(expected=expected):
                path.write_bytes(data)
                result = inspect_object(path, path.name, len(data))
                self.assertEqual((result.name, result.issue), expected)

    def test_format_detection_uses_contents_across_upload_types(self):
        compressed, office = io.BytesIO(), io.BytesIO()
        with zipfile.ZipFile(compressed, 'w') as archive:
            archive.writestr('note.txt', 'hello')
        with zipfile.ZipFile(office, 'w') as archive:
            archive.writestr('[Content_Types].xml', '<Types/>')
            archive.writestr('word/document.xml', '<document/>')
        stl = bytes(80) + struct.pack('<I12fH', 1, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0)
        for name, data, expected in (
            ('photo.tar', png(), 'png'),
            ('report.stl', sample_pdf(), 'pdf'),
            ('scan.docx', sample_dicom(), 'dicom'),
            ('archive.jpg', compressed.getvalue(), 'zip'),
            ('document.dcm', office.getvalue(), 'docx'),
            ('model.zip', stl, 'stl_binary'),
            ('note.stl', '病例正文示例'.encode('utf-8'), 'txt'),
            ('note.json', '病例正文示例'.encode('utf-8'), 'txt'),
        ):
            with self.subTest(name=name):
                path = self.root / name
                path.write_bytes(data)
                self.assertEqual(inspect_object(path, name, len(data)).name, expected)

    def test_photo_classification_does_not_read_the_upload_name(self):
        class FixedPixelModel:
            def predict_many(classifier, paths):
                for path in paths:
                    self.assertRegex(path.name, r'^[0-9a-f]{62}$')
                    with Image.open(path) as photo:
                        self.assertEqual(photo.size, (240, 200))
                return [{'view':'upper_occlusal','suggested_view':'upper_occlusal',
                         'decision':'automatic','score':.97} for _ in paths]
        with patch('casebook.filing.classifier', return_value=FixedPixelModel()):
            [photo] = self.upload([('image_001.dat', png())], patient_name='示例甲', material_date='2026-12-03')
        self.assertEqual(photo['view'], 'upper_occlusal')
        self.assertEqual(photo['archive_path'], '照片/上颌咬合面/示例甲+2026-12-03.png')
        self.assertEqual(photo['evidence']['view'], 'automatic')

    def test_repeat_organize_reuses_only_the_same_model_and_original(self):
        class UncertainModel:
            revision = 'first-model'
            calls = 0

            def predict_many(self, paths):
                self.calls += 1
                return [{'view': None, 'suggested_view': 'lower_occlusal', 'decision': 'uncertain',
                         'model': 'sample', 'score': .63} for _ in paths]

        model = UncertainModel()
        store = Store(self.master)
        with patch('casebook.filing.classifier', return_value=model):
            [first] = self.upload([('image_002.png', png())])
            path = f"/api/materials/{first['entry_id']}"
            prepare_materials(store, deep=False, ocr=False)
            repeat = self.client.get(path).raise_for_status().json()
            self.assertEqual(model.calls, 1)
            for field in ('state', 'suggested_view', 'score', 'reasons', 'evidence'):
                self.assertEqual(repeat[field], first[field])

            model.revision = 'changed-model'
            prepare_materials(store, deep=False, ocr=False)
            self.assertEqual(model.calls, 2)
            with store.connect() as db:
                digest = db.execute('SELECT sha256 FROM manifest_entries WHERE entry_id=?', (first['entry_id'],)).fetchone()[0]
            store.object_path(digest).write_bytes(png() + b'changed')
            prepare_materials(store, deep=False, ocr=False)
            self.assertEqual(model.calls, 3)
            after = self.client.get(path).raise_for_status().json()
            self.assertNotIn('photo_model_revision', after['evidence'])

    def test_missing_metadata_stays_pending_until_confirmed(self):
        with patch('casebook.filing.classifier', return_value=None):
            [photo] = self.upload([('image_001.png', png())])
        self.assertEqual(photo['state'], 'pending')
        self.assertEqual(set(photo['reasons']), {'missing_date','missing_name','photo_view'})
        identifier = photo['entry_id']
        result = self.post_json(f'/api/materials/{identifier}/complete',
                                {'patient_name':'示例乙','material_date':'2026-12-04','view':'lower_occlusal'})
        self.assertEqual(result['archive_path'], '照片/下颌咬合面/示例乙+2026-12-04.png')

    def test_nested_archive_uses_name_and_date_from_original_path(self):
        handle = io.BytesIO()
        with zipfile.ZipFile(handle, 'w') as package:
            package.writestr('示例丙+2026-12-05/报告.txt', 'hello')
        [doc] = self.upload([('batch.jpg', handle.getvalue())])
        self.assertEqual(doc['archive_path'], '文本/示例丙+2026-12-05.txt')

    def test_filename_name_takes_precedence_without_a_date(self):
        with patch('casebook.filing.classifier', return_value=None):
            [item] = self.upload([('王示例-前 头正.png', png())], patient_name='批次默认')
        self.assertEqual(item['patient_name'], '王示例')
        self.assertEqual(item['evidence']['name'], 'filename')
        self.assertIsNone(item['material_date'])
        self.assertIn('missing_date', item['reasons'])
        self.assertNotIn('missing_name', item['reasons'])

    def test_identical_original_recovers_date_for_the_matching_name(self):
        class RecognisedView:
            def predict_many(self, paths):
                return [{'view': 'other', 'decision': 'automatic'} for _ in paths]

        photo = png()
        with patch('casebook.filing.classifier', return_value=RecognisedView()):
            [prior] = self.upload([('王示例+2026-12-08.png', photo)])
            [repeat] = self.upload([('王示例-前 头正.png', photo)])
            [other] = self.upload([('李示例-前 头正.png', photo)])
        self.assertEqual(repeat['archive_path'], prior['archive_path'])
        self.assertEqual(repeat['evidence']['name'], 'filename')
        self.assertEqual(repeat['evidence']['date'], 'original')
        self.assertIsNone(other['archive_path'])
        self.assertIn('missing_date', other['reasons'])

    def test_zip_recognises_mixed_contents_and_uses_separate_names(self):
        handle = io.BytesIO()
        with zipfile.ZipFile(handle, 'w') as package:
            package.writestr('one.unknown', sample_dicom())
            package.writestr('two.unknown', sample_pdf())
        import json

        def parse(store, file_id, engine):
            text = '患者：李示例\n日期：2026-12-03'
            raw = json.dumps({
                'markdown': text, 'content_list': [{'type': 'text', 'page_idx': 0, 'text': text}],
                'tooth_notation': {'schema_version': 1, 'pages_checked': [1], 'detections': []},
            }).encode()
            return save_parse(store, file_id, engine, raw)

        with patch('casebook.filing.parse_document', side_effect=parse):
            records = self.upload([('mixed.zip', handle.getvalue()), ('plain.txt', b'demo')],
                                  patient_name='王示例', material_date='2026-12-08')
        items = {item['type']: item for item in records}
        self.assertEqual(items['dicom']['archive_path'], 'DICOM影像/Sample Radiology+2026-12-05.dcm')
        self.assertEqual(items['pdf']['archive_path'], 'PDF文档/李示例+2026-12-03.pdf')
        self.assertEqual(items['text']['archive_path'], '文本/王示例+2026-12-08.txt')
        inventory = self.last_job['result']['inventory']
        self.assertEqual((inventory['archives'], inventory['files'], inventory['filed']), (1, 3, 3))

    def test_zip_member_checksum_failure_is_visible_at_batch_level(self):
        handle = io.BytesIO()
        payload = b'a uniquely identifiable bad member'
        with zipfile.ZipFile(handle, 'w', compression=zipfile.ZIP_STORED) as package:
            package.writestr('good.txt', b'good')
            package.writestr('bad.txt', payload)
        corrupt = handle.getvalue().replace(payload, b'!' + payload[1:])
        records = self.upload([('partial.zip', corrupt)], patient_name='王示例', material_date='2026-12-08')
        self.assertEqual(len(records), 1)
        self.assertEqual(self.last_job['status'], 'needs_review')
        inventory = self.last_job['result']['inventory']
        self.assertEqual(inventory['unreadable'], 1)
        self.assertTrue(inventory['issues'][0]['path'].endswith('/bad.txt'))
        self.assertEqual(inventory['issues'][0]['reason'], 'member_read_failed')

    def test_older_treatment_folders_do_not_create_name_conflicts(self):
        handle = io.BytesIO()
        with zipfile.ZipFile(handle, 'w') as package:
            package.writestr('示例丙治疗前_2026-12-05/报告.txt', 'hello')
        [doc] = self.upload([('batch.zip', handle.getvalue())])
        self.assertEqual(doc['archive_path'], '文本/示例丙+2026-12-05.txt')

    def test_mineru_records_located_document_name_and_date(self):
        def emulate_mineru(store, file_id, engine):
            text = 'Patient Name: Demo Person\nStudy Date: 2026-12-03'
            import json
            payload = {'markdown': text, 'content_list': [{'type':'text','page_idx':0,'text':text}]}
            if engine == 'fdi':
                payload['tooth_notation'] = {'schema_version':1, 'pages_checked':[1], 'detections':[]}
            return save_parse(store,file_id,engine,json.dumps(payload).encode())
        with patch('casebook.filing.parse_document', side_effect=emulate_mineru) as parsed:
            [doc] = self.upload([('document_without_name.pdf', sample_pdf())])
        self.assertEqual(parsed.call_count, 1)
        self.assertEqual(doc['archive_path'], 'PDF文档/Demo Person+2026-12-03.pdf')
        self.assertIn('Study Date', self.client.get(f"/api/materials/{doc['entry_id']}/parsed-text").text)
        self.assertEqual(doc['evidence']['name'], 'document')

    def test_structured_patient_and_visit_fields_supply_filename(self):
        raw = b'{"basic":{"patient_name":"Sample Person","visit_date":"2026-12-03"},"clinical":{"value":12}}'
        [item] = self.upload([('unlabeled.json', raw)])
        self.assertEqual(item['archive_path'], '结构化数据/Sample Person+2026-12-03.json')
        self.assertEqual(item['evidence']['date'], 'document')

    def test_background_intake_does_not_replace_manual_confirmation(self):
        from casebook.filing import complete_material, from_evidence
        from casebook.store import Store

        store = Store(self.master)

        def confirm_before_automatic_write(row, *evidence):
            complete_material(store, row['entry_id'], '人工确认姓名', '2026-12-04')
            return from_evidence(row, *evidence)

        with patch('casebook.filing.from_evidence', side_effect=confirm_before_automatic_write):
            [item] = self.upload([('unlabeled.txt', b'Example')], patient_name='批次姓名', material_date='2026-12-03')
        self.assertEqual(item['archive_path'], '文本/人工确认姓名+2026-12-04.txt')

    def test_duplicate_does_not_duplicate_alias_or_modify_prior_bytes(self):
        items = self.upload([('a.txt',b'One'), ('b.txt',b'One')], patient_name='示例丁', material_date='2026-12-03')
        self.assertEqual(items[0]['archive_path'], items[1]['archive_path'])
        folder = self.master / FOLDER / '文本'
        self.assertEqual(len(list(folder.iterdir())),1)
        self.assertEqual((folder / '示例丁+2026-12-03.txt').read_bytes(),b'One')


class IdentityTests(unittest.TestCase):
    def test_explicit_labels_and_calendar_dates(self):
        self.assertEqual(material_day('20261203'), '2026-12-03')
        self.assertIsNone(material_day('2026-02-30'))
        self.assertEqual(filename_fields('来源/李示例+2026-03-05_002.jpg'), ('李示例','2026-03-05'))
        self.assertEqual(document_fields(['姓名：李示例 性别：女', '检查日期 2026年3月5日', '出生日期 1995年5月2日']),
                         ({'李示例'}, {'2026-03-05'}))
        self.assertEqual(document_fields(['日期：2026-12-08', '患者：王示例 性别：男', '出生日期：1995-12-08']),
                         ({'王示例'}, {'2026-12-08'}))
        self.assertEqual(document_fields(['打印日期：2026-12-08', '日期：199512081234']), (set(), set()))
        self.assertEqual(filename_fields('目录/王示例-前 头正+2026-12-08.jpg'), ('王示例', '2026-12-08'))
        self.assertEqual(filename_fields('李示例+2026-12-04/王示例-前 头正.jpg'), ('王示例', None))


if __name__ == '__main__':
    unittest.main()
