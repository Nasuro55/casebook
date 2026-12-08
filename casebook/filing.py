"""Record parsed materials and create their named files in the local library."""

from collections import defaultdict
from itertools import islice
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import zipfile

import pydicom

from .asset_analysis import FORMATS, analyse, get_report
from .material_identity import document_fields, filename_fields, material_day, parsed_fields, photo_day, usable_name
from .parsing import block_text, parse_document, parse_fdi_batch
from .patient_binding import add_patient, name_key
from .photo_view import PHOTO_VIEWS, classifier
from .quality import assess
from .store import json_text, search_key


FOLDER = '分类入库'
PATIENT_FOLDER = '按患者归档'
TYPES = {
    'dicom': 'DICOM影像', 'photo': '照片', 'pdf': 'PDF文档', 'office': 'Office文档',
    'model': '三维模型', 'structured': '结构化数据', 'text': '文本', 'other': '其他资料',
}
EXT = {'dicom': '.dcm', 'jpeg': '.jpg', 'mpo': '.mpo', 'stl_binary': '.stl', 'stl_ascii': '.stl',
       'tiff': '.tif', 'ole': '.ole'}
SKIP = {'incomplete', 'support', 'prediction'}
BLOCKING = {'invalid_dicom_header', 'invalid_pdf', 'invalid_image_header', 'incomplete_download', 'unrecognized_format',
            'patient_identity_conflict', 'encounter_date_conflict'}
ROW_SQL = """SELECT m.entry_id,m.batch_id,m.source_id,m.relative_path,m.raw_name,m.sha256,
    m.modality,m.format,m.role,m.issue,m.file_id,m.encounter_id,e.patient_id,e.encounter_date,
    p.display_name AS patient_name,h.display_name AS dicom_name,
    d.study_uid,json_extract(d.geometry_json,'$.StudyDate') AS study_date,
    f.view AS saved_view,f.suggested_view AS saved_suggested_view,f.state AS saved_state,
    f.score AS saved_score,f.evidence_json AS saved_evidence
    FROM current_manifest m LEFT JOIN encounters e USING(encounter_id) LEFT JOIN patients p USING(patient_id)
    LEFT JOIN dicom_instances d USING(sha256) LEFT JOIN dicom_patient_hints h USING(sha256)
    LEFT JOIN material_filing f USING(entry_id)"""


def material_type(modality):
    return 'photo' if modality == 'image' else modality if modality in TYPES else 'other'


def file_stem(name, day):
    cleaned = re.sub(r'[\\/:*?"<>|+]', '_', name).strip(' .')[:65].rstrip(' .')
    if not cleaned:
        raise ValueError('姓名不足以生成文件名')
    return cleaned + '+' + day


def file_suffix(row):
    name = row['format']
    if name in EXT:
        return EXT[name]
    if name in FORMATS or name == 'mpo':
        return '.' + name
    if name == 'unknown':
        return '.bin'
    candidate = Path(row['raw_name']).suffix.lower()
    if re.fullmatch(r'\.[a-z0-9]{1,10}', candidate) and candidate not in ('.exe', '.cmd', '.bat', '.com', '.lnk',
                                                                          '.ps1', '.msi', '.js', '.vbs'):
        return candidate
    return '.bin'


def safe_parent(store, directory, root_name=FOLDER):
    base = store.root / root_name
    relative = PurePosixPath(directory)
    parts = relative.parts
    if relative.is_absolute() or any(part == '..' or re.search(r'[\\:*?"<>|\x00-\x1f]', part) for part in parts):
        raise ValueError('分类入库目录无效')
    for depth in range(len(parts) + 1):
        current = base.joinpath(*parts[:depth])
        if current.is_symlink() or (os.name == 'nt' and current.is_junction()):
            raise ValueError('分类入库目录指向其他位置')
        current.mkdir(exist_ok=True)
    if current.resolve() != current:
        raise ValueError('分类入库目录指向其他位置')
    return current


def file_is_source(target, source, digest, *, target_info=None):
    if target_info is None:
        try:
            target_info = target.lstat()
        except (FileNotFoundError, NotADirectoryError):
            return False
    if not stat.S_ISREG(target_info.st_mode):
        return False
    source_info = source.stat()
    if target_info.st_ino and source_info.st_ino and os.path.samestat(target_info, source_info):
        return True
    if target_info.st_size != source_info.st_size:
        return False
    with target.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest() == digest


