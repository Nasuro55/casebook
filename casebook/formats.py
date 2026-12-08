"""Read local object headers. Clinical values stay in the original or a cited source field."""

import json
import math
import re
import struct
import warnings
import zipfile
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import pydicom
import pypdfium2 as pdfium
import ijson
from PIL import Image

from .archives import archive_reader
from .documents import PDF_LOCK, classify_pdf
from .patient_binding import dicom_patient_hint


@dataclass
class Format:
    modality: str
    name: str
    state: str = 'identified'
    metadata: dict = field(default_factory=dict)
    issue: str | None = None
    dicom: tuple | None = None
    fields: list = field(default_factory=list)
    patient_hint: tuple[str, str] | None = None


DICOM_TAGS = (
    'StudyInstanceUID', 'SeriesInstanceUID', 'SOPInstanceUID', 'SOPClassUID', 'Modality',
    'InstanceNumber', 'Rows', 'Columns', 'NumberOfFrames', 'ImagePositionPatient',
    'ImageOrientationPatient', 'PixelSpacing', 'SliceThickness', 'FrameOfReferenceUID',
    'StudyDate', 'SpacingBetweenSlices',
)
GEOMETRY = {'ImagePositionPatient': 3, 'ImageOrientationPatient': 6, 'PixelSpacing': 2}
LEGACY_KINDS = {'dicom', 'model', 'image', 'pdf'}
JSON_LIMIT = 16 * 1024**2
TEXT_LIMIT = 16 * 1024**2


def decode_text(sample):
    if sample.startswith((b'\xff\xfe', b'\xfe\xff')):
        return 'utf-16', sample.decode('utf-16')
    try:
        return 'utf-8-sig', sample.decode('utf-8-sig')
    except UnicodeDecodeError:
        return 'gb18030', sample.decode('gb18030')


def inspect_text(path, size, suffix):
    labeled = suffix in ('.md', '.txt', '.csv', '.tsv', '.mtl', '.inf', '.index')
    if size > TEXT_LIMIT or (not size and not labeled):
        return None
    with path.open('rb') as stream:
        sample = stream.read(TEXT_LIMIT + 1)
    if len(sample) > TEXT_LIMIT:
        return None
    try:
        encoding, content = decode_text(sample)
    except UnicodeDecodeError:
        return None
    if ((not labeled and (len(content.strip()) < 4 or not any(char.isalnum() for char in content)))
            or any(not char.isprintable() and char not in '\r\n\t' for char in content)):
        return None
    kind = suffix[1:] if labeled else 'txt'
    modality = 'support' if kind in ('mtl', 'inf', 'index') else 'structured' if kind in ('csv', 'tsv') else 'text'
    return Format(modality, kind, 'structure_read', {'encoding': encoding})


def read_dicom(path, preamble):
    invalid = Format('dicom', 'dicom', 'needs_review', issue='invalid_dicom_header')
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', UserWarning)
            ds = pydicom.dcmread(path, stop_before_pixels=True,
                                 specific_tags=(*DICOM_TAGS, 'PatientName', 'PatientID', 'IssuerOfPatientID'),
                                 defer_size='128 KB', force=not preamble)
        ids = tuple(str(ds.get(k, '')) for k in DICOM_TAGS[:4])
        if not all(re.fullmatch(r'[0-9]+(?:\.[0-9]+)+', uid) and len(uid) <= 64 for uid in ids):
            return invalid if preamble else None
        modality = str(ds.get('Modality', '')).strip()
        issue = None
        if not re.fullmatch(r'[A-Z0-9_ ]{1,16}', modality):
            modality = 'UNKNOWN'
            issue = 'dicom_modality_unresolved'
        geometry = {}
        for key, expected in GEOMETRY.items():
            if key in ds:
                values = [float(v) for v in ds[key].value]
                if len(values) == expected and all(math.isfinite(v) for v in values):
                    geometry[key] = values
                else:
                    issue = 'invalid_geometry'
        for key in ('SliceThickness', 'SpacingBetweenSlices'):
            if ds.get(key) not in ('', None):
                value = float(ds.get(key))
                if math.isfinite(value):
                    geometry[key] = value
        if 'FrameOfReferenceUID' in ds:
            geometry['FrameOfReferenceUID'] = str(ds.FrameOfReferenceUID)
        if re.fullmatch(r'\d{8}', str(ds.get('StudyDate', ''))):
            geometry['StudyDate'] = str(ds.StudyDate)
        numbers = tuple(int(ds[k].value) if ds.get(k) not in ('', None) else None
                        for k in ('InstanceNumber', 'Rows', 'Columns', 'NumberOfFrames'))
        instance, rows, cols, frames = numbers
        return Format('dicom', 'dicom', 'header_read',
                      {'modality': modality, 'rows': rows, 'columns': cols, 'frames': frames or 1},
                      issue, (*ids, modality, instance, rows, cols, frames or 1, geometry),
                      patient_hint=dicom_patient_hint(ds, ids[0]))
    except (OSError, EOFError, ValueError, TypeError, struct.error, OverflowError,
            NotImplementedError, KeyError):
        return invalid if preamble else None


