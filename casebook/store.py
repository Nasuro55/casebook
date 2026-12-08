import hashlib
import json
import os
import re
import sqlite3
import tempfile
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from .migrations import migrate


PROJECT = Path(__file__).resolve().parent.parent
MAX_BLOB = 256 * 1024 * 1024
SCHEMA_VERSION = 9


def search_key(value: str) -> str:
    return unicodedata.normalize('NFKC', value).strip().casefold()


def json_text(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


class Store:
    def __init__(self, root: Path | str | None = None, *, read_only: bool = False):
        self.root = Path(root or os.environ.get('CASEBOOK_DATA_DIR') or PROJECT / 'data').resolve()
        self.db_path = self.root / 'cases.sqlite3'
        self.objects = self.root / 'objects'
        self.read_only = read_only
        if not read_only:
            self.objects.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            version = db.execute('PRAGMA user_version').fetchone()[0]
            self.supports_analysis = version >= 6 or not read_only
            if version > SCHEMA_VERSION:
                raise ValueError('数据库版本高于此程序，请使用对应版本')
            if version == SCHEMA_VERSION or (read_only and 3 <= version < SCHEMA_VERSION):
                return
            if read_only:
                raise ValueError('请先升级病例库')
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA foreign_keys=OFF')
            schema = (Path(__file__).with_name(name).read_text(encoding='utf-8')
                      for name in ('schema.sql', 'catalog.sql'))
            db.executescript('BEGIN IMMEDIATE;\n' + '\n'.join(schema))
            migrate(db)
            if db.execute('PRAGMA foreign_key_check').fetchone():
                raise ValueError('升级后的数据库外键核验失败')

    @contextmanager
    def connect(self, *, write: bool = False):
        if self.read_only and write:
            raise ValueError('此连接以只读模式打开')
        target = self.db_path.as_uri() + '?mode=ro' if self.read_only else self.db_path
        db = sqlite3.connect(target, timeout=30, uri=self.read_only)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA foreign_keys = ON')
            if write:
                db.execute('BEGIN IMMEDIATE')
            with db:
                yield db
        finally:
            db.close()

    def object_path(self, sha256: str) -> Path:
        if not re.fullmatch(r'[0-9a-f]{64}', sha256):
            raise ValueError('无效的文件摘要')
        return self.objects / sha256[:2] / sha256[2:]

    def save_object(self, stream: BinaryIO, *, expected_size: int | None = None,
                    limit: int = MAX_BLOB) -> str:
        if self.read_only:
            raise ValueError('此原件库以只读模式打开')
        size = 0
        digest = hashlib.sha256()
        out = tempfile.NamedTemporaryFile(dir=self.objects, prefix='.incoming-', delete=False)
        temporary = Path(out.name)
        try:
            with out:
                while chunk := stream.read(1024 * 1024):
                    size += len(chunk)
                    if size > limit or (expected_size is not None and size > expected_size):
                        raise ValueError('文件超出大小限制或申报大小')
                    digest.update(chunk)
                    out.write(chunk)
                if expected_size is not None and size != expected_size:
                    raise ValueError('文件大小在导入时发生变化')
                sha256 = digest.hexdigest()
                target = self.object_path(sha256)
                if target.is_file() and target.stat().st_size == size:
                    with target.open('rb') as existing:
                        if hashlib.file_digest(existing, 'sha256').hexdigest() == sha256:
                            return sha256
                out.flush()
                os.fsync(out.fileno())
            target.parent.mkdir(exist_ok=True)
            os.replace(temporary, target)
            return sha256
        finally:
            temporary.unlink(missing_ok=True)

    def stats(self) -> dict:
        with self.connect() as db:
            counts = db.execute('''
                SELECT (SELECT count(*) FROM sources) AS sources,
                       (SELECT count(DISTINCT patient_id) FROM encounters) AS patients,
                       (SELECT count(*) FROM encounters) AS encounters,
                       (SELECT count(*) FROM files WHERE is_current = 1) AS files,
                       (SELECT count(*) FROM files WHERE is_current = 1 AND kind = 'pdf') AS pdfs,
                       (SELECT count(*) FROM files AS f JOIN encounters AS e USING (encounter_id)
                          WHERE f.is_current = 1 AND f.kind = 'pdf' AND e.patient_id IS NULL) AS unassigned_pdfs,
                       (SELECT count(*) FROM files AS f WHERE f.is_current = 1 AND f.kind = 'pdf'
                          AND EXISTS (SELECT 1 FROM parses AS p WHERE p.file_id = f.file_id
                                      AND p.quality_status = 'complete')) AS parsed_pdfs,
                       (SELECT count(*) FROM files WHERE is_current = 1 AND document_type = 'software_manual') AS software_manuals,
                       (SELECT count(*) FROM parses WHERE quality_status != 'complete') AS parses_needing_review
            ''').fetchone()
            result = dict(counts)
            result['file_types'] = {
                row['kind']: row['n'] for row in db.execute(
                    'SELECT kind, count(*) as n FROM files WHERE is_current = 1 GROUP BY kind'
                )
            }
        return result

    def search_patients(self, query: str, limit: int = 20) -> list[dict]:
        name = search_key(query)
        if not name or len(name) > 120:
            raise ValueError('请提供 1–120 字符的患者姓名或患者 ID')
        with self.connect() as db:
            rows = db.execute('''
                SELECT p.patient_id, p.display_name, p.source_id,
                       (SELECT count(*) FROM encounters AS e WHERE e.patient_id = p.patient_id) AS encounters
                FROM patients AS p
                WHERE (p.patient_id = ? OR instr(p.search_name, ?) > 0)
                    AND EXISTS (SELECT 1 FROM encounters AS e WHERE e.patient_id = p.patient_id)
                ORDER BY (p.patient_id = ? OR p.search_name = ?) DESC, p.search_name, p.patient_id
                LIMIT ?
            ''', (name, name, name, name, max(1, min(limit, 50))))
            return [dict(row) for row in rows]

    def patient_timeline(self, patient_id: str) -> list[dict]:
        with self.connect() as db:
            if db.execute('SELECT 1 FROM patients WHERE patient_id = ?', (patient_id,)).fetchone() is None:
                raise ValueError('找不到此患者 ID')
            rows = db.execute('''
                SELECT e.encounter_id,e.phase,e.encounter_date,e.source_id,count(m.entry_id) AS files,
                       count(*) FILTER(WHERE m.modality='pdf') AS pdfs
                FROM encounters e JOIN current_manifest m ON m.encounter_id=e.encounter_id
                WHERE e.patient_id=? AND m.node_kind='file' GROUP BY e.encounter_id
                UNION ALL
                SELECT e.encounter_id,e.phase,e.encounter_date,e.source_id,count(f.file_id),
                       count(*) FILTER(WHERE f.kind='pdf') FROM encounters e
                LEFT JOIN files f ON f.encounter_id=e.encounter_id AND f.is_current=1
                WHERE e.patient_id=? AND NOT EXISTS(SELECT 1 FROM inventory_heads h WHERE h.source_id=e.source_id)
                GROUP BY e.encounter_id
            ''', (patient_id, patient_id))
            return sorted((dict(r) for r in rows), key=lambda r: (
                r['encounter_date'] is None, r['encounter_date'] or '', r['encounter_id']))

    def list_files(self, encounter_id: int | None, kind: str, limit: int = 30, after: int = 0) -> list[dict]:
        with self.connect() as db:
            rows = db.execute('''
                SELECT f.file_id, f.encounter_id, f.relative_path, f.size_bytes, f.sha256, f.kind,
                       f.document_type, f.classification_reason, f.source_present,
                       (SELECT max(p.parse_id) FROM parses AS p WHERE p.file_id = f.file_id) AS latest_parse_id
                FROM files AS f JOIN encounters AS e USING (encounter_id)
                WHERE f.is_current = 1 AND f.kind = ? AND f.file_id > ?
                    AND ((? IS NULL AND e.patient_id IS NULL) OR f.encounter_id = ?)
                ORDER BY f.file_id LIMIT ?
            ''', (kind, after, encounter_id, encounter_id, max(1, min(limit, 100))))
            return [dict(row) for row in rows]

    def document(self, file_id: int) -> tuple[dict, Path]:
        with self.connect() as db:
            row = db.execute('''
                SELECT f.*, e.patient_id, e.phase, e.encounter_date
                FROM files AS f JOIN encounters AS e USING (encounter_id)
                WHERE f.file_id = ? AND f.kind = 'pdf'
            ''', (file_id,)).fetchone()
        if row is None:
            raise ValueError('找不到此 PDF 文件 ID')
        path = self.object_path(row['sha256'])
        if not path.is_file():
            raise ValueError('原始 PDF 快照缺失，请重新导入源资料')
        return dict(row), path

    def file_location(self, file_id: int) -> dict:
        with self.connect() as db:
            row = db.execute('''
                SELECT f.file_id, f.relative_path, f.sha256, f.is_current, f.source_present,
                       s.kind AS source_kind, s.location
                FROM files AS f JOIN sources AS s USING (source_id)
                WHERE f.file_id = ?
            ''', (file_id,)).fetchone()
        if row is None:
            raise ValueError('找不到此文件 ID')
        origin = Path(row['location'])
        chain = row['relative_path'].split('!/')
        location = origin / Path(chain[0]) if row['source_kind'] == 'directory' else origin
        result = {'file_id': file_id, 'source_kind': row['source_kind'], 'source_path': str(location),
                  'source_present': bool(row['source_present']) and location.is_file(), 'current': bool(row['is_current'])}
        if row['source_kind'] != 'directory':
            result['member'] = row['relative_path']
        if len(chain) > 1:
            result['archive_chain'] = chain
        if row['sha256']:
            result['local_snapshot'] = str(self.object_path(row['sha256']))
        return result
