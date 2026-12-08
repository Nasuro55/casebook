"""Extract citable blocks from PDF, OOXML and supported tabular files."""

import csv
import json
import posixpath
import re
import zipfile
from pathlib import PurePosixPath

import ijson
import pypdfium2 as pdfium
from lxml import etree

from .documents import PDF_LOCK
from .formats import decode_text, finite_number, reject_number


MAX_PART = 16 * 1024**2
MAX_RECORDS = 20_000
MAX_TEXT = 2_000_000
MAX_PDF_PAGES = 400
UNIT = r'(?:mg/dL|mmol/L|mL|mg|kg|mm|cm|μm|µm|mGy|HU|毫米|厘米|度|%|°)'
MEASUREMENT = re.compile(rf'^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*({UNIT})\s*$', re.IGNORECASE)
HEADER_UNIT = re.compile(rf'[(（\[]\s*({UNIT})\s*[)）\]]$', re.IGNORECASE)


class Blocks:
    def __init__(self):
        self.records, self.issues = [], []
        self.chars = 0

    def flag(self, code):
        if code not in self.issues:
            self.issues.append(code)

    def add(self, kind, ref, text=None, **extra):
        text = text.strip() if text else ''
        remaining = MAX_TEXT - self.chars - len(ref)
        if len(self.records) == MAX_RECORDS or remaining <= 0:
            self.flag('content_limit')
            return False
        if len(text) > remaining:
            self.flag('content_limit')
            text = text[:remaining]
        self.chars += len(text) + len(ref)
        result = {'kind': kind, 'ref': ref, **extra}
        if text:
            result['text'] = text
        self.records.append(result)
        return True

    def cell(self, ref, value, *, unit=None, **extra):
        text = '' if value is None else str(value)
        match = MEASUREMENT.fullmatch(text)
        if match:
            extra.update(number=match[1], unit=match[2])
        elif unit and re.fullmatch(r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)', text):
            extra.update(number=text, unit=unit)
        return self.add('cell', ref, text, **extra)


def pdf_content(path, blocks):
    pages = []
    with PDF_LOCK, pdfium.PdfDocument(path) as pdf:
        total = len(pdf)
        if total > MAX_PDF_PAGES:
            blocks.flag('pdf_page_limit')
        for index in range(min(total, MAX_PDF_PAGES)):
            page = pdf[index]
            try:
                textpage = page.get_textpage()
                try:
                    text = textpage.get_text_bounded()
                    if text.strip():
                        char_count = textpage.count_chars()
                        for offset in range(0, char_count, 1200):
                            length = min(1200, char_count - offset)
                            part = textpage.get_text_range(offset, length).strip()
                            if not part:
                                continue
                            box = None
                            count = textpage.count_rects(offset, length)
                            if count:
                                rects = [textpage.get_rect(i) for i in range(count)]
                                box = [round(v, 3) for v in (min(r[0] for r in rects), min(r[1] for r in rects),
                                                             max(r[2] for r in rects), max(r[3] for r in rects))]
                            if not blocks.add('text', f'PDF 第 {index + 1} 页 · 字符 {offset + 1}', part,
                                              page=index + 1, bbox=box, char_offset=offset):
                                break
                    else:
                        blocks.flag('ocr_needed')
                finally:
                    textpage.close()
                images = 0
                for obj in page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_IMAGE], max_depth=2):
                    images += 1
                    try:
                        bounds = [round(x, 3) for x in obj.get_bounds()]
                    except pdfium.PdfiumError:
                        bounds = None
                    if not blocks.add('image', f'PDF 第 {index + 1} 页 · 图片 {images}', page=index + 1,
                                      bbox=bounds):
                        break
                pages.append({'page': index + 1, 'width_pt': round(page.get_width(), 3),
                              'height_pt': round(page.get_height(), 3),
                              'native_characters': len(text.strip()), 'image_objects': images})
            finally:
                page.close()
    return {'pages': total, 'page_details': pages, 'parser': 'PDFium'}


def read_xml(package, part):
    item = package.getinfo(part)
    if item.file_size > MAX_PART:
        raise ValueError('Office XML 部件超出解析上限')
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, remove_comments=True)
    with package.open(item) as source:
        root = etree.fromstring(source.read(MAX_PART + 1), parser)
    if root.getroottree().docinfo.doctype:
        raise ValueError('Office XML 包含文档类型定义')
    return root


def local_name(node):
    return etree.QName(node).localname


def values(node):
    return ''.join(part.text or '' for part in node.iter('{*}t'))


def relationship_id(node):
    return next((value for key, value in node.attrib.items() if key.endswith('}id')), None)