def publish_original(source, target):
    """Make a named file without changing the source location or overwriting a file."""
    try:
        os.link(source, target, follow_symlinks=False)
    except FileExistsError:
        raise
    except OSError:
        if shutil.disk_usage(target.parent).free < source.stat().st_size + 64 * 1024**2:
            raise ValueError('目标磁盘空间不足，原件仍在快照库')
        with source.open('rb') as original, target.open('xb') as copy:
            try:
                shutil.copyfileobj(original, copy, length=2 * 1024**2)
                copy.flush()
                os.fsync(copy.fileno())
            except BaseException:
                copy.close()
                target.unlink(missing_ok=True)
                raise
    target.chmod(stat.S_IMODE(target.stat().st_mode) & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))


def ensure_patient_folder(store, db, patient_id, name):
    existing = db.execute('SELECT folder_name FROM patient_folders WHERE patient_id=?', (patient_id,)).fetchone()
    if existing:
        return existing[0]
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]', '_', name).strip(' .')[:65].rstrip(' .') or '患者'
    if re.fullmatch(r'(?i)(CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³])', stem.split('.')[0].rstrip()):
        stem = '患者_' + stem
    short_id = hashlib.sha256(patient_id.encode('utf-8')).hexdigest()[:10]
    folder, ordinal = stem, 1
    while ((store.root / PATIENT_FOLDER / folder).exists()
           or db.execute('SELECT 1 FROM patient_folders WHERE folder_key=?', (search_key(folder),)).fetchone()):
        folder = f'{stem}_{short_id}' if ordinal == 1 else f'{stem}_{short_id}_{ordinal:02d}'
        ordinal += 1
    db.execute('INSERT INTO patient_folders VALUES(?,?,?)', (patient_id, folder, search_key(folder)))
    return folder


def patient_link(store, folder, relative_path, digest, parents=None):
    relative = PurePosixPath(relative_path)
    key = f'{folder}/{relative.parent.as_posix()}'
    parent = parents.get(key) if parents is not None else None
    if parent is None:
        parent = safe_parent(store, key, PATIENT_FOLDER)
        if parents is not None:
            parents[key] = parent
    filename = relative.name
    if not filename or filename in ('.', '..') or re.search(r'[\\/:*?"<>|\x00-\x1f]', filename):
        raise ValueError('患者归档文件名无效')
    target, source = parent / filename, store.object_path(digest)
    try:
        target_info = target.lstat()
    except FileNotFoundError:
        try:
            publish_original(source, target)
            return True
        except FileExistsError:
            target_info = None
    if not file_is_source(target, source, digest, target_info=target_info):
        raise ValueError('患者目录中有同名文件，无法建立归档链接')
    return False


def organize_patient_folders(store, progress=None):
    with store.connect(write=True) as db:
        rows = db.execute("""SELECT DISTINCT n.subject_key,n.relative_path,n.sha256,p.display_name
            FROM current_manifest m JOIN material_filing f USING(entry_id)
            JOIN named_materials n USING(material_id) JOIN patients p ON p.patient_id=n.subject_key
            WHERE f.state='filed' ORDER BY n.subject_key,n.relative_path""").fetchall()
        names = {row['subject_key']: row['display_name'] for row in rows}
        folders = {key: ensure_patient_folder(store, db, key, name) for key, name in names.items()}
    parents = {}
    result = {'folders': len(folders), 'files': len(rows), 'added': 0, 'reused': 0, 'failed': 0}
    for index, row in enumerate(rows, 1):
        try:
            added = patient_link(store, folders[row['subject_key']], row['relative_path'], row['sha256'], parents)
            result['added' if added else 'reused'] += 1
        except (OSError, ValueError):
            result['failed'] += 1
        if progress and (index == len(rows) or index % 500 == 0):
            progress(f'已核对 {index:,} / {len(rows):,} 个按患者归档的文件')
    return result


