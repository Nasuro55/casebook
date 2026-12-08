import hashlib
import json
import os
import stat
import tarfile
import zipfile
from pathlib import Path

from .archives import open_tar_stream


SCAN_ISSUES = ('directory_unreadable', 'stat_failed', 'source_read_failed', 'source_changed', 'damaged_archive',
               'archive_depth_limit', 'entry_limit', 'encrypted_member', 'archive_byte_limit', 'member_read_failed',
               'archive_adapter_needed', 'archive_directory_limit', 'unsafe_path', 'special_or_link')


def token(*parts):
    return hashlib.sha256('\0'.join(map(str, parts)).encode('utf-8')).hexdigest()


def batches(store):
    with store.connect() as db:
        return [dict(r) for r in db.execute("""SELECT b.batch_id,b.source_id,b.started_at,b.finished_at,
            b.status,b.discovered,b.error_code,coalesce(h.batch_id=b.batch_id,0) AS active FROM import_batches b
            LEFT JOIN inventory_heads h ON h.source_id=b.source_id ORDER BY b.batch_id DESC LIMIT 100""")]


def batch_report(store, batch_id):
    with store.connect() as db:
        row = db.execute("""SELECT b.batch_id,b.source_id,b.status,b.discovered,b.error_code,
            b.started_at,b.finished_at,EXISTS(SELECT 1 FROM inventory_heads h WHERE h.batch_id=b.batch_id) AS active
            FROM import_batches b WHERE b.batch_id=?""", (batch_id,)).fetchone()
        if not row:
            raise ValueError('找不到此批次')
        counts = db.execute("""SELECT count(*) entries, count(*) FILTER(WHERE node_kind='directory') directories,
            count(*) FILTER(WHERE node_kind='archive') archives, count(*) FILTER(WHERE node_kind='file') regular_files,
            count(*) FILTER(WHERE node_kind='file' AND sha256 IS NOT NULL) archived_files,
            count(DISTINCT CASE WHEN node_kind='file' THEN sha256 END) distinct_file_objects,
            count(*) FILTER(WHERE issue IS NOT NULL) flagged_entries
            FROM manifest_entries WHERE batch_id=?""", (batch_id,)).fetchone()
        files = dict(db.execute("""SELECT modality,count(*) FROM manifest_entries
            WHERE batch_id=? AND node_kind='file' GROUP BY modality""", (batch_id,)))
        issues = dict(db.execute("""SELECT issue,count(*) FROM manifest_entries
            WHERE batch_id=? AND issue IS NOT NULL GROUP BY issue""", (batch_id,)))
    return {**dict(row), **dict(counts), 'active': bool(row['active']), 'files': files, 'issues': issues}


def verify_received_batch(store, batch_id, expected):
    """Check the committed upload ledger. The scanner has already hashed every object it wrote."""
    with store.connect() as db:
        received = {row['relative_path']: (row['declared_bytes'], row['sha256']) for row in db.execute(
            'SELECT relative_path,declared_bytes,sha256 FROM manifest_entries WHERE batch_id=? AND source_stamp IS NOT NULL',
            (batch_id,))}
        if received != expected:
            return False
        objects = db.execute("""SELECT DISTINCT m.sha256,m.declared_bytes,o.size_bytes
            FROM manifest_entries m LEFT JOIN original_objects o USING(sha256)
            WHERE m.batch_id=? AND m.sha256 IS NOT NULL""", (batch_id,)).fetchall()
    for digest, declared, saved in objects:
        try:
            if declared != saved or store.object_path(digest).stat().st_size != saved:
                return False
        except OSError:
            return False
    return True