def relationships(package, part):
    directory, name = posixpath.split(part)
    rels = posixpath.join(directory, '_rels', name + '.rels')
    if rels not in package.NameToInfo:
        return {}
    links = {}
    for item in read_xml(package, rels):
        target = item.get('Target')
        key = item.get('Id')
        if not target or not key or item.get('TargetMode') == 'External':
            continue
        target = (posixpath.normpath(target.lstrip('/')) if target.startswith('/') else
                  posixpath.normpath(posixpath.join(directory, target)))
        if target in package.NameToInfo:
            links[key] = (target, item.get('Type', '').rsplit('/', 1)[-1])
    return links


def embedded_images(package, root, part, ref, blocks):
    links = relationships(package, part)
    images = 0
    for node in root.iter('{*}blip'):
        identifier = next((value for key, value in node.attrib.items() if key.endswith('}embed')), None)
        if identifier in links and links[identifier][1] == 'image':
            images += 1
            blocks.add('image', f'{ref} · 图片 {images}', part=links[identifier][0])
    return images


def table_rows(table, label, blocks, row_tag, cell_tag):
    for r, row in enumerate(table.findall('{*}' + row_tag), 1):
        for c, cell in enumerate(row.findall('{*}' + cell_tag), 1):
            text = values(cell)
            if text.strip():
                blocks.cell(f'{label} · 第 {r} 行第 {c} 列', text, row=r, column=c)


def word(package, blocks):
    part = 'word/document.xml'
    root = read_xml(package, part)
    body = root.find('{*}body')
    if body is None:
        raise ValueError('DOCX 缺少正文')
    tables, paragraphs = 0, 0
    for node in body:
        kind = local_name(node)
        if kind == 'p':
            paragraphs += 1
            if text := values(node).strip():
                blocks.add('text', f'正文段落 {paragraphs}', text, part=part)
        elif kind == 'tbl':
            tables += 1
            table_rows(node, f'正文表格 {tables}', blocks, 'tr', 'tc')
    other_parts = [name for name in package.namelist() if re.fullmatch(
        r'word/(?:header\d+|footer\d+|footnotes|endnotes|comments)\.xml', name)]
    for other in other_parts[:200]:
        subroot = read_xml(package, other)
        for index, paragraph in enumerate(subroot.iter('{*}p'), 1):
            if text := values(paragraph).strip():
                blocks.add('text', f'{PurePosixPath(other).stem} · 段落 {index}', text, part=other)
    if len(other_parts) > 200:
        blocks.flag('office_part_limit')
    images = embedded_images(package, root, part, 'DOCX 正文', blocks)
    return {'paragraphs': paragraphs, 'tables': tables, 'image_references': images,
            'location_basis': '正文段落和表格位置'}


def powerpoint(package, blocks):
    part = 'ppt/presentation.xml'
    root = read_xml(package, part)
    links = relationships(package, part)
    container = root.find('{*}sldIdLst')
    slides = list(container) if container is not None else []
    if len(slides) > 1000:
        blocks.flag('office_part_limit')
    images, tables = 0, 0
    for index, node in enumerate(slides[:1000], 1):
        if relationship_id(node) not in links:
            blocks.flag('missing_office_part')
            continue
        slide_part, _ = links[relationship_id(node)]
        slide = read_xml(package, slide_part)
        ref = f'幻灯片 {index}'
        for number, paragraph in enumerate(slide.iter('{*}p'), 1):
            if text := values(paragraph).strip():
                blocks.add('text', f'{ref} · 段落 {number}', text, page=index, part=slide_part)
        for number, table in enumerate(slide.iter('{*}tbl'), 1):
            tables += 1
            table_rows(table, f'{ref} · 表格 {number}', blocks, 'tr', 'tc')
        images += embedded_images(package, slide, slide_part, ref, blocks)
    return {'slides': len(slides), 'tables': tables, 'image_references': images}


def workbook(package, blocks):
    part = 'xl/workbook.xml'
    root = read_xml(package, part)
    links = relationships(package, part)
    strings = next((target for target, kind in links.values() if kind == 'sharedStrings'), None)
    shared = [values(node) for node in read_xml(package, strings)] if strings else []
    sheets = []
    for sheet in root.iter('{*}sheet'):
        if len(sheets) >= 1000:
            blocks.flag('office_part_limit')
            break
        if relationship_id(sheet) not in links:
            blocks.flag('missing_office_part')
            continue
        target, kind = links[relationship_id(sheet)]
        name = sheet.get('name') or f'工作表 {len(sheets) + 1}'
        if kind != 'worksheet':
            blocks.flag('non_tabular_office_part')
            continue
        nodes = read_xml(package, target)
        rows = cells = 0
        units = {}
        for row in nodes.iter('{*}row'):
            rows += 1
            for cell in row.findall('{*}c'):
                address = cell.get('r') or f'行 {rows} · 单元格 {cells + 1}'
                cell_type = cell.get('t', 'n')
                content = cell.findtext('{*}v')
                formula_node = cell.find('{*}f')
                formula = (formula_node.text or '') if formula_node is not None else None
                if cell_type == 's':
                    index = int(content)
                    if index < 0 or index >= len(shared):
                        raise ValueError('XLSX 共享字符串索引无效')
                    content = shared[index]
                elif cell_type == 'inlineStr':
                    content = values(cell)
                if content is None and formula is None:
                    continue
                cells += 1
                col = re.match('[A-Z]+', address)
                key = col[0] if col else address
                if rows == 1 and content and (match := HEADER_UNIT.search(content.strip())):
                    units[key] = match[1]
                if formula is not None and content is None:
                    blocks.flag('formula_without_cached_value')
                blocks.cell(f'{name}!{address}', content, unit=units.get(key), sheet=name, address=address,
                            formula=formula, value_type=cell_type, part=target)
        sheets.append({'name': name, 'rows': rows, 'nonempty_cells': cells})
    return {'sheets': sheets}


