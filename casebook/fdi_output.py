"""Join checked tooth notation to the MinerU text and retain source crops."""

import io
import math
import re
import tempfile
import unicodedata
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .fdi import inspect, masked_pdf
from .store import json_text


TEXT_TYPES = {'text', 'title', 'doc_title', 'paragraph'}


def text_field(block):
    if block.get('type') in TEXT_TYPES:
        for key in ('text', 'content'):
            text = block.get(key)
            if isinstance(text, str) and text.strip() and '\n' not in text.strip():
                return key, text.strip()
    return None, ''


def normalized_box(block, size):
    box = block.get('bbox')
    if (not isinstance(box, (list, tuple)) or len(box) != 4
            or any(type(v) not in (int, float) or not math.isfinite(v) for v in box)):
        return None
    if 0 <= min(box) <= max(box) <= 1:
        return box
    if 0 <= min(box) <= max(box) <= 1000:
        return tuple(v / 1000 for v in box)
    return tuple(v / size[i % 2] for i, v in enumerate(box))


def char_width(char):
    if char.isspace():
        return .18
    if unicodedata.east_asian_width(char) in 'WF':
        return 1.0
    return .34 if unicodedata.category(char).startswith('P') else .58


def text_split(text, fraction):
    weights = [char_width(char) for char in text]
    total = sum(weights)
    positions, extent = [], 0
    for index, weight in enumerate(weights[:-1], 1):
        extent += weight
        a, b = text[index - 1:index + 1]
        if a.isspace() or (a.isascii() and b.isascii() and a.isalnum() and b.isalnum()):
            continue
        positions.append((abs(fraction - extent / total), index))
    positions.sort()
    if not positions or positions[0][0] > .145:
        return None
    if len(positions) > 1 and positions[1][0] - positions[0][0] < .024:
        return None
    return positions[0][1]


def anchor_block(blocks, item, rows):
    w, h = item['page_size_px']
    left, top, right, bottom = (v / (w, h)[i % 2] for i, v in enumerate(item['bbox_px']))
    choices = {}
    symbol_height = bottom - top
    for index, block in enumerate(blocks):
        if block['page_idx'] != item['page'] - 1:
            continue
        key, text = text_field(block)
        box = normalized_box(block, (w, h))
        if not text or box is None:
            continue
        x1, y1, x2, y2 = box
        if y2 - y1 > symbol_height * 1.5 or not x1 < x2 or not y1 < y2:
            continue
        gap = max(0, x1 - right, left - x2)
        if gap > min(.15, (right - left) * 1.75):
            continue
        for order, (baseline, columns) in enumerate(rows):
            if not y1 - symbol_height * .12 <= baseline <= y2 + symbol_height * .12:
                continue
            ink_left = ((columns >= x1) & (columns < left)).sum()
            ink_right = ((columns > right) & (columns <= x2)).sum()
            if x1 < left - .003 and x2 > right + .003:
                if min(ink_left, ink_right) < 4:
                    continue
                offset = text_split(text, ink_left / (ink_left + ink_right))
                if offset is None:
                    continue
                relation = 'inside'
            elif x2 <= left + .003 and ink_left >= 4:
                relation, offset = 'after', len(text)
            elif x1 >= right - .003 and ink_right >= 4:
                relation, offset = 'before', 0
            else:
                continue
            distance = abs(baseline - (y1 + y2) / 2)
            score = gap + distance * .75 + order * symbol_height * .06
            choice = (score, index, relation, offset, key, text, baseline)
            if index not in choices or score < choices[index][0]:
                choices[index] = choice
    ranked = sorted(choices.values())
    if not ranked:
        return None
    best = ranked[0]
    if (len(ranked) > 1 and ranked[1][0] - best[0] < symbol_height * .09
            and {best[2], ranked[1][2]} != {'before', 'after'}):
        return None
    return best[1:]


def markdown_offset(markdown, blocks, index, text):
    def positions(value):
        return [match.start() for match in re.finditer(re.escape(value), markdown)]

    matches = positions(text)
    occurrences = sum(text_field(block)[1].count(text) for block in blocks)
    if len(matches) != occurrences:
        return None
    if len(matches) == 1:
        return matches[0]
    if not matches:
        return None
    page = blocks[index]['page_idx']
    first, last = 0, len(markdown)
    for neighbor in reversed(blocks[max(0, index - 20):index]):
        if neighbor['page_idx'] != page:
            continue
        _, prefix = text_field(neighbor)
        found = positions(prefix) if len(prefix) >= 5 else []
        if len(found) == 1:
            first = found[0] + len(prefix)
            break
    for neighbor in blocks[index + 1:index + 21]:
        if neighbor['page_idx'] != page:
            continue
        _, suffix = text_field(neighbor)
        found = positions(suffix) if len(suffix) >= 5 else []
        if len(found) == 1:
            last = found[0]
            break
    # Repeated text must be bounded by evidence from the same page.
    if first == 0 and last == len(markdown):
        return None
    matches = [pos for pos in matches if first <= pos and pos + len(text) <= last]
    return matches[0] if len(matches) == 1 else None


def locate(parsed, detections, rows):
    matched = {}
    for item in detections:
        identity = item['detection_id']
        choice = anchor_block(parsed.blocks, item, rows[identity])
        if choice is not None:
            index, relation, offset, key, text, baseline = choice
            pos = markdown_offset(parsed.markdown, parsed.blocks, index, text)
            if pos is not None:
                matched[identity] = (index, relation, offset, key, text, pos + offset, baseline)
    return matched


