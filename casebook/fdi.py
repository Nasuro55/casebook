"""Local PDF tooth notation detection, quadrant recognition and source evidence."""

import io
import os
from contextlib import closing
from functools import lru_cache
from pathlib import Path

import numpy as np
import pypdfium2 as pdfium
from PIL import Image, ImageDraw, ImageFont

from .documents import PDF_LOCK
from .store import PROJECT


DPI = 200
CHARACTERS = '12345678ABCDE'
CTC_ALPHABET = '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ'
MAX_PAGE_PIXELS = 24_000_000
MODEL_DIR = PROJECT / '.casebook-fdi'


@lru_cache(maxsize=4)
def onnx_session(path, modified):
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = 4
    options.inter_op_num_threads = 1
    return ort.InferenceSession(str(path), sess_options=options, providers=['CPUExecutionProvider'])


def model(config, key, filename):
    configured = config.get(key)
    path = (PROJECT / configured).resolve() if configured else MODEL_DIR / filename
    if not path.is_file():
        if configured:
            raise ValueError(f'找不到配置的牙位模型 {path.name}')
        return None
    return onnx_session(path, path.stat().st_mtime_ns)


def line_runs(mask, low, high):
    rows, columns = np.where(np.diff(np.pad(mask, ((0, 0), (1, 1))), axis=1))
    for row, left, right in zip(rows[::2], columns[::2], columns[1::2], strict=True):
        if low <= right - left <= high:
            yield int(row), int(left), int(right)


def geometric_boxes(gray):
    ink = gray < 205
    horizontal = list(line_runs(ink, 58, 440))
    vertical = sorted(line_runs(ink.T, 45, 200))
    pairs = []
    positions = np.array([x for x, _, _ in vertical])
    for y, left, right in horizontal:
        first, last = positions.searchsorted([left + 10, right - 10])
        for x, top, bottom in vertical[first:last]:
            if top + 9 < y < bottom - 9 and .5 < (right - left) / (bottom - top) < 4.5:
                box = (left, top, right, bottom)
                pairs.append((box, x, y))
    pairs.sort(key=lambda item: -(item[0][2] - item[0][0] + item[0][3] - item[0][1]))
    centers = []
    for box, x, y in pairs:
        if not any(abs(x - px) < 15 and abs(y - py) < 15 for px, py in centers):
            centers.append((x, y))
            yield box, None


def yolo_boxes(image, session):
    size = 1280
    width, height = image.size
    scale = size / max(width, height)
    resized = image.resize((round(width * scale), round(height * scale)), Image.Resampling.BILINEAR)
    left, top = (size - resized.width) // 2, (size - resized.height) // 2
    padded = Image.new('RGB', (size, size), (114, 114, 114))
    padded.paste(resized, (left, top))
    tensor = np.ascontiguousarray(np.asarray(padded).transpose(2, 0, 1)[None], dtype=np.float32) / 255
    outputs = session.run(None, {session.get_inputs()[0].name: tensor})[0]
    if outputs.ndim != 3 or outputs.shape[:2] != (1, 5):
        raise ValueError('牙位 YOLO ONNX 输出须为 [1,5,N]')
    ix, iy, iw, ih, scores = outputs[0]
    kept = []
    for i in np.argsort(-scores):
        if not .57 <= scores[i] <= 1 or len(kept) == 12:
            break
        x1 = max(0, round((ix[i] - iw[i] / 2 - left) / scale))
        y1 = max(0, round((iy[i] - ih[i] / 2 - top) / scale))
        x2 = min(width, round((ix[i] + iw[i] / 2 - left) / scale))
        y2 = min(height, round((iy[i] + ih[i] / 2 - top) / scale))
        if x2 <= x1 or y2 <= y1 or (x2 - x1) * (y2 - y1) < width * height * .001:
            continue
        area = (x2 - x1) * (y2 - y1)
        for a, b, c, d in kept:
            overlap = max(0, min(c, x2) - max(a, x1)) * max(0, min(d, y2) - max(b, y1))
            if overlap / (area + (c - a) * (d - b) - overlap) > .45:
                break
        else:
            box = (x1, y1, x2, y2)
            kept.append(box)
            yield box, round(float(scores[i]), 4)


