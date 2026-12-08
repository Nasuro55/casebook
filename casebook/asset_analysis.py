"""Persist format-specific inspection results against their immutable source bytes."""

import csv
import json
import logging
import struct
import zipfile

import ijson
import numpy as np
import pypdfium2
from lxml import etree
from PIL import Image, ImageOps

from .document_analysis import Blocks, office_content, pdf_content, text_content
from .model_quality import model_report
from .store import json_text


VERSIONS = {'json': 2, 'stl_binary': 2}
OFFICE = {'docx', 'xlsx', 'pptx'}
TEXT = {'csv', 'tsv', 'json', 'txt', 'md'}
MODEL = {'stl_binary', 'stl_ascii', 'obj', 'ply', 'pcd'}
PHOTO = {'jpeg', 'png', 'mpo', 'gif', 'tiff', 'bmp', 'webp'}
FORMATS = OFFICE | TEXT | MODEL | PHOTO | {'pdf'}


def photo_report(path):
    with Image.open(path) as image:
        if image.width * image.height > 40_000_000:
            return {'width': image.width, 'height': image.height, 'issues': ['image_size_limit']}
        image.load()
        oriented = ImageOps.exif_transpose(image)
        width, height = oriented.size
        frames = getattr(image, 'n_frames', 1)
        preview = oriented.convert('L')
        preview.thumbnail((512, 512))
        values = np.asarray(preview, dtype=np.float32)
        low = float((values < 5).mean())
        high = float((values > 250).mean())
        contrast = float(np.percentile(values, 95) - np.percentile(values, 5))
        laplace = (values[:-2, 1:-1] + values[2:, 1:-1] + values[1:-1, :-2] + values[1:-1, 2:]
                   - 4 * values[1:-1, 1:-1])
        issues = []
        if min(width, height) < 256:
            issues.append('low_resolution')
        if contrast < 15:
            issues.append('low_contrast')
        if low >= 0.8 or high >= 0.8:
            issues.append('large_clipped_area')
        if frames > 1:
            issues.append('first_image_frame_only')
        return {'width': width, 'height': height, 'mode': image.mode, 'frames': frames,
                'dark_fraction': round(low, 4), 'bright_fraction': round(high, 4),
                'contrast_5_to_95': round(contrast, 2),
                'laplacian_variance': round(float(laplace.var()), 2) if laplace.size else None,
                'issues': issues}


def view_hint(relative_path):
    labels = {'左颊': '左颊', '右颊': '右颊', '正面': '正面', '侧位': '侧位',
              '上颌': '上颌', '下颌': '下颌', '左侧': '左侧', '右侧': '右侧'}
    filename = relative_path.rsplit('/', 1)[-1]
    matches = [value for word, value in labels.items() if word in filename]
    return {'label': matches[0], 'basis': 'filename'} if len(matches) == 1 else None


def get_report(store, sha256, format_name, *, offset=0, limit=50, full=False):
    if not sha256 or format_name not in FORMATS or not store.supports_analysis:
        return None
    with store.connect() as db:
        row = db.execute("""SELECT version,status,report_json,updated_at FROM asset_analysis
            WHERE sha256=? AND format=?""", (sha256, format_name)).fetchone()
    if not row:
        return None
    report = json.loads(row['report_json'])
    records = report.pop('records')
    next_offset = offset + limit if offset + limit < len(records) and not full else None
    return {'status': row['status'], 'version': row['version'], 'updated_at': row['updated_at'],
            **report, 'record_count': len(records), 'records': records if full else records[offset:offset + limit],
            'next_offset': next_offset}


def analyse(store, sha256, format_name, *, force=False):
    if format_name not in FORMATS:
        raise ValueError('此格式的原件已保留，暂无独立解析器')
    cached = get_report(store, sha256, format_name, limit=0)
    version = VERSIONS.get(format_name, 1)
    if cached and cached['version'] >= version and not force and cached['status'] != 'failed':
        return cached['status']
    path = store.object_path(sha256)
    blocks = Blocks()
    try:
        if format_name in OFFICE:
            report = office_content(path, format_name, blocks)
        elif format_name in TEXT:
            report = text_content(path, format_name, blocks)
        elif format_name == 'pdf':
            report = pdf_content(path, blocks)
        elif format_name in MODEL:
            report = model_report(path, format_name)
        else:
            report = photo_report(path)
        for issue in report.pop('issues', []):
            blocks.flag(issue)
        status = 'needs_review' if blocks.issues else 'complete'
    except (OSError, ValueError, TypeError, IndexError, KeyError, EOFError, OverflowError, RecursionError,
            StopIteration, struct.error, csv.Error, zipfile.BadZipFile, etree.XMLSyntaxError, ijson.JSONError,
            Image.DecompressionBombError, pypdfium2.PdfiumError) as error:
        logging.info('Asset analysis failed for %s %s (%s)', sha256[:12], format_name, type(error).__name__)
        report = {'error_type': type(error).__name__}
        if type(error) is ValueError and str(error).isascii() is False and len(str(error)) < 80:
            report['error_detail'] = str(error)
        blocks.flag('parse_failed')
        status = 'failed'
    result = json_text({'properties': report, 'issues': blocks.issues, 'records': blocks.records})
    with store.connect(write=True) as db:
        db.execute("""INSERT INTO asset_analysis(sha256,format,version,status,report_json) VALUES(?,?,?,?,?)
            ON CONFLICT(sha256,format) DO UPDATE SET version=excluded.version,status=excluded.status,
            report_json=excluded.report_json,updated_at=CURRENT_TIMESTAMP""",
            (sha256, format_name, version, status, result))
    return status


def batch_objects(store, batch_id):
    args = sorted(FORMATS)
    kinds = ','.join('?' for _ in args)
    with store.connect() as db:
        return [tuple(row) for row in db.execute(f"""SELECT DISTINCT sha256,format FROM current_manifest
            WHERE sha256 IS NOT NULL AND format IN ({kinds}) AND (? IS NULL OR batch_id=?)
            ORDER BY format,sha256""", (*args, batch_id, batch_id))]


def analyse_batch(store, batch_id, progress=None):
    objects = batch_objects(store, batch_id)
    counts = dict.fromkeys(('complete', 'needs_review', 'failed'), 0)
    for index, (sha, kind) in enumerate(objects, 1):
        counts[analyse(store, sha, kind)] += 1
        if progress and (index == len(objects) or index % 20 == 0):
            progress(index, len(objects))
    return {'objects': len(objects), **counts}