def intake_inventory(store, batch_id):
    with store.connect() as db:
        counts = dict(db.execute("""SELECT
            count(*) FILTER (WHERE node_kind='archive') AS archives,
            count(*) FILTER (WHERE node_kind='file' AND sha256 IS NOT NULL) AS files,
            count(*) FILTER (WHERE f.state='filed') AS filed,
            count(*) FILTER (WHERE f.state='pending') AS pending
            FROM manifest_entries m LEFT JOIN material_filing f USING(entry_id) WHERE m.batch_id=?""", (batch_id,)).fetchone())
        placeholders = ','.join('?' for _ in SCAN_ISSUES)
        conditions = f"""FROM manifest_entries WHERE batch_id=? AND
            (issue IN ({placeholders}) OR (node_kind IN ('file','archive') AND sha256 IS NULL))"""
        params = (batch_id, *SCAN_ISSUES)
        counts['unreadable'] = db.execute('SELECT count(*) ' + conditions, params).fetchone()[0]
        counts['issues'] = [dict(row) for row in db.execute("""SELECT relative_path AS path,
            coalesce(issue,'missing_original') AS reason """ + conditions + ' ORDER BY entry_id LIMIT 30', params)]
    return counts


def batch_summary(store, batch_id):
    report = batch_report(store, batch_id)
    with store.connect() as db:
        params = (batch_id,)
        patient_counts = dict(db.execute("""SELECT count(DISTINCT e.patient_id) AS patient_candidates,
            count(DISTINCT CASE WHEN e.patient_id IS NOT NULL THEN e.encounter_id END) AS assigned_encounters,
            count(*) FILTER(WHERE m.node_kind='file' AND e.patient_id IS NULL) AS files_without_patient,
            count(*) FILTER(WHERE m.role='prediction') AS prediction_files
            FROM current_manifest m LEFT JOIN encounters e USING(encounter_id)
            WHERE m.batch_id=?""", params).fetchone())
        formats = dict(db.execute("""SELECT format,count(*) FROM current_manifest
            WHERE batch_id=? AND node_kind='file' GROUP BY format ORDER BY count(*) DESC""", params))
        series_count = db.execute("""SELECT count(*) FROM (SELECT m.encounter_id,d.study_uid,d.series_uid,d.modality
            FROM current_manifest m JOIN dicom_instances d USING(sha256)
            WHERE m.batch_id=? AND m.node_kind='file' AND m.format='dicom' AND m.role!='incomplete'
            GROUP BY m.encounter_id,d.study_uid,d.series_uid,d.modality)""", params).fetchone()[0]
        fields = db.execute("""SELECT count(*) FROM manifest_entries m JOIN current_source_fields f USING(entry_id)
            WHERE m.batch_id=?""", params).fetchone()[0]
    return {'active_sources': int(report['active']), 'import_batches': 1,
            'file_occurrences': report['regular_files'], 'archived_files': report['archived_files'],
            'distinct_file_objects': report['distinct_file_objects'], 'flagged_entries': report['flagged_entries'],
            'dicom_series_groups': series_count, 'unreviewed_source_fields': fields, 'formats': formats,
            'issues': report['issues'], **patient_counts}


def batch_patients(store, batch_id):
    with store.connect() as db:
        return [dict(row) for row in db.execute("""SELECT p.patient_id,p.display_name,count(*) AS files
            FROM current_manifest m JOIN encounters e USING(encounter_id) JOIN patients p USING(patient_id)
            WHERE m.batch_id=? AND m.node_kind='file' GROUP BY p.patient_id ORDER BY p.search_name,p.patient_id""",
            (batch_id,))]


def summary(store, *, batch_id=None):
    if batch_id is not None:
        return batch_summary(store, batch_id)
    with store.connect() as db:
        result = dict(db.execute("""SELECT
            (SELECT count(*) FROM inventory_heads) AS active_sources,
            (SELECT count(*) FROM import_batches) AS import_batches,
            count(*) FILTER(WHERE node_kind='file') AS file_occurrences,
            count(*) FILTER(WHERE node_kind='file' AND sha256 IS NOT NULL) AS archived_files,
            count(DISTINCT CASE WHEN node_kind='file' THEN sha256 END) AS distinct_file_objects,
            count(*) FILTER(WHERE issue IS NOT NULL) AS flagged_entries,
            (SELECT count(*) FROM current_dicom_series) AS dicom_series_groups,
            (SELECT count(*) FROM current_source_fields) AS unreviewed_source_fields
            FROM current_manifest""").fetchone())
        result['formats'] = dict(db.execute("""SELECT format,count(*) FROM current_manifest
            WHERE node_kind='file' GROUP BY format ORDER BY count(*) DESC"""))
        result['issues'] = dict(db.execute("""SELECT issue,count(*) FROM current_manifest
            WHERE issue IS NOT NULL GROUP BY issue"""))
        result.update(dict(db.execute("""SELECT count(DISTINCT e.patient_id) AS patient_candidates,
            count(DISTINCT CASE WHEN e.patient_id IS NOT NULL THEN e.encounter_id END) AS assigned_encounters,
            count(*) FILTER(WHERE m.node_kind='file' AND e.patient_id IS NULL) AS files_without_patient,
            count(*) FILTER(WHERE m.role='prediction') AS prediction_files
            FROM current_manifest m LEFT JOIN encounters e USING(encounter_id)""").fetchone()))
        return result