class NonfiniteNumber(ValueError):
    pass


def read_json(path, size, case_export=False):
    if size > JSON_LIMIT:
        try:
            with path.open('rb') as stream:
                if stream.read(3) != b'\xef\xbb\xbf':
                    stream.seek(0)
                events = ijson.basic_parse(stream)
                first, _ = next(events)
                deque(events, maxlen=0)
            root = {'start_array': 'list', 'start_map': 'dict'}.get(first, first)
            return Format('structured', 'json', 'structure_read', {'root': root, 'validation': 'streamed'},
                          'large_case_fields_pending' if case_export else None)
        except (ijson.JSONError, StopIteration, UnicodeError, ValueError, OverflowError):
            return Format('structured', 'json', 'needs_review', issue='invalid_json')
    try:
        with path.open('rb') as stream:
            document = json.load(stream, parse_constant=reject_number, parse_float=finite_number)
    except NonfiniteNumber:
        return Format('structured', 'json', 'needs_review', issue='nonfinite_json_number')
    except (ValueError, UnicodeError, RecursionError):
        return Format('structured', 'json', 'needs_review', issue='invalid_json')
    result = Format('structured', 'json', 'structure_read', {'root': type(document).__name__})
    if (isinstance(document, dict) and isinstance(document.get('basic'), dict)
            and any(isinstance(document.get(s), dict) for s in ('clinical','history','treatment'))):
        result.metadata['case_export_shape'] = True
        for section in ('clinical', 'history', 'treatment'):
            values = document.get(section)
            if not isinstance(values, dict):
                continue
            for key, value in values.items():
                if value is None or value in ('', [], {}):
                    continue
                pointer = '/' + section + '/' + key.replace('~', '~0').replace('/', '~1')
                result.fields.append((pointer, section, key, value))
    return result


def reject_number(_):
    raise NonfiniteNumber('JSON 包含非有限数值')


def finite_number(text):
    value = float(text)
    if not math.isfinite(value):
        raise NonfiniteNumber('JSON 包含非有限数值')
    return value


