"""Classify a photograph from its pixels using a local calibrated model."""

import hashlib
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps, __version__ as pillow_version

from .store import PROJECT


MODEL_DIR = PROJECT / '.casebook-vision'
ENCODER = MODEL_DIR / 'dinov2-small.onnx'
CLASSIFIER = MODEL_DIR / 'dental-views.npz'
PHOTO_VIEWS = {
    'upper_occlusal': '上颌咬合面',
    'lower_occlusal': '下颌咬合面',
    'frontal_bite': '口内正面咬合',
    'left_bite': '口内左侧咬合',
    'right_bite': '口内右侧咬合',
    'facial': '面像',
    'other': '其他图像',
}
SIZE = 224
MAX_PIXELS = 40_000_000
MODEL_ID = 'dinov2-dental-views-v1'
MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)


def available():
    return ENCODER.is_file() and CLASSIFIER.is_file()


def pixels(path):
    with Image.open(path) as original:
        if original.width * original.height > MAX_PIXELS:
            raise ValueError('照片太大，超过本机视图识别像素上限')
        if min(original.size) < 96:
            raise ValueError('照片分辨率不足以识别视图')
        original.draft('RGB', (1024, 1024))
        image = ImageOps.exif_transpose(original).convert('RGB')
        fitted = ImageOps.fit(image, (SIZE, SIZE), method=Image.Resampling.BICUBIC)
        values = np.asarray(fitted, dtype=np.float32) / 255
        return np.ascontiguousarray(((values - MEAN) / STD).transpose((2, 0, 1)))


def normalize(values):
    return values / np.maximum(np.linalg.norm(values, axis=-1, keepdims=True), 1e-8)


class Encoder:
    def __init__(self):
        import onnxruntime as ort

        options = ort.SessionOptions()
        options.intra_op_num_threads = 6
        options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(ENCODER), sess_options=options, providers=['CPUExecutionProvider'])
        self.input = self.session.get_inputs()[0]
        self.tokens = next((output.name for output in self.session.get_outputs()
                            if len(output.shape) == 3), None)
        if self.tokens is None:
            raise ValueError('视觉权重缺少图像特征输出')

    def embed(self, batch):
        if len(batch) > 1 and self.input.shape[0] == 1:
            return np.concatenate([self.embed(sample[None]) for sample in batch])
        vectors, = self.session.run([self.tokens], {self.input.name: np.asarray(batch, dtype=np.float32)})
        cls = normalize(vectors[:, 0])
        patches = vectors[:, 1:].reshape((-1, 16, 16, cls.shape[1]))
        regions = [normalize(patches[:, y:y+8, x:x+8].mean(axis=(1, 2))) * 0.22
                   for y in (0, 8) for x in (0, 8)]
        return normalize(np.concatenate([cls, *regions], axis=1)).astype(np.float32)


def scored(features, coeff, intercept, examples, labels):
    logits = features @ coeff.T + intercept
    exponent = np.exp(logits - logits.max(axis=1, keepdims=True))
    probability = exponent / exponent.sum(axis=1, keepdims=True)
    index = np.argmax(probability, axis=1)
    confidence = probability[np.arange(len(index)), index]
    gap = confidence - np.partition(probability, -2, axis=1)[:, -2]
    similarity = features @ examples.T
    matching = np.where(index[:, None] == labels[None, :], similarity, -1).max(axis=1)
    other = np.where(index[:, None] != labels[None, :], similarity, -1).max(axis=1)
    return index, confidence, gap, matching, matching - other


class PhotoClassifier:
    def __init__(self):
        from onnxruntime import __version__ as runtime_version

        digest = hashlib.sha256(f'{np.__version__}/{pillow_version}/{runtime_version}'.encode())
        for path in (Path(__file__), ENCODER, CLASSIFIER):
            with path.open('rb') as stream:
                digest.update(hashlib.file_digest(stream, 'sha256').digest())
        self.revision = digest.hexdigest()
        self.encoder = Encoder()
        with np.load(CLASSIFIER, allow_pickle=False) as fitted:
            self.classes = fitted['classes'].tolist()
            self.coeff = fitted['coeff']
            self.intercept = fitted['intercept']
            self.examples = fitted['examples']
            self.labels = fitted['labels']
            self.cutoffs = fitted['cutoffs']
        if any(value not in PHOTO_VIEWS for value in self.classes):
            raise ValueError('本机照片分类器包含未知标签')

    def predict_many(self, paths):
        eligible, batch = [], []
        answers = [{'view': None, 'decision': 'unreadable'} for _ in paths]
        for index, path in enumerate(paths):
            try:
                batch.append(pixels(path))
                eligible.append(index)
            except (OSError, ValueError, Image.DecompressionBombError):
                continue
        if not batch:
            return answers
        features = self.encoder.embed(batch)
        outputs = scored(features, self.coeff, self.intercept, self.examples, self.labels)
        for index, (label, probability, margin, similarity, separation) in zip(eligible, zip(*outputs)):
            minimum = self.cutoffs[label]
            confirmed = (probability >= minimum[0] and margin >= minimum[1] and similarity >= minimum[2]
                         and separation >= minimum[3])
            answers[index] = {'view': self.classes[label] if confirmed else None,
                              'suggested_view': self.classes[label] if similarity >= 0.50 else None,
                              'decision': 'automatic' if confirmed else 'uncertain', 'model': MODEL_ID,
                              'score': round(float(probability), 4)}
        return answers


@lru_cache(maxsize=1)
def classifier():
    return PhotoClassifier() if available() else None