def patients(store, *, after='', limit=20):
    with store.connect() as db:
        return [dict(r) for r in db.execute("""SELECT p.patient_id,p.source_id,
            count(DISTINCT e.encounter_id) AS encounters,count(*) AS assets FROM patients p
            JOIN encounters e USING(patient_id) JOIN current_manifest m USING(encounter_id)
            WHERE p.patient_id>? AND m.node_kind='file' GROUP BY p.patient_id
            ORDER BY p.patient_id LIMIT ?""", (after, max(1,min(100,limit))))]


def series(store, encounter_id):
    with store.connect() as db:
        rows = db.execute("""SELECT m.source_id,m.encounter_id,d.study_uid,d.series_uid,d.modality,
            count(*) AS file_occurrences,count(DISTINCT d.instance_uid) AS instances,
            count(DISTINCT d.sha256) AS distinct_objects,count(DISTINCT d.rows||'x'||d.columns) AS matrix_sizes,
            count(*) FILTER(WHERE json_type(d.geometry_json,'$.ImagePositionPatient') IS NOT NULL AND
              json_type(d.geometry_json,'$.ImageOrientationPatient') IS NOT NULL) AS with_orientation_and_position
            FROM current_manifest m JOIN dicom_instances d USING(sha256)
            WHERE m.encounter_id=? AND m.format='dicom' AND m.role!='incomplete'
            GROUP BY m.source_id,m.encounter_id,d.study_uid,d.series_uid,d.modality
            ORDER BY d.study_uid,d.series_uid,d.modality""", (encounter_id,))
        result = []
        for row in rows:
            item = dict(row)
            study, uid = item.pop('study_uid'), item.pop('series_uid')
            item['study_id'] = token(item['source_id'], encounter_id, study)
            item['series_id'] = token(item['source_id'], encounter_id, study, uid)
            result.append(item)
        return result


def source_values(store, entry_id):
    with store.connect() as db:
        rows = db.execute("""SELECT f.json_pointer,f.field,f.value_json,m.sha256 FROM manifest_entries m
            JOIN source_fields f USING(sha256) WHERE m.entry_id=? AND m.role='case_export' ORDER BY f.json_pointer""",
            (entry_id,))
        return [{'entry_id': entry_id, 'sha256': r['sha256'], 'pointer': r['json_pointer'], 'field': r['field'],
                 'value': json.loads(r['value_json']), 'status': 'source_unreviewed'} for r in rows]


def list_assets(store, *, batch_id=None, encounter_id=None, modality=None, issues_only=False, after=0, limit=30):
    filters = ['m.entry_id>?']
    values = [after]
    if batch_id is None:
        filters.append('m.batch_id IN (SELECT batch_id FROM inventory_heads)')
    else:
        filters.append('m.batch_id=?')
        values.append(batch_id)
    if encounter_id is not None:
        filters.append('m.encounter_id=?')
        values.append(encounter_id)
    if modality:
        filters.append('m.modality=?')
        values.append(modality)
    filters.append('m.issue IS NOT NULL' if issues_only else "m.node_kind IN ('file','archive')")
    with store.connect() as db:
        return [dict(r) for r in db.execute("""SELECT m.entry_id,m.batch_id,m.encounter_id,m.file_id,
            m.node_kind,m.modality,m.format,m.role,m.parse_state,m.declared_bytes,m.sha256,m.issue
            FROM manifest_entries m WHERE """ + ' AND '.join(filters) + ' ORDER BY m.entry_id LIMIT ?',
            (*values, max(1, min(100, limit))))]


