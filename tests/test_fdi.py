import io
import json
import tempfile
import unittest
import zipfile
from contextlib import closing
from pathlib import Path

import pypdfium2 as pdfium
from PIL import Image, ImageDraw, ImageFont

from casebook.fdi import DPI
from casebook.fdi_output import markdown_offset, parse_pdf
from casebook.parsing import parse_payload
from casebook.quality import fdi_detections


def make_pdf(path):
    image = Image.new('RGB', (840, 640), 'white')
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=29)
    draw.line((240, 330, 380, 330), fill='#777777', width=5)
    draw.line((310, 274, 310, 386), fill='#777777', width=5)
    draw.text((284, 340), '1', font=font, fill='#222222')
    draw.text((395, 342), 'Missing', font=font, fill='#222222')
    image.save(path, 'PDF', resolution=DPI)


class ToothNotationTests(unittest.TestCase):
    def pipeline(self, *, anchored):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'source.pdf'
            make_pdf(source)
            original = source.read_bytes()
            masks = []
            chosen_bbox = [395 / 840, 342 / 640, 510 / 840, 374 / 640] if anchored else [.7, .05, .92, .1]

            def mineru(copy):
                with pdfium.PdfDocument(copy) as doc, closing(doc[0].render(scale=DPI / 72)) as bitmap:
                    signs = bitmap.to_pil().convert('L')
                    masks.append(signs.getpixel((310, 330)) > 245)
                return json.dumps({'markdown': 'Missing', 'content_list': [
                    {'page_idx': 0, 'type': 'text', 'text': 'Missing', 'bbox': chosen_bbox}
                ]}).encode()

            payload = parse_pdf(source, {}, root, mineru, lambda data: parse_payload(data, 'mineru', 1))
            self.assertEqual(source.read_bytes(), original)
        parsed = parse_payload(payload, 'fdi', 1)
        [item] = parsed.sidecar['detections']
        self.assertEqual(item['notation'], 'FDI{}{}{1}{}')
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            self.assertTrue(archive.read('tooth_notation_crops/p0001_d001.png').startswith(b'\x89PNG'))
        return parsed, item, masks

    def test_masked_mineru_copy_keeps_original_evidence_and_backfills(self):
        parsed, item, masks = self.pipeline(anchored=True)
        self.assertEqual(masks, [True])
        self.assertEqual(item['anchor_relation'], 'before')
        self.assertEqual(item['tooth_numbers'], [[], [], ['41'], []])
        self.assertTrue(parsed.markdown.startswith('FDI{}{}{1}{} '))
        self.assertEqual(parsed.blocks[item['block_index']]['content'], item['notation'])
        self.assertEqual(len(fdi_detections(parsed.sidecar, parsed.blocks, parsed.markdown, 1)), 1)

    def test_unresolved_anchor_keeps_the_unmasked_ocr_and_crop(self):
        parsed, item, masks = self.pipeline(anchored=False)
        self.assertEqual(masks, [True, False])
        self.assertEqual(item['anchor_status'], 'unresolved')
        self.assertEqual(parsed.markdown, 'Missing')
        self.assertTrue(parsed.sidecar['warnings'])

    def test_single_markdown_occurrence_cannot_represent_two_pdf_pages(self):
        blocks = [{'page_idx': index, 'type': 'text', 'text': 'Missing'} for index in (0, 1)]
        self.assertIsNone(markdown_offset('Missing', blocks, 0, 'Missing'))
