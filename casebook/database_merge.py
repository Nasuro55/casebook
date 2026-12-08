"""Import a Casebook SQLite snapshot and its original objects into a shared library."""

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import uuid
import zipfile
from collections import defaultdict
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path, PurePosixPath

from .filing import BLOCKING, ROW_SQL, filed_original, persist
from .material_identity import material_day, usable_name
from .photo_view import PHOTO_VIEWS
from .store import SCHEMA_VERSION, json_text


SQLITE_EXTENSIONS = {'.sqlite3', '.sqlite', '.db'}
MERGE_EXTENSIONS = SQLITE_EXTENSIONS | {'.zip'}
MAX_MERGE_FILE = 128 * 1024**3
SQLITE_HEADER = b'SQLite format 3\0'
DIGEST = re.compile(r'[0-9a-f]{64}')
REQUIRED = (
    'sources', 'patients', 'encounters', 'files', 'import_batches', 'inventory_heads', 'manifest_entries',
    'original_objects', 'dicom_instances', 'source_fields', 'parses',
)
OPTIONAL = ('dicom_patient_hints', 'patient_identifiers', 'merged_source_origins', 'asset_analysis', 'material_filing')
CONTENT_TABLES = ('original_objects', 'dicom_instances', 'source_fields', 'dicom_patient_hints', 'asset_analysis')
COUNT_KEYS = ('sources_added', 'sources_reused', 'batches_added', 'files_added', 'patients_added',
              'objects_added', 'objects_reused', 'parses_added', 'filings_added')


class MergeError(ValueError):
    pass


