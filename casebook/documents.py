import io
import json
from threading import RLock

import pypdfium2 as pdfium

from .quality import assess
from .store import json_text


PDF_LOCK = RLock()


def pdf_page_image(path, page_number, dimension):
    with PDF_LOCK, pdfium.PdfDocument(path) as pdf:
        if not 1 <= page_number <= len(pdf):
            raise ValueError('PDF 页码超出范围')
        page = pdf[page_number - 1]
        try:
            scale = min(1.8, dimension / max(page.get_size()))
            bitmap = page.render(scale=scale, may_draw_forms=False)
            try:
                return bitmap.to_pil().convert('RGB')
            finally:
                bitmap.close()
        finally:
            page.close()


def page_png(path, page_number):
    try:
        image = pdf_page_image(path, page_number, 1400)
    except pdfium.PdfiumError as error:
        raise ValueError('PDF 页面无法渲染') from error
    with image, io.BytesIO() as content:
        image.save(content, 'PNG')
        return content.getvalue()


def classify_pdf(path):
    try:
        with PDF_LOCK, pdfium.PdfDocument(path) as pdf:
            page = pdf[0]
            try:
                text_page = page.get_textpage()
                try:
                    heading = text_page.get_text_range()[:400].casefold()
                finally:
                    text_page.close()
            finally:
                page.close()
    except (pdfium.PdfiumError, ValueError, IndexError):
        return 'unreadable', 'PDF 无法打开或没有页面'
    if '软件使用说明' in heading or 'dental imaging software manual' in heading:
        return 'software_manual', '首页原生文字含影像软件说明书标题'
    if any(term in heading for term in ('门(急)诊病历', '门（急）诊病历', '主诉', '现病史')):
        return 'case_record', '首页原生文字含病例正文标识'
    return 'unclassified', '扫描件或标题不足，待 OCR 或人工确认类型'


def refresh(store):
    """Reassess existing snapshots without rerunning OCR or changing clinical facts."""
    with store.connect() as db:
        files = list(db.execute("SELECT file_id, sha256, classification_reason FROM files WHERE kind='pdf'"))
        parses = list(db.execute('SELECT * FROM parses'))
    classifications = {}
    updates = []
    for file in files:
        if file['classification_reason'].startswith('manual:'):
            continue
        digest = file['sha256']
        if digest not in classifications:
            classifications[digest] = classify_pdf(store.object_path(digest))
        updates.append((*classifications[digest], file['file_id']))
    qualities = []
    for parse in parses:
        try:
            quality = assess(json.loads(parse['blocks_json']), parse['markdown'],
                             json.loads(parse['fdi_json']) if parse['fdi_json'] else None,
                             parse['page_count'], parse['engine'])
        except (ValueError, TypeError, KeyError):
            quality = {'status': 'needs_review', 'warnings': ['历史解析结构无效，请重新解析']}
        qualities.append((quality['status'], json_text(quality), parse['parse_id']))
    with store.connect(write=True) as db:
        db.executemany('UPDATE files SET document_type=?, classification_reason=? WHERE file_id=?', updates)
        db.executemany('UPDATE parses SET quality_status=?, quality_json=? WHERE parse_id=?', qualities)
    return store.stats()