def line_band(projection, length):
    margin = max(1, int(len(projection) * .04))
    peak = int(np.argmax(projection[margin:-margin])) + margin
    limit = max(projection[peak] * .18, length * .10)
    start, end = peak, peak + 1
    while start and projection[start - 1] >= limit:
        start -= 1
    while end < len(projection) and projection[end] >= limit:
        end += 1
    return start, end


def split_cross(crop):
    height, width = crop.shape
    if min(height, width) < 24:
        return None
    darkness = 1 - crop.astype(np.float32) / 255
    y1, y2 = line_band(darkness.sum(axis=1), width)
    x1, x2 = line_band(darkness.sum(axis=0), height)
    x, y = (x1 + x2) // 2, (y1 + y2) // 2
    if (not .20 <= x / width <= .80 or not .20 <= y / height <= .80
            or min(x1, y1, width - x2, height - y2) < 6
            or max(x2 - x1, y2 - y1) > min(13, min(height, width) * .16)):
        return None
    horizontal = (crop[y1:y2, :] < 215).any(axis=0).mean()
    vertical = (crop[:, x1:x2] < 215).any(axis=1).mean()
    confidence = round(float(min(horizontal, vertical)), 4)
    if confidence < .45:
        return None
    return (x, y), confidence, [
        crop[:y1 - 1, :x1 - 1], crop[:y1 - 1, x2 + 1:],
        crop[y2 + 1:, :x1 - 1], crop[y2 + 1:, x2 + 1:],
    ]