def file_material(store, db, row, kind, name, day, view, subject):
    directory = TYPES[kind]
    if view:
        directory += '/' + PHOTO_VIEWS[view]
    parent = safe_parent(store, directory)
    source = store.object_path(row['sha256'])
    extension = file_suffix(row)
    saved = db.execute("""SELECT material_id,relative_path FROM named_materials
        WHERE sha256=? AND directory=? AND subject_key=? AND material_date=? AND extension=?""",
        (row['sha256'], directory, subject, day, extension)).fetchone()
    if saved:
        target = store.root / FOLDER / saved['relative_path']
        if target.parent != parent or target.is_symlink():
            raise ValueError('已归档资料的路径与记录不符')
        if not target.exists():
            publish_original(source, target)
        elif not file_is_source(target, source, row['sha256']):
            raise ValueError('分类目录中的同名原件已变化')
        return saved['material_id'], saved['relative_path']

    stem = file_stem(name, day)
    group = search_key(directory + '/' + stem + extension)
    ordinal = db.execute('SELECT coalesce(max(ordinal),0)+1 FROM named_materials WHERE naming_group=?',
                         (group,)).fetchone()[0]
    while True:
        filename = (stem if ordinal == 1 else f'{stem}_{ordinal:03d}') + extension
        relative = directory + '/' + filename
        target = parent / filename
        if not target.exists() and not target.is_symlink():
            try:
                publish_original(source, target)
                break
            except FileExistsError:
                pass
        elif file_is_source(target, source, row['sha256']) and not db.execute(
                'SELECT 1 FROM named_materials WHERE path_key=?', (search_key(relative),)).fetchone():
            break
        ordinal += 1
    material_id = db.execute("""INSERT INTO named_materials(sha256,subject_key,material_date,directory,
        extension,relative_path,path_key,naming_group,ordinal) VALUES(?,?,?,?,?,?,?,?,?) RETURNING material_id""",
        (row['sha256'], subject, day, directory, extension, relative, search_key(relative), group, ordinal)).fetchone()[0]
    return material_id, relative


def latest_pdf_parse(store, digest):
    with store.connect() as db:
        return db.execute("""SELECT p.parse_id,p.markdown,p.blocks_json,p.page_count,p.quality_status,
            p.engine,p.fdi_json,p.raw_sha256 FROM files f JOIN parses p USING(file_id)
            WHERE f.sha256=? AND p.engine IN ('mineru','fdi')
            ORDER BY (p.engine='fdi') DESC,p.parse_id DESC LIMIT 1""", (digest,)).fetchone()


def pdf_result(store, row, automatic, progress=None):
    found = latest_pdf_parse(store, row['sha256'])
    problem = False
    if (not found or found['engine'] != 'fdi') and automatic and row['file_id'] and row['issue'] != 'invalid_pdf':
        try:
            if progress:
                progress('正在识别牙位并使用 MinerU 解析 PDF')
            parse_document(store, row['file_id'], 'fdi')
        except (ValueError, OSError, RuntimeError, zipfile.BadZipFile):
            if not found:
                try:
                    parse_document(store, row['file_id'], 'mineru')
                except (ValueError, OSError, RuntimeError, zipfile.BadZipFile):
                    problem = True
        found = latest_pdf_parse(store, row['sha256'])
    if found:
        blocks = json.loads(found['blocks_json'])
        if found['quality_status'] == 'unverified':
            quality = assess(blocks, found['markdown'], json.loads(found['fdi_json'] or 'null'),
                             found['page_count'], found['engine'])
            with store.connect(write=True) as db:
                db.execute('UPDATE parses SET quality_status=?,quality_json=? WHERE parse_id=?',
                           (quality['status'], json_text(quality), found['parse_id']))
        texts = [block_text(block) for block in blocks[:130] if block.get('page_idx', 0) < 3]
        names, days = document_fields(texts)
        if not names or not days:
            report = get_report(store, row['sha256'], 'pdf', limit=12)
            if report:
                native_names, native_days = document_fields(b['text'] for b in report['records'] if b.get('text'))
                names = names or native_names
                days = days or native_days
        return found['parse_id'], names, days, False
    report = get_report(store, row['sha256'], 'pdf', limit=12)
    names, days = document_fields(b['text'] for b in report['records'] if b.get('text')) if report else (set(), set())
    return None, names, days, problem


def from_evidence(row, batch_name, batch_day, printed_names, printed_days, capture_day):
    file_name, file_day = filename_fields(row['relative_path'])
    linked_name = usable_name(row['patient_name'])
    header_name = usable_name(row['dicom_name'])
    header_day = material_day(row['study_date'])
    linked_day = material_day(row['encounter_date'])
    printed_name = next(iter(printed_names)) if len(printed_names) == 1 else None
    printed_day = next(iter(printed_days)) if len(printed_days) == 1 else None
    names = [(v, k) for v, k in [(file_name, 'filename'), (header_name, 'dicom'), (printed_name, 'document'),
             (linked_name, 'database'), (batch_name, 'input')] if v]
    days = [(v, k) for v, k in [(header_day, 'dicom'), (printed_day, 'document'), (file_day, 'filename'),
             (linked_day, 'database'), (capture_day, 'exif'), (batch_day, 'input')] if v]
    reasons = []
    explicit_names = {name_key(v) for v, k in names if k != 'input'}
    if len(printed_names) > 1 or len(explicit_names) > 1:
        reasons.append('name_conflict')
    explicit_days = {v for v, k in days if k in ('dicom', 'document', 'filename')}
    if len(printed_days) > 1 or len(explicit_days) > 1:
        reasons.append('date_conflict')
    name, name_source = names[0] if names else (None, None)
    day, day_source = days[0] if days else (None, None)
    if not name:
        reasons.append('missing_name')
    if not day:
        reasons.append('missing_date')
    if row['issue'] in BLOCKING:
        reasons.append(row['issue'])
    return name, day, reasons, {'name': name_source, 'date': day_source}