def office_content(path, format_name, blocks):
    with zipfile.ZipFile(path) as package:
        if len(package.NameToInfo) != len(package.infolist()):
            raise ValueError('Office 包含重复的部件路径')
        reader = {'docx': word, 'pptx': powerpoint, 'xlsx': workbook}[format_name]
        return {'parser': 'OOXML', **reader(package, blocks)}


def text_encoding(path):
    with path.open('rb') as source:
        sample = source.read(MAX_PART + 1)
    if len(sample) > MAX_PART:
        raise ValueError('文本文件超出 16 MiB 解析上限')
    return decode_text(sample)[0]


def delimited(path, delimiter, blocks):
    rows = columns = 0
    units = {}
    encoding = text_encoding(path)
    with path.open(encoding=encoding, newline='') as source:
        reader = csv.reader(source, delimiter=delimiter, strict=True)
        expected_columns = None
        for row in reader:
            rows += 1
            if not row:
                continue
            if expected_columns is None:
                expected_columns = len(row)
            if len(row) != expected_columns:
                blocks.flag('uneven_row_width')
            columns = max(columns, len(row))
            for column, value in enumerate(row, 1):
                if rows == 1 and (match := HEADER_UNIT.search(value.strip())):
                    units[column] = match[1]
                if value and not blocks.cell(f'第 {rows} 行第 {column} 列', value, unit=units.get(column),
                                             row=rows, column=column, line_end=reader.line_num):
                    break
    return {'rows': rows, 'max_columns': columns, 'encoding': encoding}


def json_fields(value, blocks, pointer='', depth=0):
    if depth > 80:
        blocks.flag('json_depth_limit')
        return
    if isinstance(value, dict):
        for key, item in value.items():
            json_fields(item, blocks, pointer + '/' + key.replace('~', '~0').replace('/', '~1'), depth + 1)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            json_fields(item, blocks, f'{pointer}/{index}', depth + 1)
    else:
        blocks.add('value', pointer or '/', str(value) if value is not None else None,
                   value_type=type(value).__name__)


def stream_json(path, blocks):
    root = None
    stack = []
    with path.open('rb') as source:
        if source.read(3) != b'\xef\xbb\xbf':
            source.seek(0)
        for event, value in ijson.basic_parse(source):
            if event in ('end_array', 'end_map'):
                stack.pop()
                continue
            if event == 'map_key':
                stack[-1][2] = value.replace('~', '~0').replace('/', '~1')
                continue
            if stack:
                parent, base, path_part = stack[-1]
                if parent == 'array':
                    stack[-1][2] += 1
                pointer = f'{base}/{path_part}' if base is not None else None
                if pointer and len(pointer) > 4096:
                    blocks.flag('json_pointer_limit')
                    pointer = None
            else:
                root, pointer = event.removeprefix('start_'), ''
            if event in ('start_map', 'start_array'):
                node = event.removeprefix('start_')
                if len(stack) >= 80:
                    pointer = None
                    blocks.flag('json_depth_limit')
                stack.append([node, pointer, 0 if node == 'array' else None])
            elif pointer is not None:
                if not blocks.add('value', pointer or '/', None if value is None else str(value), value_type=event):
                    return {'root_type': root, 'encoding': 'UTF-8', 'reader': 'stream', 'coverage': 'limited'}
    return {'root_type': root, 'encoding': 'UTF-8', 'reader': 'stream'}


def text_content(path, format_name, blocks):
    if format_name in ('csv', 'tsv'):
        return delimited(path, '\t' if format_name == 'tsv' else ',', blocks)
    if format_name == 'json' and path.stat().st_size > MAX_PART:
        return stream_json(path, blocks)
    encoding = text_encoding(path)
    with path.open(encoding=encoding) as source:
        if format_name == 'json':
            value = json.load(source, parse_constant=reject_number, parse_float=finite_number)
            json_fields(value, blocks)
            return {'root_type': type(value).__name__, 'encoding': encoding}
        for index, line in enumerate(source, 1):
            if line.strip() and not blocks.add('text', f'原文第 {index} 行', line):
                break
    return {'encoding': encoding}