def glyph_shape(mask):
    ys, xs = np.nonzero(mask)
    glyph = mask[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    image = Image.fromarray(glyph.astype(np.uint8) * 255)
    pixels = np.asarray(image.resize((20, 28), Image.Resampling.BILINEAR), dtype=np.float32) / 255
    return pixels, glyph.shape[1] / glyph.shape[0]


@lru_cache(maxsize=1)
def templates():
    root = Path(os.environ.get('WINDIR', 'C:/Windows')) / 'Fonts'
    fonts = [ImageFont.load_default(size=44)]
    for name in ('arial.ttf', 'arialbd.ttf', 'calibri.ttf', 'calibrib.ttf', 'times.ttf',
                 'timesbd.ttf', 'cambria.ttc', 'tahoma.ttf', 'simhei.ttf', 'simsun.ttc'):
        path = root / name
        if path.is_file():
            fonts.append(ImageFont.truetype(str(path), 44))
    labels, matrices, ratios = [], [], []
    for font in fonts:
        for char in '0123456789ABCDE':
            canvas = Image.new('L', (80, 80))
            ImageDraw.Draw(canvas).text((6, 6), char, font=font, fill=255)
            mask = np.asarray(canvas)
            for threshold in (70, 150):
                pixels, ratio = glyph_shape(mask >= threshold)
                labels.append(char)
                matrices.append(pixels)
                ratios.append(ratio)
    return np.asarray(labels), np.stack(matrices), np.asarray(ratios)


def template_read(part):
    mask = part < 167
    if np.count_nonzero(mask) < 15:
        return '', 1.0, True
    labels, matrices, ratios = templates()
    cuts = np.flatnonzero(np.diff(np.pad(mask.any(axis=0), (1, 1))))
    text, scores, qualified = [], [], True
    clipped = False
    for start, stop in zip(cuts[::2], cuts[1::2], strict=True):
        glyph = mask[:, start:stop]
        if (start == 0 or stop == mask.shape[1]) and stop - start <= 2:
            clipped = True
            continue
        if glyph.sum() < 10:
            continue
        if stop - start > part.shape[0] or np.count_nonzero(glyph.any(axis=1)) < 10:
            return None, 0.0, False
        pixels, ratio = glyph_shape(glyph)
        overlaps = np.minimum(matrices, pixels).sum(axis=(1, 2)) / np.maximum(matrices, pixels).sum(axis=(1, 2))
        matches = overlaps - .12 * np.abs(np.log(ratios / ratio))
        best = int(matches.argmax())
        score = float(matches[best])
        margin = score - float(matches[labels != labels[best]].max())
        text.append(str(labels[best]))
        scores.append(score)
        qualified &= score >= .59 and margin >= .027
    if scores:
        return ''.join(text), round(max(0.0, min(scores)), 4), qualified
    return ('', 1.0, True) if clipped else (None, 0.0, False)


def ctc_read(parts, session):
    images = []
    for part in parts:
        canvas = Image.new('L', (128, 32), 255)
        source = Image.fromarray(part)
        scale = min(124 / source.width, 28 / source.height)
        shape = (max(1, round(source.width * scale)), max(1, round(source.height * scale)))
        canvas.paste(source.resize(shape, Image.Resampling.BILINEAR), (2, (32 - shape[1]) // 2))
        images.append(np.asarray(canvas, dtype=np.float32))
    batch = 1 - np.stack(images)[:, None] / 255
    values = session.run(None, {session.get_inputs()[0].name: batch})[0]
    if values.ndim != 3 or values.shape[-1] != len(CTC_ALPHABET) + 1 or not np.isfinite(values).all():
        raise ValueError('牙位 tiny CTC ONNX 输出须包含 blank 和 36 个字母数字类别')
    if values.shape[0] != len(parts) and values.shape[1] == len(parts):
        values = values.transpose(1, 0, 2)
    if values.shape[0] != len(parts):
        raise ValueError('牙位 tiny CTC ONNX 须支持四象限批处理')
    if values.min() < 0 or not np.allclose(values.sum(axis=-1), 1, atol=.005):
        values = np.exp(values - values.max(axis=-1, keepdims=True))
        values /= values.sum(axis=-1, keepdims=True)
    results = []
    for steps in values:
        text, emitted, previous = [], [], 0
        for step in steps:
            index = int(step.argmax())
            if index and index != previous:
                text.append(CTC_ALPHABET[index - 1])
                emitted.append(step[index])
            previous = index
        score = float(np.mean(emitted) if emitted else steps[:, 0].mean())
        results.append((''.join(text), round(score, 4), score >= .80))
    return results


def tooth_numbers(values):
    return [[str(number if char.isdigit() else primary) + (char if char.isdigit() else str(ord(char) - 64))
             for char in value] for value, number, primary in zip(values, (1, 2, 4, 3), (5, 6, 8, 7), strict=True)]


def line_ink(gray, center, height, masks):
    width = gray.shape[1]
    rows = []
    for offset in (.24, -.24, 0):
        y = center + int(height * offset)
        band = max(2, int(height * .16))
        top, bottom = max(y - band, 0), min(y + band + 1, gray.shape[0])
        ink = gray[top:bottom] < 192
        for x1, y1, x2, y2 in masks:
            if y1 < bottom and y2 > top:
                ink[max(y1, top) - top:min(y2, bottom) - top, x1:x2] = False
        columns = np.flatnonzero(ink.sum(axis=0) >= 2) / width
        rows.append((y / gray.shape[0], columns))
    return rows


def inspect(path, config):
    detector = model(config, 'fdi_yolo_model', 'tooth_yolo_v4_narrow.onnx')
    recognizer = model(config, 'fdi_ctc_model', 'fdi_tiny_ctc.onnx')
    report = {'schema_version': 1, 'dpi': DPI, 'pages_checked': [], 'detections': [], 'warnings': [],
              'detector': 'yolo-onnx' if detector else 'geometric',
              'recognizer': 'tiny-ctc-onnx' if recognizer else 'glyph-templates'}
    crops, anchors = {}, {}
    with PDF_LOCK, pdfium.PdfDocument(path) as pdf:
        if not len(pdf):
            raise ValueError('PDF 没有可检查的页面')
        for index in range(len(pdf)):
            with closing(pdf[index]) as page:
                width, height = page.get_size()
                if width * height * (DPI / 72) ** 2 > MAX_PAGE_PIXELS:
                    report['warnings'].append(f'第 {index + 1} 页超过牙位检测像素上限')
                    continue
                with closing(page.render(scale=DPI / 72)) as bitmap:
                    image = bitmap.to_pil().convert('RGB')
                    position = bitmap.get_posconv(page)
                    gray = np.asarray(image.convert('L'))
                    hits = []
                    for box, confidence in (yolo_boxes(image, detector) if detector else geometric_boxes(gray)):
                        left, top, right, bottom = box
                        split = split_cross(gray[top:bottom, left:right])
                        if split is None:
                            continue
                        (x, y), cross, parts = split
                        if detector is None and cross < .75:
                            continue
                        readings = ctc_read(parts, recognizer) if recognizer else [template_read(part) for part in parts]
                        values, scores, passed = map(list, zip(*readings, strict=True))
                        if all(value == '' for value in values):
                            continue
                        allowed = all(isinstance(value, str) and all(ch in CHARACTERS for ch in value) for value in values)
                        if not recognizer and any(value and len(value) > 8 for value in values):
                            allowed = False
                        hits.append((box, (left + x, top + y), confidence, cross, values, scores, allowed and all(passed)))
                        if len(hits) == 12:
                            break
                    hits.sort(key=lambda hit: (hit[1][1] // 10, hit[1][0]))
                    masks = [hit[0] for hit in hits]
                    for order, (box, center, confidence, cross, values, scores, reliable) in enumerate(hits, 1):
                        identity = f'p{index + 1:04d}_d{order:03d}'
                        left, top, right, bottom = box
                        # Pad the arm ends for masking while keeping neighbouring text visible in the crop.
                        mask = (max(0, left - 2), top, min(image.width, right + 2), bottom)
                        corners = [position.to_page(a, b) for a, b in ((mask[0], top), (mask[2], bottom))]
                        x1, x2 = sorted(x for x, _ in corners)
                        y1, y2 = sorted(y for _, y in corners)
                        raw = io.BytesIO()
                        image.crop(box).save(raw, 'PNG')
                        crops[identity] = raw.getvalue()
                        anchors[identity] = line_ink(gray, center[1], bottom - top, masks)
                        report['detections'].append({
                            'detection_id': identity, 'page': index + 1, 'bbox_px': box, 'mask_px': mask,
                            'bbox_pdf': (x1, y1, x2, y2), 'page_size_pdf': (width, height),
                            'page_size_px': image.size, 'cross_px': center,
                            'detection_confidence': confidence, 'cross_confidence': cross,
                            'quadrants': values, 'quadrant_confidences' if recognizer else 'template_scores': scores,
                            'notation': 'FDI' + ''.join(f'{{{value}}}' for value in values) if reliable else None,
                            'tooth_numbers': tooth_numbers(values) if reliable else [],
                            'anchor_status': 'unresolved' if reliable else 'unverified',
                        })
            report['pages_checked'].append(index + 1)
    return report, crops, anchors


def masked_pdf(original, output, detections):
    by_page = {}
    for item in detections:
        by_page.setdefault(item['page'] - 1, []).append(item)
    c = pdfium.raw
    with PDF_LOCK, pdfium.PdfDocument(original) as document:
        for index, items in by_page.items():
            raster = None
            with closing(document[index]) as page:
                with_text = page.get_textpage()
                try:
                    has_text = any(with_text.get_text_bounded(*item['bbox_pdf']).strip() for item in items)
                finally:
                    with_text.close()
                if has_text:
                    size = page.get_size()
                    with closing(page.render(scale=DPI / 72)) as bitmap:
                        raster = bitmap.to_pil().convert('RGB')
                    draw = ImageDraw.Draw(raster)
                    for item in items:
                        x1, y1, x2, y2 = item['mask_px']
                        draw.rectangle((x1, y1, x2 - 1, y2 - 1), fill='white')
                else:
                    for item in items:
                        x1, y1, x2, y2 = item['bbox_pdf']
                        rect = c.FPDFPageObj_CreateNewRect(x1, y1, x2 - x1, y2 - y1)
                        if not rect:
                            raise ValueError('无法在 PDF 副本遮盖牙位符号')
                        if (not c.FPDFPageObj_SetFillColor(rect, 255, 255, 255, 255)
                                or not c.FPDFPath_SetDrawMode(rect, c.FPDF_FILLMODE_WINDING, False)):
                            c.FPDFPageObj_Destroy(rect)
                            raise ValueError('无法设置 PDF 副本遮盖区域')
                        c.FPDFPage_InsertObject(page, rect)
                    page.gen_content()
            if raster is not None:
                with closing(document.new_page(*size, index=index)) as replacement, closing(pdfium.PdfBitmap.from_pil(raster)) as bitmap:
                    image = pdfium.PdfImage.new(document)
                    image.set_bitmap(bitmap)
                    image.set_matrix(pdfium.PdfMatrix().scale(*size))
                    replacement.insert_obj(image)
                    replacement.gen_content()
                document.del_page(index + 1)
        document.save(output)