def backfill(parsed, detections, anchors):
    per_block, per_offset = defaultdict(list), defaultdict(list)
    for item in detections:
        identity = item['detection_id']
        if identity not in anchors:
            continue
        index, relation, offset, key, text, position, baseline = anchors[identity]
        item.update(anchor_status='resolved', anchor_block_id=f'mineru-{index + 1:04d}', anchor_relation=relation,
                    anchor_baseline_y=round(baseline, 5))
        per_block[index].append((offset, item['bbox_px'][0], key, text, item))
        per_offset[position].append((item['bbox_px'][0], item))
    markdown = parsed.markdown
    for pos, items in sorted(per_offset.items(), reverse=True):
        tokens = []
        for _, item in sorted(items, key=lambda pair: pair[0]):
            note = f"page={item['page']};id={item['detection_id']}"
            if item['detection_confidence'] is not None:
                note += f";conf={item['detection_confidence']:.4f}"
            tokens.append(f"{item['notation']} <!-- mineru-tooth-notation:{note} -->")
        before = ' ' if pos and not markdown[pos - 1].isspace() else ''
        after = ' ' if pos < len(markdown) and not markdown[pos].isspace() else ''
        markdown = markdown[:pos] + before + ' '.join(tokens) + after + markdown[pos:]
    blocks = []
    for index, block in enumerate(parsed.blocks):
        source_id = f'mineru-{index + 1:04d}'
        if index not in per_block:
            blocks.append({**block, 'block_id': source_id})
            continue
        previous = 0
        ordered = sorted(per_block[index], key=lambda match: match[:2])
        for segment, (offset, _, key, text, item) in enumerate(ordered, 1):
            if offset > previous:
                blocks.append({**block, key: text[previous:offset].strip(), 'source_block_id': source_id,
                               'block_id': f'{source_id}-{segment:02d}'})
            item['block_index'] = len(blocks)
            blocks.append({
                'type': 'fdi_notation', 'page_idx': block['page_idx'], 'content': item['notation'],
                'detection_id': item['detection_id'], 'block_id': item['detection_id'], 'source_block_id': source_id,
                'bbox': [round(v / item['page_size_px'][i % 2], 5) for i, v in enumerate(item['bbox_px'])],
            })
            previous = offset
        if previous < len(text):
            blocks.append({**block, key: text[previous:].strip(), 'source_block_id': source_id,
                           'block_id': f'{source_id}-{len(ordered) + 1:02d}'})
    return markdown, blocks


def output_zip(raw, markdown, blocks, report, crops):
    result = io.BytesIO()
    with zipfile.ZipFile(result, 'w', compression=zipfile.ZIP_DEFLATED) as output:
        prefix, md_name = '', 'markdown.md'
        if raw.startswith(b'PK\x03\x04'):
            with zipfile.ZipFile(io.BytesIO(raw)) as upstream:
                for entry in upstream.infolist():
                    path = PurePosixPath(entry.filename)
                    name = path.name.lower()
                    if entry.is_dir() or path.is_absolute() or '..' in path.parts or '\\' in entry.filename:
                        continue
                    if name.endswith('.md'):
                        md_name = entry.filename
                        prefix = entry.filename[:-len(path.name)]
                    elif (name.endswith(('_content_list.json', '_tooth_notation.json', '_structured_content.json'))
                          or name in ('content_list.json', 'structured_content.json', 'tooth_notation.json')
                          or 'tooth_notation_crops' in path.parts):
                        continue
                    else:
                        with upstream.open(entry) as source, output.open(entry.filename, 'w') as target:
                            while chunk := source.read(1024 * 1024):
                                target.write(chunk)
        output.writestr(md_name, markdown)
        output.writestr(prefix + 'content_list.json', json_text(blocks))
        output.writestr(prefix + 'tooth_notation.json', json_text(report))
        for identity, png in crops.items():
            output.writestr(f'tooth_notation_crops/{identity}.png', png)
    return result.getvalue()


@dataclass
class PreparedPDF:
    source: Path
    masked: Path
    report: dict
    crops: dict
    rows: dict
    selected: list

    @property
    def input_path(self):
        return self.masked if self.selected else self.source


def prepare_pdf(path, config, copy):
    report, crops, rows = inspect(path, config)
    selected = [item for item in report['detections'] if item['notation']]
    if selected:
        masked_pdf(path, copy, selected)
    return PreparedPDF(path, copy, report, crops, rows, selected)


def finish_pdf(prepared, raw, run_mineru, read_mineru):
    detections = prepared.report['detections']
    selected = prepared.selected
    for attempt in range(3):
        parsed = read_mineru(raw)
        matched = locate(parsed, selected, prepared.rows)
        if len(matched) == len(selected):
            break
        # Keep unanchored marks visible to ordinary OCR.
        selected = [item for item in selected if item['detection_id'] in matched] if attempt == 0 else []
        if selected:
            masked_pdf(prepared.source, prepared.masked, selected)
        raw = run_mineru(prepared.masked if selected else prepared.source)
    for item in detections:
        if item['detection_id'] not in matched:
            reason = '未可靠定位原文位置' if item['notation'] else '字形识别待核对'
            prepared.report['warnings'].append(f"第 {item['page']} 页 {item['detection_id']} {reason}")
    markdown, blocks = backfill(parsed, detections, matched)
    return output_zip(raw, markdown, blocks, prepared.report, prepared.crops)


def parse_pdf(path, config, work_root, run_mineru, read_mineru):
    with tempfile.TemporaryDirectory(prefix='.fdi-', dir=work_root) as working:
        prepared = prepare_pdf(path, config, Path(working) / 'masked.pdf')
        return finish_pdf(prepared, run_mineru(prepared.input_path), run_mineru, read_mineru)
