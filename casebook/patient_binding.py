"""Match imported records against the shared library while keeping ambiguous identities separate."""

import hashlib
import re
import unicodedata
import uuid
from collections import defaultdict
from functools import cache

from .store import json_text, search_key


EXCLUDED_ROLES = {'support', 'prediction', 'incomplete'}
PHASES = {'pre': '治疗前', 'post': '治疗后', 'unknown': '阶段待确认'}


def normalize_name(name):
    name = unicodedata.normalize('NFKC', name or '')
    if any(unicodedata.category(char).startswith('C') for char in name):
        return None
    name = ' '.join(name.split())
    return name if 0 < len(name) <= 100 and any(char.isalpha() for char in name) else None


def name_key(name):
    return ''.join(search_key(name).split())


def dicom_patient_hint(dataset, study_uid):
    representations = str(dataset.get('PatientName') or '').split('=')
    preferred = next((value for value in representations[1:2] + representations[:1] + representations[2:]
                      if value.strip('^ ')), '')
    words = [word.strip() for word in preferred.split('^') if word.strip()]
    name = normalize_name(('' if words and all(re.fullmatch(r'[\u3400-\u9fff]+', word) for word in words)
                           else ' ').join(words))
    if not name or name_key(name) in {'anonymous', 'unknown', 'anonymized', 'anonymised',
                                     'anon', 'patient', '匿名', '未知', '未命名'}:
        return None
    issuer = str(dataset.get('IssuerOfPatientID') or '').strip()
    identifier = str(dataset.get('PatientID') or '').strip()
    authority = ['issuer', issuer] if issuer and identifier else ['study', study_uid]
    key = hashlib.sha256(json_text([authority, identifier, name_key(name)]).encode('utf-8')).hexdigest()
    return name, key


def add_patient(db, source_id, source_key, display_name):
    return db.execute("""INSERT INTO patients(patient_id,source_id,source_key,display_name,search_name)
        VALUES(?,?,?,?,?) ON CONFLICT(source_id,source_key) DO UPDATE SET search_name=excluded.search_name
        RETURNING patient_id""", (uuid.uuid4().hex, source_id, source_key, display_name,
                                   search_key(display_name))).fetchone()[0]


def match_patients(db, rows, groups, source_id, selected_id, supplied_name):
    """Return explicit per-file assignments and conflicts for one newly scanned batch."""
    entries = [row for row in rows if row['role'] not in EXCLUDED_ROLES and not row['issue']]
    choices, conflicts = {}, set()

    @cache
    def prior_study(study_uid):
        return db.execute("""SELECT DISTINCT e.patient_id,e.phase FROM dicom_instances d
            JOIN current_manifest m USING(sha256) JOIN encounters e USING(encounter_id)
            WHERE d.study_uid=? AND e.patient_id IS NOT NULL AND m.issue IS NULL
                AND m.role NOT IN ('support','prediction','incomplete')""", (study_uid,)).fetchall()

    @cache
    def prior_pdf(digest):
        return db.execute("""SELECT DISTINCT e.patient_id,e.phase FROM current_manifest m
            JOIN encounters e USING(encounter_id) WHERE m.sha256=? AND m.modality='pdf'
                AND e.patient_id IS NOT NULL AND m.issue IS NULL AND m.role='source'""", (digest,)).fetchall()

    @cache
    def registered(key):
        row = db.execute('SELECT patient_id FROM patient_identifiers WHERE identity_key=?', (key,)).fetchone()
        return row[0] if row else None

    def remember(identity, patient):
        if identity:
            db.execute('INSERT OR IGNORE INTO patient_identifiers VALUES(?,?)', (identity, patient))

    names = set()
    study_identities = defaultdict(set)
    for row in entries:
        if row['study_uid'] and row['identity_key']:
            study_identities[row['study_uid']].add(row['identity_key'])
    for row in entries:
        entry = row['entry_id']
        identity = row['identity_key']
        display_name = row['detected_name']
        if display_name:
            names.add(name_key(display_name))
        elif group_name := groups[entry].label:
            names.add(name_key(group_name))
        if len(study_identities[row['study_uid']]) > 1:
            conflicts.add(entry)
            continue
        prior = []
        if row['study_uid']:
            prior = prior_study(row['study_uid'])
        elif row['modality'] == 'pdf':
            prior = prior_pdf(row['sha256'])
        matches = {item['patient_id'] for item in prior}
        if identity and (known := registered(identity)):
            matches.add(known)
        if len(matches) > 1:
            conflicts.add(entry)
        elif matches:
            patient = next(iter(matches))
            phases = {item['phase'] for item in prior} - {'unknown'}
            choices[entry] = (patient, next(iter(phases)) if len(phases) == 1 else None)

    if selected_id or supplied_name:
        supplied_name = normalize_name(supplied_name)
        if selected_id:
            saved = db.execute('SELECT display_name FROM patients WHERE patient_id=?', (selected_id,)).fetchone()
            if saved is None:
                raise ValueError('所选患者已不存在')
            supplied_name = saved[0]
        if not supplied_name:
            raise ValueError('请输入有效的患者姓名')
        existing = {value[0] for value in choices.values()}
        if len(existing) > 1 or len(names) > 1 or conflicts or (selected_id and existing - {selected_id}):
            raise ValueError('本批资料的患者身份不一致，请按患者拆分或留空自动识别')
        if existing:
            saved_id = next(iter(existing))
            saved_name = db.execute('SELECT display_name FROM patients WHERE patient_id=?', (saved_id,)).fetchone()[0]
            if name_key(saved_name) != name_key(supplied_name) and not selected_id:
                raise ValueError('填写的姓名与总库中已关联的患者不一致，请核对后上传')
            selected_id = saved_id
        elif names - {name_key(supplied_name)}:
            raise ValueError('填写的姓名与资料中的患者姓名不一致，请核对后上传')
        patient = selected_id or add_patient(db, source_id, '@web-patient', supplied_name)
        for row in entries:
            entry = row['entry_id']
            choices[entry] = (patient, choices.get(entry, (None, None))[1])
            remember(row['identity_key'], patient)
        return choices, conflicts

    by_identity = defaultdict(set)
    for row in entries:
        if row['identity_key'] and row['entry_id'] in choices:
            by_identity[row['identity_key']].add(choices[row['entry_id']][0])
    newly_matched = {}
    for row in entries:
        entry, identity = row['entry_id'], row['identity_key']
        if not identity or entry in conflicts:
            continue
        candidates = by_identity[identity]
        if len(candidates) > 1:
            conflicts.add(entry)
            choices.pop(entry, None)
            continue
        if entry not in choices:
            existing = next(iter(candidates)) if candidates else newly_matched.get(identity)
            if existing is None:
                existing = add_patient(db, source_id, '@dicom/' + identity, row['detected_name'])
                newly_matched[identity] = existing
            choices[entry] = (existing, None)
        remember(identity, choices[entry][0])

    linked_groups = defaultdict(set)
    for entry, (patient, _) in choices.items():
        if groups[entry].patient_key:
            linked_groups[groups[entry].patient_key].add(patient)
    for row in entries:
        entry = row['entry_id']
        related = linked_groups[groups[entry].patient_key]
        if entry not in choices and entry not in conflicts:
            if len(related) == 1:
                choices[entry] = (next(iter(related)), None)
            elif len(related) > 1:
                conflicts.add(entry)
    return choices, conflicts