def file_hash(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def zip_database_member(archive):
    matches = [item for item in archive.infolist()
               if not item.is_dir() and PurePosixPath(item.filename).suffix.casefold() in SQLITE_EXTENSIONS]
    if len(matches) != 1:
        raise MergeError('完整备份 ZIP 应包含一份病例库 SQLite 文件。可直接选择 SQLite 文件进行合并。')
    database = matches[0]
    if database.file_size < len(SQLITE_HEADER) or database.file_size > MAX_MERGE_FILE:
        raise MergeError('备份内的 SQLite 大小无效')
    return database


@contextmanager
def open_snapshot(path, store, temporary, *, live=False):
    """Use only the selected database member and content-addressed object members."""
    with ExitStack() as resources:
        archive = None
        prefix = ''
        database = path
        if path.suffix.casefold() == '.zip':
            with path.open('rb') as stream:
                location = zipfile._EndRecData(stream)
            if not location or location[zipfile._ECD_SIZE] > 128 * 1024**2 or location[zipfile._ECD_ENTRIES_TOTAL] > 300_000:
                raise MergeError('备份 ZIP 损坏或目录超出可读取范围')
            archive = resources.enter_context(zipfile.ZipFile(path))
            member = zip_database_member(archive)
            prefix = member.filename.rpartition('/')[0]
            prefix = prefix + '/' if prefix else ''
            database = temporary / 'snapshot.sqlite3'
            if shutil.disk_usage(temporary).free < member.file_size + 64 * 1024**2:
                raise MergeError('磁盘空间不足，无法读取备份中的 SQLite')
            with archive.open(member) as source, database.open('xb') as target:
                shutil.copyfileobj(source, target, 1024**2)
        if live and archive is None:
            database = temporary / 'snapshot.sqlite3'
            if shutil.disk_usage(temporary).free < path.stat().st_size + 64 * 1024**2:
                raise MergeError('磁盘空间不足，无法读取来源数据库快照')
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as original, closing(sqlite3.connect(database)) as snapshot:
                original.execute('PRAGMA trusted_schema=OFF')
                original.backup(snapshot)
        with database.open('rb') as stream:
            if stream.read(len(SQLITE_HEADER)) != SQLITE_HEADER:
                raise MergeError('请选择本系统导出的 SQLite 病例库或完整备份 ZIP')
        digest = file_hash(database)
        source = resources.enter_context(closing(sqlite3.connect(database.as_uri() + '?mode=ro&immutable=1', uri=True)))
        source.row_factory = sqlite3.Row
        source.execute('PRAGMA trusted_schema=OFF')
        source.execute('PRAGMA query_only=ON')
        validate_schema(source, store)
        yield source, archive, prefix, digest


def validate_schema(source, store):
    version = source.execute('PRAGMA user_version').fetchone()[0]
    if not 3 <= version <= SCHEMA_VERSION:
        raise MergeError('只能合并本系统导出的病例库 SQLite（版本 3 至当前版本）')
    tables = {row['name']: row['type'] for row in source.execute('PRAGMA table_list') if row['schema'] == 'main'}
    with store.connect() as target:
        for table in (*REQUIRED, *OPTIONAL):
            if table in OPTIONAL and table not in tables:
                continue
            if tables.get(table) != 'table':
                raise MergeError('SQLite 缺少病例库数据表，或包含不兼容的数据表')
            actual = {row['name'] for row in source.execute(f'PRAGMA table_info({table})')}
            expected = {row['name'] for row in target.execute(f'PRAGMA table_info({table})')}
            if table == 'material_filing' and version < 8:
                expected.discard('filed_at')
            if actual != expected:
                raise MergeError('SQLite 表结构不符合病例库格式')
    if source.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
        raise MergeError('源 SQLite 的完整性核验未通过')
    if source.execute('PRAGMA foreign_key_check').fetchone() is not None:
        raise MergeError('源病例库中存在损坏的数据关联')
    if source.execute("""SELECT 1 FROM manifest_entries m JOIN original_objects o USING(sha256)
        WHERE m.declared_bytes!=o.size_bytes LIMIT 1""").fetchone():
        raise MergeError('源库中有原件的大小记录不一致')


def object_requirements(source):
    needed = dict(source.execute('SELECT sha256,size_bytes FROM original_objects'))
    for sha, size in source.execute('SELECT sha256,size_bytes FROM files WHERE sha256 IS NOT NULL'):
        if needed.setdefault(sha, size) != size:
            raise MergeError('源库的原件大小记录不一致')
    for row in source.execute('SELECT DISTINCT raw_sha256 FROM parses'):
        needed.setdefault(row[0], None)
    for sha, size in needed.items():
        if not isinstance(sha, str) or not DIGEST.fullmatch(sha) or (size is not None and not 0 <= size <= MAX_MERGE_FILE):
            raise MergeError('源库有无效的原件摘要或原件大小')
    return needed


def stage_objects(store, source, archive, prefix, staging, progress, local_objects=None):
    """Reuse live objects by digest and fully hash new objects before publishing."""
    needed = object_requirements(source)
    pending = []
    missing = 0
    for digest, size in needed.items():
        target = store.object_path(digest)
        if target.is_file() and (size is None or target.stat().st_size == size):
            continue
        try:
            member = archive.getinfo(f'{prefix}objects/{digest[:2]}/{digest[2:]}') if archive else None
        except KeyError:
            member = None
        if member is not None:
            length = member.file_size
            if member.is_dir():
                raise MergeError('备份里的原件路径无效')
        elif local_objects is not None:
            member = local_objects / digest[:2] / digest[2:]
            if not member.is_file() or member.resolve() != member:
                missing += 1
                continue
            length = member.stat().st_size
        else:
            missing += 1
            continue
        if length > MAX_MERGE_FILE or (size is not None and length != size):
            raise MergeError('来源中的原件大小与数据库记录不一致')
        pending.append((member, length, digest, target))
    if missing:
        raise MergeError(f'总库还缺少 {missing:,} 份原件。请选择完整备份 ZIP，或输入有 objects 目录的本机病例库路径。')
    if shutil.disk_usage(staging).free < sum(length for _, length, _, _ in pending) + 64 * 1024**2:
        raise MergeError('磁盘空间不足，无法保存本次合并的原件')
    paths = []
    for index, (member, length, digest, target) in enumerate(pending, 1):
        temporary = staging / digest
        sha, written = hashlib.sha256(), 0
        original = archive.open(member) if archive is not None else member.open('rb')
        with original as stream, temporary.open('xb') as output:
            while chunk := stream.read(1024**2):
                written += len(chunk)
                if written > length:
                    raise MergeError('读取期间来源原件大小发生变化')
                sha.update(chunk)
                output.write(chunk)
            output.flush()
            os.fsync(output.fileno())
        if sha.hexdigest() != digest or written != length:
            raise MergeError('备份中的原件校验失败，合并已停止')
        paths.append((temporary, target))
        if index == 1 or index % 50 == 0 or index == len(pending):
            progress(f'校验新增原件 {index:,} / {len(pending):,}')
    return paths, len(needed) - len(paths)


def key_hash(*parts):
    return hashlib.sha256(json_text(parts).encode('utf-8')).hexdigest()


def batch_fingerprint(connection, batch_id):
    if batch_id is None:
        return None
    checksum = hashlib.sha256()
    for row in connection.execute("""SELECT relative_path,node_kind,sha256,declared_bytes,ordinal
        FROM manifest_entries WHERE batch_id=? ORDER BY relative_path,node_kind,sha256,declared_bytes,ordinal""",
        (batch_id,)):
        checksum.update((json_text(tuple(row)) + '\n').encode('utf-8'))
    return checksum.hexdigest()


def insert_row(db, table, row, *, omit=(), ignore=False, **changes):
    # Row columns have been checked against the target Casebook schema.
    values = {**dict(row), **changes}
    columns = [name for name in values if name not in omit]
    destinations = ','.join(f'"{name}"' for name in columns)
    placeholders = ','.join('?' for _ in columns)
    conflict = ' ON CONFLICT DO NOTHING' if ignore else ''
    return db.execute(f'INSERT INTO {table}({destinations}) VALUES({placeholders}){conflict}',
                      [values[name] for name in columns])


class SnapshotCopy:
    def __init__(self, source, target, digest):
        self.source = source
        self.target = target
        self.digest = digest
        self.tables = {row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.stats = dict.fromkeys(COUNT_KEYS, 0)
        self.sources = {}
        self.patients = {}
        self.encounters = {}
        self.files = {}
        self.parses = {}
        self.entries = {}
        self.batch_ids = []

    def rows(self, table):
        return self.source.execute(f'SELECT * FROM {table}')

    def copy_sources(self):
        source_heads = dict(self.source.execute('SELECT source_id,batch_id FROM inventory_heads'))
        origins = (dict(self.source.execute('SELECT source_id,origin_key FROM merged_source_origins'))
                   if 'merged_source_origins' in self.tables else {})
        for row in self.rows('sources'):
            old = row['source_id']
            origin = origins.get(old, row['source_key'])
            incoming_head = source_heads.get(old)
            fingerprint = batch_fingerprint(self.source, incoming_head)
            lineage = (origin, fingerprint) if incoming_head is not None else (origin, self.digest, old)
            snapshot_key = 'merge:' + key_hash(*lineage)
            current = self.target.execute("""SELECT s.source_id,h.batch_id FROM sources s
                LEFT JOIN inventory_heads h USING(source_id) WHERE source_key=?""", (origin,)).fetchone()
            if not (current is not None and incoming_head is not None and current['batch_id'] is not None
                    and batch_fingerprint(self.target, current['batch_id']) == fingerprint):
                current = self.target.execute("""SELECT s.source_id,h.batch_id FROM sources s
                    LEFT JOIN inventory_heads h USING(source_id) WHERE source_key=?""", (snapshot_key,)).fetchone()
            if current is None:
                new = insert_row(self.target, 'sources', row, omit=('source_id',),
                                 source_key=snapshot_key, manifest_key=None).lastrowid
                self.target.execute('INSERT INTO merged_source_origins VALUES(?,?)', (new, origin))
                self.sources[old] = (new, incoming_head, None)
                self.stats['sources_added'] += 1
            else:
                self.sources[old] = (current['source_id'], incoming_head, current['batch_id'])
                self.stats['sources_reused'] += 1

    def copy_patients(self):
        identifiers = defaultdict(list)
        if 'patient_identifiers' in self.tables:
            for row in self.rows('patient_identifiers'):
                identifiers[row['patient_id']].append(row['identity_key'])
        for row in self.rows('patients'):
            previous = row['patient_id']
            source = self.sources[row['source_id']][0]
            direct = self.target.execute("""SELECT patient_id FROM patients
                WHERE (source_id=? AND source_key=? AND search_name=?) OR (patient_id=? AND search_name=?)
                ORDER BY (patient_id=?) DESC LIMIT 1""",
                (source, row['source_key'], row['search_name'], previous if re.fullmatch('[a-f0-9]{32}', previous) else None,
                 row['search_name'], previous)).fetchone()
            matches = set()
            for key in identifiers[previous]:
                known = self.target.execute('SELECT patient_id FROM patient_identifiers WHERE identity_key=?', (key,)).fetchone()
                if known is not None:
                    matches.add(known[0])
            if direct is not None:
                matches.add(direct[0])
            if not matches and 'material_filing' in self.tables:
                originals = self.source.execute("""SELECT DISTINCT m.sha256,f.material_date
                    FROM encounters e JOIN manifest_entries m USING(encounter_id)
                    JOIN material_filing f USING(entry_id)
                    WHERE e.patient_id=? AND f.state='filed' AND m.modality IN ('pdf','dicom','image')
                    ORDER BY m.modality,m.sha256 LIMIT 12""", (previous,))
                for original, day in originals:
                    prior = filed_original(self.target, original, row['display_name'])
                    if prior and prior[0] == day:
                        matches.add(prior[1])
            if len(matches) == 1:
                patient = next(iter(matches))
            else:
                patient = previous
                if self.target.execute('SELECT 1 FROM patients WHERE patient_id=?', (patient,)).fetchone():
                    patient = uuid.uuid4().hex
                identity = row['source_key']
                if self.target.execute('SELECT 1 FROM patients WHERE source_id=? AND source_key=?',
                                       (source, identity)).fetchone():
                    identity = '@merge/' + key_hash(identity, previous, row['search_name'])
                existing = self.target.execute('SELECT patient_id FROM patients WHERE source_id=? AND source_key=?',
                                               (source, identity)).fetchone()
                if existing is not None:
                    patient = existing[0]
                else:
                    insert_row(self.target, 'patients', row, patient_id=patient, source_id=source, source_key=identity)
                    self.stats['patients_added'] += 1
            self.patients[previous] = patient
            for key in identifiers[previous]:
                self.target.execute('INSERT OR IGNORE INTO patient_identifiers VALUES(?,?)', (key, patient))

    def copy_encounters_and_files(self):
        matched_encounters = defaultdict(set)
        for row in self.rows('files'):
            source = self.sources[row['source_id']][0]
            found = self.target.execute("""SELECT file_id,encounter_id FROM files WHERE source_id=? AND relative_path=?
                AND kind=? AND ((? IS NOT NULL AND sha256=?) OR (? IS NULL AND fingerprint=? AND sha256 IS NULL))
                ORDER BY is_current DESC,file_id LIMIT 1""",
                (source, row['relative_path'], row['kind'], row['sha256'], row['sha256'],
                 row['sha256'], row['fingerprint'])).fetchone()
            if found:
                self.files[row['file_id']] = found['file_id']
                matched_encounters[row['encounter_id']].add(found['encounter_id'])

        for row in self.rows('encounters'):
            previous = row['encounter_id']
            source, _, existing_head = self.sources[row['source_id']]
            patient = self.patients.get(row['patient_id'])
            candidates = matched_encounters[previous]
            if existing_head is not None and len(candidates) == 1:
                candidate = next(iter(candidates))
                current = self.target.execute('SELECT patient_id,phase FROM encounters WHERE encounter_id=?',
                                              (candidate,)).fetchone()
                if (patient is None or current['patient_id'] == patient) and row['phase'] in ('unknown', current['phase']):
                    self.encounters[previous] = candidate
                    continue
            group = row['group_key']
            found = self.target.execute("""SELECT encounter_id,patient_id,phase,encounter_date FROM encounters
                WHERE source_id=? AND group_key=?""", (source, group)).fetchone()
            if found and tuple(found)[1:] != (patient, row['phase'], row['encounter_date']):
                group = '@merge/' + key_hash(group, patient, row['phase'], row['encounter_date'])
            insert_row(self.target, 'encounters', row, omit=('encounter_id',), ignore=True,
                       source_id=source, patient_id=patient, group_key=group)
            self.encounters[previous] = self.target.execute("""SELECT encounter_id FROM encounters WHERE source_id=?
                AND group_key=?""", (source, group)).fetchone()[0]

        for row in self.rows('files'):
            previous = row['file_id']
            if previous in self.files:
                continue
            source = self.sources[row['source_id']][0]
            location = row['relative_path']
            active = row['is_current']
            collision = self.target.execute("""SELECT 1 FROM files WHERE source_id=? AND relative_path=? AND is_current=1""",
                                            (source, location)).fetchone()
            if collision:
                active = 0
            fingerprint = row['fingerprint']
            if self.target.execute('SELECT 1 FROM files WHERE source_id=? AND relative_path=? AND fingerprint=?',
                                   (source, location, fingerprint)).fetchone():
                fingerprint = '@merge/' + key_hash(fingerprint, row['sha256'], row['kind'])
            self.files[previous] = insert_row(self.target, 'files', row, omit=('file_id',), source_id=source,
                encounter_id=self.encounters[row['encounter_id']], is_current=active, fingerprint=fingerprint).lastrowid

    def copy_batches(self):
        for batch in self.rows('import_batches'):
            source, head, previous_head = self.sources[batch['source_id']]
            old_id = batch['batch_id']
            existing_head = previous_head or self.target.execute('SELECT batch_id FROM inventory_heads WHERE source_id=?',
                                                                  (source,)).fetchone()
            if old_id == head and existing_head is not None:
                continue
            status = 'failed' if batch['status'] == 'building' else batch['status']
            candidates = self.target.execute("""SELECT batch_id FROM import_batches
                WHERE source_id=? AND started_at=? AND finished_at IS ? AND status=?""",
                (source, batch['started_at'], batch['finished_at'], status)).fetchall()
            if candidates:
                fingerprint = batch_fingerprint(self.source, old_id)
                if any(batch_fingerprint(self.target, row[0]) == fingerprint for row in candidates):
                    continue
            batch_id = insert_row(self.target, 'import_batches', batch, omit=('batch_id',), source_id=source,
                                  status=status).lastrowid
            entries = {}
            parents = []
            rows = self.source.execute('SELECT * FROM manifest_entries WHERE batch_id=? ORDER BY entry_id', (old_id,))
            for row in rows:
                entry = insert_row(self.target, 'manifest_entries', row, omit=('entry_id',), batch_id=batch_id,
                    file_id=self.files.get(row['file_id']), encounter_id=self.encounters.get(row['encounter_id']),
                    parent_id=None).lastrowid
                entries[row['entry_id']] = entry
                self.entries[row['entry_id']] = entry
                if row['parent_id'] is not None:
                    parents.append((row['parent_id'], entry))
                if old_id == head and row['node_kind'] == 'file' and row['sha256']:
                    self.stats['files_added'] += 1
            self.target.executemany('UPDATE manifest_entries SET parent_id=? WHERE entry_id=?',
                                    ((entries[parent], entry) for parent, entry in parents))
            if old_id == head:
                self.target.execute('INSERT INTO inventory_heads VALUES(?,?)', (source, batch_id))
                self.batch_ids.append(batch_id)
            self.stats['batches_added'] += 1

    def copy_evidence(self):
        for row in self.rows('parses'):
            file_id = self.files[row['file_id']]
            insertion = insert_row(self.target, 'parses', row, omit=('parse_id',), ignore=True, file_id=file_id)
            self.stats['parses_added'] += insertion.rowcount
            self.parses[row['parse_id']] = self.target.execute("""SELECT parse_id FROM parses
                WHERE file_id=? AND engine=? AND result_sha256=?""",
                (file_id, row['engine'], row['result_sha256'])).fetchone()[0]
    def copy_filing(self, store):
        if 'material_filing' not in self.tables or not self.batch_ids:
            return
        by_entry = {row['entry_id']: row for row in self.target.execute(
            ROW_SQL + """ WHERE m.node_kind='file' AND m.sha256 IS NOT NULL
                          AND m.batch_id IN (SELECT value FROM json_each(?))""", (json_text(self.batch_ids),))}
        for incoming in self.rows('material_filing'):
            row = by_entry.get(self.entries.get(incoming['entry_id']))
            if row is None:
                continue
            name, day = usable_name(incoming['patient_name']), material_day(incoming['material_date'])
            parse = self.parses.get(incoming['parse_id'])
            evidence = json.loads(incoming['evidence_json'])
            if not isinstance(evidence, dict):
                evidence = {}
            if incoming['state'] != 'filed':
                insert_row(self.target, 'material_filing', incoming,
                           entry_id=row['entry_id'], material_id=None, parse_id=parse, filed_at=None)
                continue
            reasons = []
            if row['issue'] in BLOCKING:
                reasons.append(row['issue'])
            if not name:
                reasons.append('missing_name')
            if not day:
                reasons.append('missing_date')
            view = incoming['view'] if row['modality'] == 'image' else None
            if row['modality'] == 'image' and view not in PHOTO_VIEWS:
                view = None
                reasons.append('photo_view')
            result = persist(store, self.target, row, name, day, {'view': view, 'score': incoming['score']},
                             parse, reasons, evidence)
            self.stats['filings_added'] += result == 'filed'

    def run(self):
        for table in CONTENT_TABLES:
            if table in self.tables:
                for row in self.rows(table):
                    insert_row(self.target, table, row, ignore=True)
        self.copy_sources()
        self.copy_patients()
        self.copy_encounters_and_files()
        self.copy_batches()
        self.copy_evidence()
        return self.stats


def duplicate_result(raw):
    receipt = json.loads(raw)
    return {**dict.fromkeys(COUNT_KEYS, 0), 'duplicate': True, 'source_count': receipt.get('source_count', 0),
            'batch_ids': receipt.get('batch_ids', [])}


def merge_database(store, path, progress=lambda _message: None, *, live=False):
    """Validate the snapshot and publish its rows and receipt in one transaction."""
    path = Path(path).resolve(strict=True)
    if path == store.db_path or path.is_relative_to(store.objects):
        raise MergeError('请选择另一份病例库或备份文件')
    if path.suffix.casefold() not in MERGE_EXTENSIONS:
        raise MergeError('请选择病例库 SQLite 或完整备份 ZIP')
    if path.stat().st_size > MAX_MERGE_FILE:
        raise MergeError('文件超过数据库合并的 128 GiB 上限')
    try:
        with tempfile.TemporaryDirectory(prefix='.merge-input-', dir=store.root) as temporary:
            with open_snapshot(path, store, Path(temporary), live=live) as (source, archive, prefix, snapshot):
                with store.connect() as db:
                    receipt = db.execute('SELECT result_json FROM merged_databases WHERE sha256=?', (snapshot,)).fetchone()
                if receipt is not None:
                    return duplicate_result(receipt[0])
                with tempfile.TemporaryDirectory(prefix='.merge-objects-', dir=store.objects) as stage:
                    local_objects = path.parent / 'objects' if live and archive is None else None
                    staged, reused = stage_objects(store, source, archive, prefix, Path(stage), progress, local_objects)
                    progress('正在合并患者、文件台账与证据记录')
                    with store.connect(write=True) as db:
                        receipt = db.execute('SELECT result_json FROM merged_databases WHERE sha256=?', (snapshot,)).fetchone()
                        if receipt is not None:
                            return duplicate_result(receipt[0])
                        copier = SnapshotCopy(source, db, snapshot)
                        result = copier.run()
                        for temporary_blob, target in staged:
                            target.parent.mkdir(exist_ok=True)
                            os.replace(temporary_blob, target)
                        copier.copy_filing(store)
                        if db.execute('PRAGMA foreign_key_check').fetchone() is not None:
                            raise MergeError('合并结果存在数据关联错误，未写入总库')
                        result.update(objects_added=len(staged), objects_reused=reused, duplicate=False,
                                      source_count=result['sources_added'] + result['sources_reused'],
                                      batch_ids=copier.batch_ids)
                        db.execute('INSERT INTO merged_databases(sha256,filename,result_json) VALUES(?,?,?)',
                                   (snapshot, path.name, json_text(result)))
                        return result
    except (sqlite3.DatabaseError, zipfile.BadZipFile, EOFError, KeyError, TypeError) as error:
        raise MergeError('无法读取这份病例库备份，请检查文件是否完整') from error
