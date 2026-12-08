import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path, PurePosixPath

from .store import Store, search_key



PHASE = re.compile(r'^(.*?)治疗([前后])(.*)$')
DATE = re.compile(r'(?<!\d)(\d{4})[-_.年](\d{1,2})[-_.月](\d{1,2})(?!\d)')

def archive_path(name: str, *, root_entry: bool = False) -> str:
    name = name.replace('\\', '/').rstrip('/')
    if name.startswith('/') or ':' in name or any(ord(c) < 32 for c in name):
        raise ValueError('压缩包包含不安全的成员路径')
    while name.startswith('./'):
        name = name[2:]
    if root_entry and name == '.':
        return ''
    if not name or any(part in ('', '.', '..') for part in name.split('/')):
        raise ValueError('压缩包包含不安全的成员路径')
    return name



def stage_of(component: str) -> tuple[str, str, str | None] | None:
    match = PHASE.fullmatch(component)
    if match is None:
        return None
    label, phase, tail = match.groups()
    timestamp = DATE.search(tail)
    suffix = tail.strip(' _-—\u3000')
    if suffix.startswith(('前', '后')) or (suffix and timestamp is None and not re.fullmatch(r'[（(]\d+[）)]', suffix)):
        return None
    day = None
    if timestamp:
        try:
            day = date(*(int(v) for v in timestamp.groups())).isoformat()
        except ValueError:
            pass
    return label.strip(' _-—\u3000'), 'pre' if phase == '前' else 'post', day


def patient_folder(parent: str, label: str) -> bool:
    parent = search_key(parent)
    label = search_key(label)
    return bool(label and (parent == label or parent.startswith(tuple(label + c for c in ' ([（_-'))))


@dataclass(frozen=True)
class Group:
    key: str
    patient_key: str | None
    label: str | None
    phase: str = 'unknown'
    day: str | None = None


def identify(name: str, known_folders: dict[tuple[str, ...], str]) -> Group:
    parts = tuple(name.split('/'))
    unnamed_stage = None
    for i, part in enumerate(parts[:-1]):
        if stage := stage_of(part):
            label, phase, day = stage
            parent = parts[:i]
            folder_label = known_folders.get(parent)
            if not label and not folder_label:
                unnamed_stage = phase, day
                continue
            if folder_label and (not label or patient_folder(parent[-1], label)):
                label, patient_path = folder_label, parent
            else:
                patient_path = (*parent, label) if label else ()
            return Group('/'.join(parts[:i + 1]), '/'.join(patient_path) or None, label or None, phase, day)

    for end in range(len(parts) - 1, 0, -1):
        if label := known_folders.get(parts[:end]):
            return Group('/'.join(parts[:end]) + '/@unknown', '/'.join(parts[:end]), label)

    stem = PurePosixPath(parts[-1]).stem
    if (stage := stage_of(stem)) and stage[0]:
        label, phase, day = stage
        patient = '/'.join((*parts[:-1], label))
        key = f'{patient}/@{phase}/{day or "undated"}'
        return Group(key, patient, label, phase, day)
    if unnamed_stage:
        return Group('/'.join(parts[:-1]) + '/@unassigned', None, None, *unnamed_stage)
    return Group('/'.join(parts[:-1]) + '/@unassigned', None, None)


def folder_labels(names: list[str]) -> dict[tuple[str, ...], str]:
    labels = {}
    for name in names:
        parts = tuple(name.split('/'))
        for i, part in enumerate(parts[1:-1], start=1):
            if (stage := stage_of(part)) and patient_folder(parts[i - 1], stage[0]):
                labels[parts[:i]] = stage[0]
    return labels



def ingest(store: Store, source: Path, *, zip_encoding: str | None = None, patient_id: str | None = None) -> dict:
    from .intake import import_source

    return import_source(store, source, zip_encoding=zip_encoding, patient_id=patient_id)



def assign_encounter(store: Store, encounter_id: int, patient_id: str) -> dict:
    with store.connect(write=True) as db:
        if db.execute('SELECT 1 FROM patients WHERE patient_id = ?', (patient_id,)).fetchone() is None:
            raise ValueError('找不到指定的患者 ID')
        row = db.execute('UPDATE encounters SET patient_id = ? WHERE encounter_id = ? RETURNING encounter_id, patient_id',
                         (patient_id, encounter_id)).fetchone()
        if row is None:
            raise ValueError('找不到此就诊记录 ID')
        return dict(row)
