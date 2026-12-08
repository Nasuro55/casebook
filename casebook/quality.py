import math
import re


CONTRACT_VERSION = 2
NOTATION = re.compile(r'FDI\{([1-8A-E]*)\}\{([1-8A-E]*)\}\{([1-8A-E]*)\}\{([1-8A-E]*)\}')


def block_text(block: dict) -> str:
    def span_text(value):
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            return ' '.join(span_text(item) for item in value)
        if isinstance(value, dict):
            for key in ('text', 'content', 'latex'):
                if key in value:
                    return span_text(value[key])
        return ''

    return ' '.join(span_text(block[key]) for key in ('text', 'content', 'list_items', 'table_body',
                    'image_caption', 'table_caption', 'fdi_text', 'notation') if key in block)


def fdi_detections(sidecar, blocks, markdown, page_count):
    """Validate the explicit gateway contract before using a detection as evidence."""
    if not isinstance(sidecar, dict) or sidecar.get('schema_version') != 1:
        raise ValueError('FDI 报告需要 schema_version=1 和逐框证据')
    pages = sidecar.get('pages_checked')
    if (not isinstance(pages, list) or any(type(p) is not int for p in pages)
            or sorted(pages) != list(range(1, page_count + 1))):
        raise ValueError('FDI 报告缺少完整的 pages_checked')
    detections = sidecar.get('detections')
    if not isinstance(detections, list):
        raise ValueError('FDI 报告缺少 detections 数组')
    accepted, seen = {}, set()
    for detection in detections:
        if not isinstance(detection, dict):
            raise ValueError('FDI 检测项格式无效')
        identity = detection.get('detection_id')
        if not isinstance(identity, str) or not identity or identity in seen:
            raise ValueError('FDI 检测 ID 缺失或重复')
        seen.add(identity)
        if detection.get('anchor_status') in ('unresolved', 'unverified'):
            continue
        text = detection.get('notation')
        match = NOTATION.fullmatch(text) if isinstance(text, str) else None
        page, index = detection.get('page'), detection.get('block_index')
        if (not match or not any(match.groups()) or type(page) is not int
                or type(index) is not int or not 0 <= index < len(blocks)
                or blocks[index]['page_idx'] != page - 1
                or text not in block_text(blocks[index]) or text not in markdown):
            raise ValueError('FDI 检测的页码、块或牙位文字无法对应')
        box, size = detection.get('bbox_px'), detection.get('page_size_px')
        if (not isinstance(box, list) or len(box) != 4 or not isinstance(size, list) or len(size) != 2
                or any(type(v) not in (float, int) or not math.isfinite(v) for v in box + size)
                or not (0 <= box[0] < box[2] <= size[0] and 0 <= box[1] < box[3] <= size[1])):
            raise ValueError('FDI 检测框或页面尺寸无效')
        template = sidecar.get('recognizer') == 'glyph-templates'
        geometric = sidecar.get('detector') == 'geometric'
        scores = detection.get('template_scores' if template else 'quadrant_confidences')
        cross = detection.get('cross_confidence')
        detector = detection.get('detection_confidence')
        floor = .59 if template else .80
        if (not isinstance(scores, list) or len(scores) != 4
                or any(type(s) not in (float, int) or not math.isfinite(s) or not floor <= s <= 1 for s in scores)
                or type(cross) not in (float, int) or not (.75 if geometric else .45) <= cross <= 1
                or (not geometric and (type(detector) not in (float, int) or not .57 <= detector <= 1))
                or detection.get('anchor_status') != 'resolved'):
            raise ValueError('FDI 检测未通过置信度或锚点检查')
        accepted[identity] = detection
    return accepted


def assess(blocks, markdown, sidecar, page_count, engine):
    counts = [0] * page_count
    for block in blocks:
        index = block.get('page_idx')
        if type(index) is not int or not 0 <= index < page_count:
            raise ValueError('解析块存在未定义或超出 PDF 范围的页码')
        if block.get('type') in ('page_number', 'header', 'footer', 'page_header', 'page_footer'):
            continue
        if block_text(block).strip() or (block.get('type') == 'image' and (block.get('img_path') or block.get('bbox'))):
            counts[index] += 1
    missing = [index + 1 for index, count in enumerate(counts) if not count]
    warnings = []
    if missing:
        warnings.append('部分页面缺少正文或图像块，空白页也需核验')
    if engine == 'fdi':
        try:
            fdi_detections(sidecar, blocks, markdown, page_count)
        except ValueError as exc:
            warnings.append(str(exc))
        if isinstance(sidecar, dict) and isinstance(sidecar.get('warnings'), list):
            warnings.extend(message for message in sidecar['warnings'] if isinstance(message, str))
    return {'status': 'needs_review' if warnings else 'complete', 'missing_pages': missing,
            'warnings': warnings, 'contract_version': CONTRACT_VERSION}