def filed_original(db, digest, name):
    if not name:
        return None
    matches = {(name_key(row['patient_name']), row['material_date'], row['subject_key']) for row in db.execute(
        """SELECT DISTINCT f.patient_name,f.material_date,n.subject_key
           FROM current_manifest m JOIN material_filing f USING(entry_id) JOIN named_materials n USING(material_id)
           JOIN patients p ON p.patient_id=n.subject_key
           WHERE m.sha256=? AND f.state='filed' AND f.patient_name IS NOT NULL AND f.material_date IS NOT NULL""",
        (digest,))}
    if len(matches) == 1:
        known_name, day, patient = next(iter(matches))
        if known_name == name_key(name):
            return day, patient
    return None


def persist(store, db, row, name, day, decision, parse_id, reasons, evidence):
    kind = material_type(row['modality'])
    view = decision.get('view')
    material = None
    if not reasons:
        patient = row['patient_id'] if row['patient_name'] and name_key(row['patient_name']) == name_key(name) else None
        if not patient:
            prior = filed_original(db, row['sha256'], name)
            if prior and prior[0] == day:
                patient = prior[1]
        if not patient:
            patient = add_patient(db, row['source_id'], '@filing/' + name_key(name), name)
        material, relative = file_material(store, db, row, kind, name, day, view, patient)
        patient_name = db.execute('SELECT display_name FROM patients WHERE patient_id=?', (patient,)).fetchone()[0]
        folder = ensure_patient_folder(store, db, patient, patient_name)
        patient_link(store, folder, relative, row['sha256'])
        if row['patient_id'] != patient or material_day(row['encounter_date']) != day:
            key = f'@filing/{patient}/{day}'
            encounter = db.execute("""INSERT INTO encounters(source_id,group_key,patient_id,phase,encounter_date)
                VALUES(?,?,?,'unknown',?) ON CONFLICT(source_id,group_key) DO UPDATE SET patient_id=excluded.patient_id
                RETURNING encounter_id""", (row['source_id'], key, patient, day)).fetchone()[0]
            db.execute('UPDATE manifest_entries SET encounter_id=? WHERE entry_id=?', (encounter, row['entry_id']))
            if row['file_id']:
                db.execute('UPDATE files SET encounter_id=? WHERE file_id=?', (encounter, row['file_id']))
    status = 'filed' if material else 'pending'
    db.execute("""INSERT INTO material_filing(entry_id,material_id,type,view,suggested_view,
        score,patient_name,material_date,parse_id,state,reasons_json,evidence_json,filed_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,CASE WHEN ?='filed' THEN CURRENT_TIMESTAMP END) ON CONFLICT(entry_id) DO UPDATE SET
        material_id=excluded.material_id,type=excluded.type,view=excluded.view,suggested_view=excluded.suggested_view,
        score=excluded.score,patient_name=excluded.patient_name,material_date=excluded.material_date,
        parse_id=excluded.parse_id,state=excluded.state,reasons_json=excluded.reasons_json,evidence_json=excluded.evidence_json,
        filed_at=coalesce(material_filing.filed_at,excluded.filed_at),
        updated_at=CURRENT_TIMESTAMP""", (row['entry_id'], material, kind, view, decision.get('suggested_view'),
        decision.get('score'), name, day, parse_id, status, json_text(reasons), json_text(evidence), status))
    return status


