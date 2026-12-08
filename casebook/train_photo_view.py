"""Fit and verify view recognition locally, with patients kept in separate folds."""

import argparse
from collections import Counter, defaultdict
import json
import re
import sqlite3
from pathlib import Path

import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import StratifiedGroupKFold

from .photo_view import CLASSIFIER, MODEL_DIR, Encoder, pixels, scored
from .store import PROJECT, search_key


LABELS = {
    'upper_occlusal': r'上[颌颚顎]|upper',
    'lower_occlusal': r'下[颌颚顎]|lower',
    'frontal_bite': r'(?:正面|正位).*咬合|咬合.*(?:正面|正位)',
    'left_bite': r'左侧.*咬合|咬合.*左侧|左颊',
    'right_bite': r'右侧.*咬合|咬合.*右侧|右颊',
    'facial': r'微笑|侧貌|面像|正面自然|正面放松|正面静息|面部',
    'other': r'截图|screenshoot|screen.?shot|thumbnail|全景片',
}
EXCLUDE = re.compile(r'牙根|叠加|配准|预测|分割|模拟|三维|模型|测量|分析|合成')


def label_of(name):
    text = Path(search_key(name)).stem
    if EXCLUDE.search(text) and not re.search(LABELS['other'], text):
        return None
    arch = re.search(r'(上|下)[颌颚顎].{0,8}(?:咬合面|合面)', text)
    if arch:
        return 'upper_occlusal' if arch[1] == '上' else 'lower_occlusal'
    candidates = [label for label, pattern in LABELS.items() if re.search(pattern, text)]
    return candidates[0] if len(candidates) == 1 else None


def training_examples(root):
    path = (root / 'cases.sqlite3').resolve()
    choices = defaultdict(set)
    with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as conn:
        rows = conn.execute("""SELECT m.raw_name,m.sha256,e.patient_id FROM current_manifest m
            JOIN encounters e USING(encounter_id) WHERE m.modality='image' AND m.sha256 IS NOT NULL
            AND e.patient_id IS NOT NULL AND m.role='source' AND m.issue IS NULL ORDER BY m.sha256""")
        for filename, digest, group in rows:
            if label := label_of(filename):
                choices[digest].add((label, group))
    limited = Counter()
    per_group = Counter()
    examples = []
    for digest, matches in sorted(choices.items()):
        if len(matches) != 1:
            continue
        label, patient = next(iter(matches))
        if limited[label] >= 160 or per_group[(label, patient)] >= 3:
            continue
        path = root / 'objects' / digest[:2] / digest[2:]
        if path.is_file():
            examples.append((path, label, patient))
            limited[label] += 1
            per_group[(label, patient)] += 1
    return examples


def collect(examples):
    encoder = Encoder()
    values, labels, groups = [], [], []
    for start in range(0, len(examples), 12):
        pixels_batch = []
        for path, label, patient in examples[start:start+12]:
            try:
                image = pixels(path)
            except (OSError, ValueError):
                continue
            pixels_batch.append(image)
            labels.append(label)
            groups.append(patient)
        if pixels_batch:
            values.append(encoder.embed(pixels_batch))
        if start % 120 == 0:
            print(f'已读取 {start}/{len(examples)} 张有标签照片', flush=True)
    return np.concatenate(values), np.array(labels), np.array(groups)


def fit(x, y):
    model = LogisticRegression(C=32, max_iter=350, class_weight='balanced')
    return model.fit(x, y)


def gate(outputs, values):
    _, probability, margin, similarity, separation = outputs
    return ((probability >= values[0]) & (margin >= values[1]) &
            (similarity >= values[2]) & (separation >= values[3]))


def choose_cutoff(k, cv, y):
    best_count = 0
    best = [1.1, 0.12, 0.65, -0.02]
    for floor in (0.58, 0.66, 0.72, 0.79, 0.84, 0.90, 0.94, 0.97):
        for similarity in (0.60, 0.66, 0.72, 0.78):
            for separation in (-0.025, 0.005, 0.025, 0.045):
                candidate = [floor, 0.12, similarity, separation]
                accept = (cv[0] == k) & gate(cv, candidate)
                count = int(accept.sum())
                if count >= 6 and count > best_count and np.mean(y[accept] == k) >= 0.95:
                    best_count, best = count, candidate
    return best


def train(x, labels, groups):
    classes, y = np.unique(labels, return_inverse=True)
    if len(classes) < 3:
        raise ValueError('照片类别不足以训练')
    folds = list(StratifiedGroupKFold(5, shuffle=True, random_state=304).split(x, y, groups))
    train_idx, audit_idx = max(folds, key=lambda fold: min(np.bincount(y[fold[1]], minlength=len(classes))))
    xtr, ytr, ptr = x[train_idx], y[train_idx], groups[train_idx]
    if len(np.unique(ytr)) != len(classes):
        raise ValueError('训练集缺少照片类别')
    prediction = [np.empty(len(ytr), dtype='int64'), *(np.empty(len(ytr)) for _ in range(4))]
    for base, calibrate in StratifiedGroupKFold(4, shuffle=True, random_state=402).split(xtr, ytr, ptr):
        model = fit(xtr[base], ytr[base])
        if len(model.classes_) != len(classes):
            raise ValueError('校准折缺少照片类别')
        outputs = scored(xtr[calibrate], model.coef_, model.intercept_, xtr[base], ytr[base])
        for dest, values in zip(prediction, outputs):
            dest[calibrate] = values
    cutoffs = np.array([choose_cutoff(index, prediction, ytr) for index in range(len(classes))])
    model = fit(xtr, ytr)
    test = scored(x[audit_idx], model.coef_, model.intercept_, xtr, ytr)
    tally = []
    for index, label in enumerate(classes):
        accepted = (test[0] == index) & gate(test, cutoffs[index])
        total = int(accepted.sum())
        correct = int(((y[audit_idx] == index) & accepted).sum())
        enabled = total >= 3 and correct / total >= 0.90
        if not enabled:
            cutoffs[index, 0] = 1.1
        tally.append({'class': str(label), 'labeled': int((y == index).sum()),
                      'test_examples': int((y[audit_idx] == index).sum()), 'accepted': total,
                      'correct': correct, 'automatic': enabled})
    stamp = {'criterion': '分患者留出，标签来自原文件名', 'test_photos': len(audit_idx),
             'test_patients': len(set(groups[audit_idx])), 'results': tally}
    np.savez_compressed(CLASSIFIER, classes=classes, coeff=model.coef_.astype(np.float32),
                        intercept=model.intercept_.astype(np.float32), cutoffs=cutoffs.astype(np.float32),
                        examples=xtr.astype(np.float32), labels=ytr)
    (MODEL_DIR / 'validation.json').write_text(json.dumps(stamp, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(stamp, ensure_ascii=False), flush=True)


def main():
    parser = argparse.ArgumentParser(description='本机训练和验证口内照片视图分类')
    parser.add_argument('--data', type=Path, default=PROJECT / 'data')
    args = parser.parse_args()
    train(*collect(training_examples(args.data)))


if __name__ == '__main__':
    main()
