"""Keep every observed source occurrence, including rejected members and containers."""

import errno
import codecs
import json
import os
import sqlite3
import stat
import time
import tarfile
import zipfile
import zlib
from collections import defaultdict
from datetime import date
from pathlib import Path, PurePosixPath

from .archives import open_tar_stream
from .formats import LEGACY_KINDS, inspect_object
from .ingest import Group, archive_path, folder_labels, identify, stage_of
from .patient_binding import add_patient, match_patients
from .store import json_text, search_key


MAX_ENTRIES = 250_000
MAX_MEMBER = 8 * 1024**3
MAX_ARCHIVE_BYTES = 128 * 1024**3
MAX_DEPTH = 3
ARCHIVE_ERRORS = (tarfile.TarError, zipfile.BadZipFile, EOFError, zlib.error, UnicodeError, ValueError)


class ScanLimit(RuntimeError):
    pass


class ArchiveByteLimit(RuntimeError):
    pass


def special_file(st):
    return bool(getattr(st, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


class Scanner:
    def __init__(self, store, db, batch, encoding, progress=None, expected_files=None):
        self.store, self.db, self.batch, self.encoding = store, db, batch, encoding
        self.discovered = 0
        self.expanded_bytes = 0
        self.progress = progress
        self.last_progress = 0
        self.expected_files = expected_files
        self.upload_matches = 0

    def entry(self, parent, ordinal, raw, path, kind, size=None, crc=None, issue=None, stamp=None):
        self.discovered += 1
        if self.discovered > MAX_ENTRIES:
            raise ScanLimit('entry_limit')
        if self.progress and time.monotonic() - self.last_progress >= 0.5:
            self.progress(self.discovered)
            self.last_progress = time.monotonic()
        return self.db.execute("""INSERT INTO manifest_entries
            (batch_id,parent_id,ordinal,raw_name,relative_path,node_kind,declared_bytes,declared_crc32,issue,source_stamp)
            VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (self.batch, parent, ordinal, raw, path, kind, size, crc, issue, stamp)).lastrowid

    def flag(self, entry, code):
        self.db.execute("UPDATE manifest_entries SET issue=?,parse_state='needs_review' WHERE entry_id=?",
                        (code, entry))

    def directory(self, root, relative='', parent=None):
        try:
            with os.scandir(root) as listing:
                items = sorted(listing, key=lambda item: item.name)
        except OSError:
            self.flag(parent, 'directory_unreadable')
            return
        for ordinal, item in enumerate(items):
            name = item.name
            path = relative + name
            try:
                st = os.stat(item.path, follow_symlinks=False)
            except OSError:
                self.entry(parent, ordinal, name, path, 'special', issue='stat_failed')
                continue
            if special_file(st) or not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
                self.entry(parent, ordinal, name, path, 'special', issue='special_or_link')
            elif stat.S_ISDIR(st.st_mode):
                row = self.entry(parent, ordinal, name, path, 'directory')
                self.directory(item.path, path + '/', row)
            else:
                row = self.entry(parent, ordinal, name, path, 'file', st.st_size,
                                 stamp=f'{st.st_size}:{st.st_mtime_ns}')
                try:
                    with open(item.path, 'rb') as source:
                        sha = self.store.save_object(source, expected_size=st.st_size, limit=max(st.st_size, 1))
                        end = os.fstat(source.fileno())
                    after = os.stat(item.path, follow_symlinks=False)
                    if any((v.st_dev, v.st_ino, v.st_size, v.st_mtime_ns) !=
                           (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns) for v in (end, after)):
                        self.flag(row, 'source_changed')
                        continue
                except (ValueError, OSError) as exc:
                    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                        raise
                    self.flag(row, 'source_read_failed')
                    continue
                self.record(row, path, sha, st.st_size, 0)
                if self.expected_files is not None:
                    expected = self.expected_files.get(path)
                    if expected and st.st_size == expected[0] and expected[1] in (None, sha):
                        self.upload_matches += 1
                    else:
                        self.flag(row, 'upload_checksum_mismatch')

    def record(self, row, name, sha, size, depth, fmt=None):
        path = self.store.object_path(sha)
        result = fmt or inspect_object(path, name, size)
        self.db.execute('INSERT OR IGNORE INTO original_objects VALUES (?,?)', (sha, size))
        if result.dicom:
            *tags, geometry = result.dicom
            self.db.execute('INSERT OR IGNORE INTO dicom_instances VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                            (sha, *tags, json_text(geometry)))
            if result.patient_hint:
                self.db.execute('INSERT OR IGNORE INTO dicom_patient_hints VALUES (?,?,?)',
                                (sha, *result.patient_hint))
        parts = PurePosixPath(name).parts
        role = 'source'
        if any(p.casefold()=='ai_predict' for p in parts):
            role = 'prediction'
        elif result.name == 'partial_download':
            role = 'incomplete'
        elif parts and parts[-1].casefold() == 'patient_clean.json' and result.metadata.get('case_export_shape'):
            role = 'case_export'
            self.db.executemany('INSERT OR IGNORE INTO source_fields VALUES (?,?,?,?,?)',
                                ((sha, ptr, group, key, json_text(value)) for ptr, group, key, value in result.fields))
        elif result.modality == 'support' or result.metadata.get('document_type') == 'software_manual':
            role = 'support'
        if (result.modality == 'pdf' and role == 'source' and
                any(word in parts[-1].casefold() for word in ('使用说明', 'software manual'))):
            role = 'support'
            result.metadata.update(document_type='software_manual', classification_reason='原文件名标为使用说明')
        archive = result.modality == 'archive'
        if result.name == 'zip' and self.encoding:
            result.metadata['zip_encoding'] = self.encoding
        self.db.execute("""UPDATE manifest_entries SET sha256=?,node_kind=?,modality=?,format=?,
            parse_state=?,metadata_json=?,role=?,issue=? WHERE entry_id=?""",
            (sha, 'archive' if archive else 'file', result.modality, result.name, result.state,
             json_text(result.metadata), role, result.issue, row))
        if archive and not result.issue:
            if depth >= MAX_DEPTH:
                self.flag(row, 'archive_depth_limit')
            else:
                self.archive(row, path, result.name, name, depth)

    def archive(self, parent, blob, fmt, outer, depth):
        prefix = outer + '!/' if outer else ''
        seen = set()
        try:
            if fmt == 'zip':
                with zipfile.ZipFile(blob, metadata_encoding=self.encoding) as archive:
                    for ordinal, item in enumerate(archive.infolist()):
                        mode = stat.S_IFMT(item.external_attr >> 16)
                        kind = ('special' if mode not in (0, stat.S_IFREG, stat.S_IFDIR) else
                                'directory' if item.is_dir() else 'file')
                        self.member(parent, ordinal, prefix, item.orig_filename, kind, item.file_size,
                                    f'{item.CRC:08x}', item.flag_bits & 1, lambda: archive.open(item), depth, seen)
            else:
                with open_tar_stream(blob, fmt) as archive:
                    for ordinal, item in enumerate(archive):
                        kind = 'directory' if item.isdir() else 'file' if item.isfile() else 'special'
                        self.member(parent, ordinal, prefix, item.name, kind, item.size, None, False,
                                    lambda: archive.extractfile(item), depth, seen)
            self.db.execute("UPDATE manifest_entries SET parse_state='enumerated' WHERE entry_id=?", (parent,))
        except ArchiveByteLimit:
            self.flag(parent, 'archive_byte_limit')
        except ARCHIVE_ERRORS:
            self.flag(parent, 'damaged_archive')

    def member(self, parent, ordinal, prefix, raw, kind, size, crc, encrypted, opener, depth, seen):
        issue = None
        try:
            name = archive_path(raw, root_entry=kind == 'directory')
        except ValueError:
            name, issue = raw, 'unsafe_path'
        path = prefix + name
        row = self.entry(parent, ordinal, raw, path, kind, size, crc, issue)
        if size < 0 or size > MAX_MEMBER or self.expanded_bytes + size > MAX_ARCHIVE_BYTES:
            self.flag(row, 'archive_byte_limit')
            raise ArchiveByteLimit
        self.expanded_bytes += size
        if issue:
            self.flag(row, issue)
            return
        if kind == 'directory':
            return
        if kind == 'special' or encrypted:
            self.flag(row, 'special_or_link' if kind == 'special' else 'encrypted_member')
            return
        try:
            with opener() as source:
                sha = self.store.save_object(source, expected_size=size, limit=MAX_MEMBER)
        except (RuntimeError, NotImplementedError, *ARCHIVE_ERRORS):
            self.flag(row, 'member_read_failed')
            return
        self.record(row, path, sha, size, depth + 1)
        key = search_key(name)
        if key in seen:
            self.db.execute("UPDATE manifest_entries SET issue=coalesce(issue,'duplicate_member_path') WHERE entry_id=?",
                            (row,))
        seen.add(key)


def bind_entries(db, source_id, batch_id, explicit_patient, *, link_patients=False, patient_name=None):
    rows = db.execute("""SELECT m.*,d.study_uid,
        json_extract(d.geometry_json,'$.StudyDate') AS study_date,h.display_name AS detected_name,h.identity_key
        FROM manifest_entries m LEFT JOIN dicom_instances d USING(sha256)
        LEFT JOIN dicom_patient_hints h USING(sha256)
        WHERE m.batch_id=? AND m.node_kind='file' AND m.sha256 IS NOT NULL
        ORDER BY m.entry_id""", (batch_id,)).fetchall()
    paths = [r['relative_path'] for r in rows]
    folders = folder_labels(paths)
    exports = {tuple(PurePosixPath(r['relative_path']).parts[:-1]) for r in rows if r['role']=='case_export'}
    groups, patients, encounters, dates, study_days = {}, set(), {}, {}, {}
    for row, path in zip(rows, paths):
        parts = tuple(path.split('/'))
        group = identify(path, folders)
        bundle = next((parts[:end] for end in range(len(parts)-1, 0, -1) if parts[:end] in exports), None)
        if row['role'] == 'prediction':
            group = Group('/'.join(parts[:-1]) + '/@prediction', None, None)
        elif bundle:
            key = '/'.join(bundle)
            stages = [(i, stage_of(p)) for i, p in enumerate(parts[len(bundle):-1], len(bundle))]
            match = next(((i, s) for i, s in stages if s), None)
            if match:
                index, (_, phase, day) = match
                group = Group('/'.join(parts[:index+1]), key, bundle[-1], phase, day)
            else:
                group = Group(key + '/@unknown', key, bundle[-1])
        groups[row['entry_id']] = group
        if row['study_date']:
            try:
                day = date.fromisoformat(row['study_date']).isoformat()
            except ValueError:
                day = None
            if day:
                dates.setdefault(group.key, set()).add(day)
                study_days[row['entry_id']] = day
                if group.day and day != group.day:
                    db.execute("""UPDATE manifest_entries SET issue='encounter_date_conflict'
                        WHERE entry_id=? AND issue IS NULL""", (row['entry_id'],))
        if group.patient_key:
            patients.add(group.patient_key)
    assignments, conflicts = {}, set()
    if link_patients:
        assignments, conflicts = match_patients(db, rows, groups, source_id, explicit_patient, patient_name)
        db.executemany("""UPDATE manifest_entries SET issue='patient_identity_conflict'
            WHERE entry_id=? AND issue IS NULL""", ((entry,) for entry in conflicts))
    elif explicit_patient:
        if len(patients) > 1 or not db.execute('SELECT 1 FROM patients WHERE patient_id=?',
                                                (explicit_patient,)).fetchone():
            raise ValueError('指定患者不存在或资料含多个患者候选')
    bound_dates = defaultdict(set)
    for entry, day in study_days.items():
        if entry in assignments:
            patient = assignments[entry][0]
            bound_dates[(groups[entry].key, patient)].add(day)
        elif entry not in conflicts and groups[entry].patient_key:
            bound_dates[(groups[entry].key, None)].add(day)
    old = {r['relative_path']: r for r in db.execute(
        'SELECT * FROM files WHERE source_id=? AND is_current=1', (source_id,))}
    db.execute('UPDATE files SET source_present=0 WHERE source_id=? AND is_current=1', (source_id,))
    ids, assigned_paths = {}, set()
    added = unassigned_pdfs = 0
    for row in rows:
        entry = row['entry_id']
        group = groups[entry]
        patient, matched_phase = assignments.get(entry, (None, None))
        phase = matched_phase if matched_phase and group.phase == 'unknown' else group.phase
        group_key = group.key
        if link_patients:
            if patient:
                group_key += f'/@patient-{patient}/{phase}'
            elif entry in conflicts:
                group_key += '/@identity-review'
        else:
            patient = explicit_patient
        if group_key not in encounters:
            if group.patient_key and not patient and entry not in conflicts:
                if group.patient_key not in ids:
                    ids[group.patient_key] = add_patient(db, source_id, group.patient_key, group.label)
                patient = ids[group.patient_key]
            matched_patient = assignments.get(entry, (None, None))[0]
            candidates = (bound_dates.get((group.key, matched_patient), set()) if link_patients
                          else dates.get(group.key, set()))
            encounter_date = group.day or (next(iter(candidates)) if len(candidates) == 1 else None)
            encounters[group_key] = db.execute("""INSERT INTO encounters
                (source_id,group_key,patient_id,phase,encounter_date) VALUES(?,?,?,?,?)
                ON CONFLICT(source_id,group_key) DO UPDATE SET patient_id=CASE WHEN ? THEN excluded.patient_id
                    ELSE coalesce(encounters.patient_id,excluded.patient_id) END RETURNING encounter_id,patient_id""",
                (source_id, group_key, patient, phase, encounter_date, bool(explicit_patient))).fetchone()
        encounter, patient = encounters[group_key]
        path, kind, digest = row['relative_path'], row['modality'], row['sha256']
        file_id = None
        if kind in LEGACY_KINDS and path not in assigned_paths and row['role'] != 'incomplete':
            metadata = json.loads(row['metadata_json'])
            doc_type = metadata.get('document_type', 'unclassified')
            reason = metadata.get('classification_reason', '')
            before = old.get(path)
            same = before and before['kind']==kind and (before['sha256']==digest or
                (before['sha256'] is None and before['fingerprint'] in (digest, row['source_stamp'])))
            if same:
                file_id = before['file_id']
            else:
                if before:
                    db.execute('UPDATE files SET is_current=0 WHERE file_id=?', (before['file_id'],))
                previous = db.execute("""SELECT file_id FROM files WHERE source_id=? AND relative_path=?
                    AND (sha256=? OR fingerprint=?) AND kind=? ORDER BY file_id LIMIT 1""",
                    (source_id, path, digest, digest, kind)).fetchone()
                if previous:
                    file_id = previous[0]
                else:
                    file_id = db.execute("""INSERT INTO files
                        (source_id,encounter_id,relative_path,fingerprint,kind,size_bytes,sha256)
                        VALUES(?,?,?,?,?,?,?)""", (source_id, encounter, path, digest, kind,
                        row['declared_bytes'], digest)).lastrowid
                    added += 1
            db.execute("""UPDATE files SET is_current=1,source_present=1,encounter_id=?,sha256=?,
                document_type=CASE WHEN classification_reason LIKE 'manual:%' THEN document_type ELSE ? END,
                classification_reason=CASE WHEN classification_reason LIKE 'manual:%' THEN classification_reason ELSE ? END
                WHERE file_id=?""", (encounter, digest, doc_type, reason, file_id))
            assigned_paths.add(path)
            unassigned_pdfs += kind == 'pdf' and patient is None
        db.execute('UPDATE manifest_entries SET encounter_id=?,file_id=? WHERE entry_id=?',
                   (encounter, file_id, row['entry_id']))
    db.execute('UPDATE files SET is_current=0 WHERE source_id=? AND source_present=0 AND is_current=1',(source_id,))
    return added, unassigned_pdfs


def import_source(store, source, *, zip_encoding=None, patient_id=None, progress=None,
                  link_patients=False, patient_name=None, reuse_active=False, expected_files=None):
    from .catalog import batch_report

    if zip_encoding:
        codecs.lookup(zip_encoding)
    source = Path(source)
    if source.is_symlink() or source.is_junction():
        raise ValueError('请选择原目录或压缩包的实际路径')
    source = source.resolve(strict=True)
    if store.root.is_relative_to(source) or source.is_relative_to(store.root):
        raise ValueError('来源和数据库数据目录不能互相包含')
    fmt = digest = None
    if source.is_dir():
        kind, key = 'directory', 'dir:' + os.path.normcase(str(source))
    else:
        stamp = source.stat()
        if not stat.S_ISREG(stamp.st_mode) or stamp.st_size > MAX_ARCHIVE_BYTES:
            raise ValueError('输入须为目录或 128 GiB 以内的压缩包')
        with source.open('rb') as stream:
            digest = store.save_object(stream, expected_size=stamp.st_size, limit=MAX_ARCHIVE_BYTES)
        if source.stat().st_mtime_ns != stamp.st_mtime_ns:
            raise ValueError('源压缩包在复制期间发生变化')
        fmt = inspect_object(store.object_path(digest), source.name, stamp.st_size)
        if fmt.modality != 'archive':
            raise ValueError('请选择资料目录或压缩包；单份文档可随所在目录导入')
        kind = fmt.name if fmt.name in ('zip', 'tar') else 'archive'
        key = 'archive:' + digest
    with store.connect(write=True) as db:
        source_id = db.execute("""INSERT INTO sources(source_key,kind,location) VALUES(?,?,?)
            ON CONFLICT(source_key) DO UPDATE SET location=excluded.location RETURNING source_id""",
            (key, kind, str(source))).fetchone()[0]
        head = db.execute('SELECT batch_id FROM inventory_heads WHERE source_id=?', (source_id,)).fetchone()
        if reuse_active and head:
            batch = None
        else:
            batch = db.execute("INSERT INTO import_batches(source_id,location,status) VALUES(?,?,'building')",
                               (source_id, str(source))).lastrowid
    if batch is None:
        return {**batch_report(store, head[0]), 'reused': True}
    added = unassigned = 0
    try:
        with store.connect(write=True) as db:
            head = db.execute('SELECT batch_id FROM inventory_heads WHERE source_id=?', (source_id,)).fetchone()
            if head and head[0] > batch:
                raise ValueError('同一来源已有更新批次，请重新提交')
            scanner = Scanner(store, db, batch, zip_encoding, progress, expected_files)
            root = scanner.entry(None, 0, source.name, '', 'archive' if fmt else 'directory',
                                 stamp.st_size if fmt else None)
            fatal = None
            try:
                if fmt:
                    scanner.record(root, '', digest, stamp.st_size, 0, fmt)
                else:
                    scanner.directory(source, parent=root)
            except ScanLimit:
                fatal = 'entry_limit'
                scanner.flag(root, fatal)
            errors = {r[0] for r in db.execute('SELECT DISTINCT issue FROM manifest_entries WHERE batch_id=? AND issue IS NOT NULL',(batch,))}
            if expected_files is not None and (scanner.upload_matches != len(expected_files)
                                               or 'upload_checksum_mismatch' in errors):
                fatal = fatal or 'upload_checksum_mismatch'
                scanner.flag(root, fatal)
            status = 'failed' if fatal else 'needs_review' if errors else 'complete'
            blocking = {'directory_unreadable','source_read_failed','source_changed','stat_failed','damaged_archive',
                        'member_read_failed','archive_byte_limit','archive_depth_limit','entry_limit','archive_directory_limit'}
            if not fatal and not (head and errors & blocking):
                added, unassigned = bind_entries(db, source_id, batch, patient_id,
                                                link_patients=link_patients, patient_name=patient_name)
                if db.execute("SELECT 1 FROM manifest_entries WHERE batch_id=? AND issue IS NOT NULL LIMIT 1",
                              (batch,)).fetchone():
                    status = 'needs_review'
                db.execute("""INSERT INTO inventory_heads(source_id,batch_id) VALUES(?,?)
                    ON CONFLICT(source_id) DO UPDATE SET batch_id=excluded.batch_id""", (source_id, batch))
            db.execute("""UPDATE import_batches SET status=?,finished_at=CURRENT_TIMESTAMP,discovered=?,
                          error_code=? WHERE batch_id=?""", (status, scanner.discovered, fatal, batch))
    except (Exception, KeyboardInterrupt) as exc:
        with store.connect(write=True) as db:
            db.execute("""UPDATE import_batches SET status='failed',error_code=?,finished_at=CURRENT_TIMESTAMP
                          WHERE batch_id=?""", (type(exc).__name__, batch))
        raise
    result = batch_report(store, batch)
    with store.connect() as db:
        matches = db.execute("""SELECT DISTINCT m.file_id,m.relative_path,f.file_id AS other_id,e.patient_id
            FROM manifest_entries m JOIN files f ON f.sha256=m.sha256 JOIN encounters e ON e.encounter_id=f.encounter_id
            WHERE m.batch_id=? AND m.modality='pdf' AND m.role!='support' AND m.file_id IS NOT NULL
              AND f.source_id!=? AND f.is_current=1""", (batch, source_id))
        candidates = {}
        for m in matches:
            candidate = candidates.setdefault(m['file_id'], {'relative_path': m['relative_path'], 'matches': []})
            candidate['matches'].append({'file_id': m['other_id'], 'patient_id': m['patient_id']})
    result.update(kind=kind, new_files=added, unassigned_pdfs=unassigned, ignored_files=0,
                  nested_archives=result['archives'] - int(fmt is not None), duplicate_candidates=list(candidates.values()))
    return result