def asset(store, entry_id, *, local=False, batch_id=None):
    with store.connect() as db:
        row = db.execute("""SELECT m.*,b.source_id,b.location,e.patient_id,e.phase,e.encounter_date,
            p.display_name AS patient_name FROM manifest_entries m
            JOIN import_batches b USING(batch_id) LEFT JOIN encounters e ON e.encounter_id=m.encounter_id
            LEFT JOIN patients p ON p.patient_id=e.patient_id
            WHERE m.entry_id=? AND (? IS NULL OR m.batch_id=?)""", (entry_id, batch_id, batch_id)).fetchone()
        if not row:
            raise ValueError('找不到此文件台账编号')
        result = dict(row)
        result['metadata'] = json.loads(result.pop('metadata_json'))
        for k in ('raw_name','relative_path','location','source_stamp','patient_name'):
            if not local:
                result.pop(k)
        if local and row['sha256']:
            result['snapshot'] = str(store.object_path(row['sha256']))
        if row['format'] == 'dicom':
            header = db.execute('SELECT * FROM dicom_instances WHERE sha256=?', (row['sha256'],)).fetchone()
            if header:
                scope = (row['source_id'], row['encounter_id'], header['study_uid'])
                result['study_id'] = token(*scope)
                result['series_id'] = token(*scope, header['series_uid'])
                if local:
                    details = dict(header)
                    details.pop('sha256')
                    details['geometry'] = json.loads(details.pop('geometry_json'))
                    result['dicom_header'] = details
        return result


def dicom_members(store, item, batch_id=None, *, with_quality=False):
    details = item.get('dicom_header')
    if not details:
        raise ValueError('此文件没有可查询的 DICOM 序列')
    params = {'study': details['study_uid'], 'series': details['series_uid'], 'batch': batch_id,
              'patient': item['patient_id'], 'encounter': item['encounter_id'], 'source': item['source_id']}
    with store.connect() as db:
        rows = db.execute("""SELECT m.entry_id,d.sha256,d.instance_uid,d.instance_number,d.frames,d.geometry_json,
            d.rows,d.columns,d.modality
            FROM dicom_instances d JOIN current_manifest m USING(sha256)
            LEFT JOIN encounters e ON e.encounter_id=m.encounter_id
            WHERE d.study_uid=:study AND d.series_uid=:series
                AND (:batch IS NULL OR m.batch_id=:batch) AND m.role!='incomplete'
                AND ((:patient IS NOT NULL AND e.patient_id=:patient)
                    OR (m.source_id=:source AND m.encounter_id IS :encounter))
            ORDER BY m.entry_id""", params).fetchall()
    instances = {}
    for row in rows:
        if row['entry_id'] == item['entry_id'] or row['instance_uid'] not in instances:
            instances[row['instance_uid']] = row
    direction = details['geometry'].get('ImageOrientationPatient')
    normal = (direction[1]*direction[5]-direction[2]*direction[4],
              direction[2]*direction[3]-direction[0]*direction[5],
              direction[0]*direction[4]-direction[1]*direction[3]) if direction else None
    positions = {uid: json.loads(row['geometry_json']).get('ImagePositionPatient')
                 for uid, row in instances.items()}
    geometry_order = normal and any(normal) and all(positions.values())

    def order(row):
        position = positions[row['instance_uid']]
        depth = sum(a * b for a, b in zip(normal, position)) if geometry_order else 0
        return (depth, row['instance_number'] if row['instance_number'] is not None else float('inf'), row['entry_id'])

    ordered = [{'entry_id': row['entry_id'], 'frames': row['frames'] or 1, 'instance_number': row['instance_number']}
               for row in sorted(instances.values(), key=order)]
    if with_quality:
        from .dicom_quality import series_quality
        return ordered, series_quality(rows)
    return ordered