def inspect_object(path: Path, name: str, size: int) -> Format:
    suffix = Path(name).suffix.casefold()
    with path.open('rb') as stream:
        head = stream.read(16 * 1024)
    if suffix == '.downloading':
        return Format('other', 'partial_download', 'preserved', issue='incomplete_download')
    if head.startswith(b'MZ'):
        return Format('support', 'windows_executable')
    if head.startswith(b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'):
        return Format('office', 'ole', 'preserved')
    preamble = head[128:132] == b'DICM'
    if preamble or suffix in ('.dcm', '.dicom') or head[:2] in (b'\x02\x00', b'\x08\x00', b'\x00\x08'):
        result = read_dicom(path, preamble)
        if result is not None:
            return result
    if head.startswith(b'%PDF-'):
        try:
            with PDF_LOCK, pdfium.PdfDocument(path) as pdf:
                pages = len(pdf)
            doc_type, reason = classify_pdf(path)
            return Format('pdf', 'pdf', 'header_read', {'pages': pages, 'document_type': doc_type,
                          'classification_reason': reason}, 'invalid_pdf' if doc_type == 'unreadable' else None)
        except (pdfium.PdfiumError, ValueError, IndexError):
            return Format('pdf', 'pdf', 'needs_review', issue='invalid_pdf')
    if head.startswith((b'PK\x03\x04', b'PK\x05\x06', b'PK\x07\x08')):
        try:
            # zipfile eagerly allocates one ZipInfo per central-directory entry.
            # Its own end-record reader also handles ZIP64 before that allocation.
            with path.open('rb') as stream:
                end = zipfile._EndRecData(stream)
            if not end:
                return Format('archive', 'zip', 'needs_review', issue='damaged_archive')
            if end[zipfile._ECD_ENTRIES_TOTAL] > 250_000 or end[zipfile._ECD_SIZE] > 64 * 1024**2:
                return Format('archive', 'zip', 'preserved', issue='archive_directory_limit')
            with zipfile.ZipFile(path) as archive:
                parts = set(archive.namelist())
                if '[Content_Types].xml' in parts:
                    for part, fmt in (('word/document.xml', 'docx'), ('xl/workbook.xml', 'xlsx'),
                                      ('ppt/presentation.xml', 'pptx')):
                        if part in parts:
                            return Format('office', fmt, 'structure_read', {'package_parts': len(parts)})
        except (zipfile.BadZipFile, ValueError, UnicodeError):
            return Format('archive', 'zip', 'needs_review', issue='damaged_archive')
        return Format('archive', 'zip')
    if head[257:262] == b'ustar' or head.startswith((b'\x1f\x8b', b'BZh', b'\xfd7zXZ\x00')):
        return Format('archive', 'tar')
    for signature, fmt in ((b"7z\xbc\xaf\x27\x1c", '7z'), (b'Rar!\x1a\x07', 'rar')):
        if head.startswith(signature):
            return Format('archive', fmt) if archive_reader() else Format(
                'archive', fmt, 'preserved', issue='archive_adapter_needed')
    if head.startswith(b'\x00\x00\x01\x00'):
        return Format('support', 'ico')
    if (head.startswith((b'\xff\xd8\xff', b'\x89PNG\r\n\x1a\n', b'GIF8', b'II*\0', b'MM\0*', b'BM'))
            or head[:4] == b'RIFF' and head[8:12] == b'WEBP'):
        try:
            with Image.open(path) as im:
                return Format('image', im.format.lower(), 'header_read',
                              {'width': im.width, 'height': im.height, 'mode': im.mode})
        except (OSError, ValueError, Image.DecompressionBombError):
            return Format('image', 'image', 'needs_review', issue='invalid_image_header')
    if size >= 84 and len(head) >= 84:
        triangles = struct.unpack_from('<I', head, 80)[0]
        if triangles and 84 + 50 * triangles == size:
            return Format('model', 'stl_binary', 'header_read', {'triangles': triangles})
    if head.lstrip().lower().startswith(b'solid') and b'facet normal' in head.lower():
        return Format('model', 'stl_ascii')
    if head.startswith(b'ply') and b'format ' in head[:128]:
        return Format('model', 'ply')
    if b'FIELDS ' in head[:512] and (b'PCD' in head[:128] or b'POINTS ' in head[:512]):
        return Format('model', 'pcd')
    if re.search(rb'(?m)^\s*v\s+[+-]?[\d.]', head) or (
            suffix == '.obj' and re.search(rb'(?m)^(mtllib|usemtl|vn|vt) ', head)):
        return Format('model', 'obj')
    looks_json = head.lstrip(b'\xef\xbb\xbf \r\n\t')[:1] in (b'{', b'[')
    if looks_json and suffix != '.inf':
        return read_json(path, size, Path(name).name.casefold() == 'patient_clean.json')
    if text := inspect_text(path, size, suffix):
        return text
    if suffix in ('.zip', '.rar', '.7z', '.tar', '.tgz', '.tbz', '.tbz2', '.txz'):
        return Format('archive', suffix[1:], 'needs_review', issue='damaged_archive')
    return Format('other', 'unknown', 'preserved', issue='unrecognized_format')