def recover_study_day(store, study_uid):
    # Older catalogues did not always record StudyDate. Use concordant headers of the same study.
    with store.connect() as db:
        rows = list(db.execute("""SELECT sha256 FROM dicom_instances WHERE study_uid=?
                                  ORDER BY series_uid,instance_number LIMIT 6""", (study_uid,)))
    days = set()
    for (digest,) in rows:
        try:
            header = pydicom.dcmread(store.object_path(digest), force=True, stop_before_pixels=True,
                                    specific_tags=['StudyDate','StudyInstanceUID'])
        except (OSError, ValueError, EOFError):
            continue
        if str(header.get('StudyInstanceUID', '')) == study_uid:
            if day := material_day(header.get('StudyDate')):
                days.add(day)
    return next(iter(days)) if len(days) == 1 else None


def photo_decisions(store, rows, deep):
    candidates, decisions = defaultdict(list), {}
    for row in rows:
        if row['modality'] != 'image' or row['role'] in SKIP:
            continue
        if row['saved_view']:
            evidence = json.loads(row['saved_evidence'] or '{}')
            decisions[row['entry_id']] = {'view': row['saved_view'], 'decision': evidence.get('view', 'previous'),
                                            'score': row['saved_score'], 'model': evidence.get('model')}
        else:
            candidates[row['sha256']].append(row)
    if not candidates or not deep:
        return decisions
    model = classifier()
    if not model:
        return decisions
    revision = getattr(model, 'revision', None)
    digests = []
    for digest, originals in candidates.items():
        previous = None
        if revision:
            for original in originals:
                evidence = json.loads(original['saved_evidence'] or '{}')
                if evidence.get('view') == 'uncertain' and evidence.get('photo_model_revision') == revision:
                    previous = {'view': None, 'decision': 'uncertain', 'model': evidence.get('model'),
                                'score': original['saved_score'], 'suggested_view': original['saved_suggested_view'],
                                'revision': revision}
                    break
        if previous and photo_matches_digest(store.object_path(digest), digest):
            for original in originals:
                decisions[original['entry_id']] = previous
        else:
            digests.append(digest)
    for cursor in range(0, len(digests), 12):
        subset = digests[cursor:cursor + 12]
        result = model.predict_many([store.object_path(digest) for digest in subset])
        for digest, decision in zip(subset, result):
            if revision and decision.get('decision') == 'uncertain' and photo_matches_digest(store.object_path(digest), digest):
                decision = {**decision, 'revision': revision}
            for original in candidates[digest]:
                decisions[original['entry_id']] = decision
    return decisions


def photo_matches_digest(path, digest):
    try:
        with path.open('rb') as stream:
            return hashlib.file_digest(stream, 'sha256').hexdigest() == digest
    except OSError:
        return False