def reconcile_sources(db, hashes, batch_id=None):
    reports = []
    for source in db.execute("""SELECT b.batch_id,b.source_id,b.location,s.kind FROM inventory_heads h
            JOIN import_batches b USING(batch_id) JOIN sources s ON s.source_id=h.source_id
            WHERE s.source_key NOT LIKE 'merge:%' AND (? IS NULL OR b.batch_id=?)
            ORDER BY b.source_id""", (batch_id, batch_id)):
        root = Path(source['location'])
        report = {'source_id': source['source_id'], 'batch_id': source['batch_id'], 'observed_files': 0,
                  'missing': 0, 'unexpected': 0, 'changed': 0, 'read_errors': 0, 'source_hashes_checked': 0}
        if source['kind']=='directory':
            expected = {r['relative_path']: r for r in db.execute("""SELECT relative_path,declared_bytes,
                source_stamp,sha256 FROM manifest_entries WHERE batch_id=? AND source_stamp IS NOT NULL""",
                (source['batch_id'],))}
            def failed(_):
                report['read_errors'] += 1
            for current, dirs, names in os.walk(root, onerror=failed):
                directory = Path(current)
                dirs[:] = [d for d in dirs if not (directory/d).is_symlink() and not (directory/d).is_junction()]
                for name in names:
                    path = directory/name
                    try:
                        st = path.lstat()
                        if (not stat.S_ISREG(st.st_mode) or
                                getattr(st,'st_file_attributes',0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                            continue
                        report['observed_files'] += 1
                        row = expected.pop(path.relative_to(root).as_posix(), None)
                        if row is None:
                            report['unexpected'] += 1
                            continue
                        changed = row['source_stamp'] != f'{st.st_size}:{st.st_mtime_ns}'
                        if hashes:
                            with path.open('rb') as stream:
                                changed |= hashlib.file_digest(stream,'sha256').hexdigest() != row['sha256']
                            report['source_hashes_checked'] += 1
                        report['changed'] += changed
                    except OSError:
                        report['read_errors'] += 1
            report['missing'] = len(expected)
        else:
            row = db.execute("""SELECT declared_bytes,sha256 FROM manifest_entries
                WHERE batch_id=? AND parent_id IS NULL""", (source['batch_id'],)).fetchone()
            try:
                changed = root.stat().st_size != row['declared_bytes']
                report['observed_files'] = 1
                if hashes:
                    with root.open('rb') as stream:
                        changed |= hashlib.file_digest(stream,'sha256').hexdigest() != row['sha256']
                    report['source_hashes_checked'] = 1
                report['changed'] = int(changed)
            except OSError:
                report['read_errors'] = 1
        reports.append(report)
    return reports


def reconcile_members(store, db, batch_id=None):
    checked = differences = 0
    for row in db.execute("""SELECT entry_id,format,sha256,metadata_json FROM current_manifest
            WHERE node_kind='archive' AND parse_state='enumerated' AND (? IS NULL OR batch_id=?)""",
            (batch_id, batch_id)):
        path = store.object_path(row['sha256'])
        expected = list(db.execute("""SELECT ordinal,raw_name,declared_bytes,declared_crc32 FROM manifest_entries
            WHERE parent_id=? ORDER BY ordinal""", (row['entry_id'],)))
        try:
            if row['format']=='zip':
                encoding = json.loads(row['metadata_json']).get('zip_encoding')
                with zipfile.ZipFile(path, metadata_encoding=encoding) as archive:
                    actual = [(i, info.orig_filename, info.file_size, f'{info.CRC:08x}')
                              for i, info in enumerate(archive.infolist())]
                recorded = [(r['ordinal'],r['raw_name'],r['declared_bytes'],r['declared_crc32']) for r in expected]
            else:
                with open_tar_stream(path, row['format']) as archive:
                    actual = [(i, info.name, info.size) for i, info in enumerate(archive)]
                recorded = [(r['ordinal'],r['raw_name'],r['declared_bytes']) for r in expected]
            differences += actual != recorded
        except (OSError, EOFError, ValueError, tarfile.TarError, zipfile.BadZipFile):
            differences += 1
        checked += 1
    return checked, differences


def verify(store, *, hashes=False, sources=False, batch_id=None, progress=None):
    issues = []
    with store.connect() as db:
        db.execute('BEGIN')
        integrity = [r[0] for r in db.execute('PRAGMA integrity_check' if batch_id is None else 'PRAGMA quick_check')]
        foreign_keys = sum(1 for _ in db.execute('PRAGMA foreign_key_check'))
        params = {'batch': batch_id}
        missing_entries = db.execute("""SELECT count(*) FROM import_batches b
            WHERE (:batch IS NULL OR b.batch_id=:batch) AND b.status IN ('complete','needs_review') AND b.discovered !=
            (SELECT count(*) FROM manifest_entries m WHERE m.batch_id=b.batch_id)""", params).fetchone()[0]
        size_conflicts = db.execute("""SELECT count(*) FROM manifest_entries m JOIN original_objects o USING(sha256)
            WHERE (:batch IS NULL OR m.batch_id=:batch) AND m.declared_bytes!=o.size_bytes""", params).fetchone()[0]
        unarchived = db.execute("""SELECT count(*) FROM current_manifest WHERE node_kind IN ('file','archive')
            AND (:batch IS NULL OR batch_id=:batch) AND sha256 IS NULL""", params).fetchone()[0]
        placeholders = ','.join('?' for _ in SCAN_ISSUES)
        traversal_issues = db.execute(f"""SELECT count(*) FROM current_manifest WHERE (? IS NULL OR batch_id=?)
            AND issue IN ({placeholders})""", (batch_id, batch_id, *SCAN_ISSUES)).fetchone()[0]
        if batch_id is None:
            objects = list(db.execute('SELECT sha256,size_bytes FROM original_objects'))
            parse_objects = list(db.execute("""SELECT DISTINCT raw_sha256 FROM parses WHERE raw_sha256 NOT IN
                (SELECT sha256 FROM original_objects)"""))
        else:
            objects = list(db.execute("""SELECT DISTINCT o.sha256,o.size_bytes FROM manifest_entries m
                JOIN original_objects o USING(sha256) WHERE m.batch_id=?""", (batch_id,)))
            parse_objects = []
        source_reports = reconcile_sources(db, hashes, batch_id) if sources else []
        archive_checks, archive_differences = reconcile_members(store, db, batch_id)
    checked = 0
    total = len(objects) + len(parse_objects)
    for index, (digest, declared) in enumerate([*objects, *((r[0], None) for r in parse_objects)], 1):
        path = store.object_path(digest)
        try:
            size = path.stat().st_size
            if declared is not None and size != declared:
                issues.append((digest, 'wrong_size'))
            elif hashes:
                with path.open('rb') as stream:
                    actual = hashlib.file_digest(stream,'sha256').hexdigest()
                checked += 1
                if actual != digest:
                    issues.append((digest, 'wrong_hash'))
        except OSError:
            issues.append((digest, 'unreadable_object'))
        if progress and (index == total or index % 128 == 0):
            progress(index, total)
    source_differences = sum(sum(r[k] for k in ('missing','unexpected','changed','read_errors')) for r in source_reports)
    return {'ok': integrity==['ok'] and not (foreign_keys or missing_entries or size_conflicts or issues
                                             or source_differences or archive_differences),
            'integrity': integrity, 'foreign_key_errors': foreign_keys, 'manifest_count_errors': missing_entries,
            'declared_size_errors': size_conflicts, 'objects_checked': len(objects), 'hashes_checked': checked,
            'additional_parse_objects_checked': len(parse_objects), 'active_files_without_objects': unarchived,
            'source_scan_issues': traversal_issues, 'source_scan_complete': not (unarchived or traversal_issues),
            'sources_compared': len(source_reports), 'source_differences': source_differences,
            'source_reports': source_reports,
            'archive_member_lists_checked': archive_checks, 'archive_member_list_errors': archive_differences,
            'object_errors': len(issues), 'first_errors': issues[:20]}