def prepare_materials(store, batch_id=None, *, name=None, day=None, deep=True, photos=True, ocr=True,
                      progress=None, unregistered_only=False):
    with store.connect() as db:
        rows = db.execute(ROW_SQL + """ WHERE m.node_kind='file' AND m.sha256 IS NOT NULL
            AND (? IS NULL OR m.batch_id=?) AND coalesce(f.state,'')!='filed'
            AND (?=0 OR f.entry_id IS NULL) ORDER BY m.entry_id""",
            (batch_id, batch_id, unregistered_only)).fetchall()
    total, checked = len(rows), 0
    counts = {'filed': 0, 'pending': 0, 'skipped': 0}
    iterator = iter(rows)
    pdf_cache, study_dates, original_dates = {}, {}, {}
    while group := list(islice(iterator, 96)):
        decisions = photo_decisions(store, group, photos)
        fresh_pdfs = {}
        if ocr:
            for row in group:
                digest = row['sha256']
                if (row['format'] == 'pdf' and row['file_id'] and row['issue'] != 'invalid_pdf'
                        and row['role'] not in SKIP and digest not in pdf_cache and digest not in fresh_pdfs):
                    existing = latest_pdf_parse(store, digest)
                    if not existing or existing['engine'] != 'fdi':
                        fresh_pdfs[digest] = row['file_id']
        file_ids = list(fresh_pdfs.values())
        for offset in range(0, len(file_ids), 4):
            parse_fdi_batch(store, file_ids[offset:offset + 4], progress)
        staged = []
        for row in group:
            if row['role'] in SKIP or row['format'] in ('windows_executable', 'partial_download'):
                counts['skipped'] += 1
                continue
            if not deep and row['study_uid'] and not (row['study_date'] or row['encounter_date']):
                study_uid = row['study_uid']
                if study_uid not in study_dates:
                    study_dates[study_uid] = recover_study_day(store, study_uid)
                row = {**dict(row), 'study_date': study_dates[study_uid]}
            path = store.object_path(row['sha256'])
            if deep and row['format'] in FORMATS and row['format'] != 'pdf':
                analyse(store, row['sha256'], row['format'])
            parse_id, names, days, parse_issue = None, set(), set(), False
            if row['format'] == 'pdf':
                if deep:
                    analyse(store, row['sha256'], 'pdf')
                if row['sha256'] not in pdf_cache:
                    pdf_cache[row['sha256']] = pdf_result(store, row, ocr, progress)
                parse_id, names, days, parse_issue = pdf_cache[row['sha256']]
            elif deep and row['modality'] in ('office', 'structured', 'text'):
                report = get_report(store, row['sha256'], row['format'], limit=80)
                if report:
                    names, days = parsed_fields(report['records'], row['format'])
            photo = row['modality'] == 'image'
            selected = decisions.get(row['entry_id'], {})
            captured = photo_day(path) if photo and not row['encounter_date'] else None
            who, effective_day, reasons, evidence = from_evidence(row, name, day, names, days, captured)
            if who and evidence['date'] in (None, 'input') and not any('conflict' in issue for issue in reasons):
                identity = (row['sha256'], name_key(who))
                if identity not in original_dates:
                    with store.connect() as db:
                        original_dates[identity] = filed_original(db, row['sha256'], who)
                if prior := original_dates[identity]:
                    effective_day = prior[0]
                    evidence['date'] = 'original'
                    if 'missing_date' in reasons:
                        reasons.remove('missing_date')
            if photo and not selected.get('view'):
                reasons.append('photo_view')
            if row['format'] == 'pdf' and ocr and not parse_id:
                reasons.append('mineru_failed' if parse_issue else 'mineru_pending')
            if not path.is_file():
                reasons.append('missing_original')
            if selected:
                evidence['view'] = selected.get('decision')
                if selected.get('model'):
                    evidence['model'] = selected['model']
                if selected.get('revision'):
                    evidence['photo_model_revision'] = selected['revision']
            staged.append((row, who, effective_day, selected, parse_id, list(dict.fromkeys(reasons)), evidence))
        with store.connect(write=True) as db:
            for args in staged:
                current = db.execute('SELECT state FROM material_filing WHERE entry_id=?',
                                     (args[0]['entry_id'],)).fetchone()
                if current and current['state'] == 'filed':
                    continue
                try:
                    db.execute('SAVEPOINT file_material')
                    state = persist(store, db, *args)
                    db.execute('RELEASE file_material')
                except (OSError, ValueError):
                    db.execute('ROLLBACK TO file_material')
                    db.execute('RELEASE file_material')
                    logging.info('Named material could not be written (entry %s)', args[0]['entry_id'])
                    row, who, effective_day, selected, parse_id, reasons, evidence = args
                    state = persist(store, db, row, who, effective_day, selected, parse_id,
                                    [*reasons, 'storage_error'], evidence)
                counts[state] += 1
        checked += len(group)
        if progress:
            progress(f'已处理 {checked:,}/{total:,} 条原件记录')
    return counts


def complete_material(store, entry_id, name, day, view=None):
    day, name = material_day(day), usable_name(name)
    if not name or not day:
        raise ValueError('请输入有效的人名和资料日期')
    with store.connect(write=True) as db:
        row = db.execute(ROW_SQL + ' WHERE m.entry_id=? AND m.node_kind=\'file\' AND m.sha256 IS NOT NULL',
                         (entry_id,)).fetchone()
        if not row or row['role'] in SKIP or row['format'] in ('windows_executable', 'partial_download'):
            raise ValueError('找不到可归档的原件')
        if row['saved_state'] == 'filed':
            return
        view = view or row['saved_view']
        if row['modality'] == 'image' and view not in PHOTO_VIEWS:
            raise ValueError('请选择照片的实际视图或其他图像')
        if row['modality'] != 'image':
            view = None
        prior = db.execute('SELECT parse_id,reasons_json FROM material_filing WHERE entry_id=?', (entry_id,)).fetchone()
        if row['issue'] in ('invalid_pdf', 'invalid_dicom_header', 'invalid_image_header'):
            raise ValueError('文件解析失败，请用可打开的原件重新导入')
        if prior and set(json.loads(prior['reasons_json'])) & {'mineru_failed', 'mineru_pending'}:
            raise ValueError('请先重试本批 PDF 解析')
        evidence = {'name': 'confirmed', 'date': 'confirmed'}
        if view:
            evidence['view'] = 'confirmed'
        persist(store, db, row, name, day, {'view': view}, prior['parse_id'] if prior else None, [], evidence)
