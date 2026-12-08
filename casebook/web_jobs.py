"""Local uploads and persistent intake jobs for one case library."""

import json
import logging
import os
import re
import shutil
import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from .catalog import intake_inventory, verify, verify_received_batch
from .database_merge import MERGE_EXTENSIONS, SQLITE_EXTENSIONS, file_hash, merge_database
from .filing import organize_patient_folders, prepare_materials
from .intake import import_source
from .material_identity import material_day, usable_name
from .parsing import parse_document
from .store import Store, json_text


MAX_FILE = 8 * 1024**3
MAX_TOTAL = 32 * 1024**3
MAX_FOLDER_FILES = 30_000
READY = {'complete', 'needs_review'}
WORKING = {'queued', 'importing', 'verifying', 'analysing'}
SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'uploading',
    message TEXT NOT NULL DEFAULT '等待上传文件',
    discovered INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    result_json TEXT,
    error TEXT,
    patient_name TEXT,
    material_date TEXT,
    operation TEXT NOT NULL DEFAULT 'intake'
);
CREATE TABLE IF NOT EXISTS uploads (
    job_id TEXT NOT NULL REFERENCES jobs,
    slot INTEGER NOT NULL,
    filename TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    sha256 TEXT,
    relative_path TEXT,
    received_bytes INTEGER NOT NULL DEFAULT 0,
    modified_ms INTEGER,
    PRIMARY KEY(job_id,slot)
);
"""


class JobError(ValueError):
    def __init__(self, message, status_code=400):
        super().__init__(message)
        self.status_code = status_code


def safe_filename(name):
    if (not name or len(name) > 180 or name in ('.', '..') or name.endswith((' ', '.'))
            or re.search(r'[\\/:*?"<>|\x00-\x1f]', name)
            or re.fullmatch(r'(?i)(CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³])', name.split('.')[0].rstrip())):
        raise JobError('文件名含路径或不支持的字符，请重命名后上传')
    return name


def safe_upload_path(relative_path, name):
    parts = relative_path.split('/')
    if not 2 <= len(parts) <= 40 or len(relative_path) > 900 or parts[-1] != name:
        raise JobError('文件夹层级或文件路径无效')
    return tuple(safe_filename(part) for part in parts)


def check_folder(files):
    directories, targets = {}, set()
    for item in files:
        path = item.get('relative_path')
        if path is None:
            raise JobError('请单独选择散文件或一个文件夹')
        parts = safe_upload_path(path, item['name'])
        keys = tuple(part.casefold() for part in parts)
        if keys in targets:
            raise JobError('文件夹含重复路径')
        targets.add(keys)
        for level in range(1, len(parts)):
            if directories.setdefault(keys[:level], parts[:level]) != parts[:level]:
                raise JobError('文件夹有大小写冲突')
    if targets & directories.keys() or len({path[0] for path in targets}) != 1:
        raise JobError('请选择单个文件夹，文件名和目录名不能冲突')


class Jobs:
    def __init__(self, root, master=None):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.lockfile = (self.root / 'service.lock').open('a+b')
        self.lockfile.seek(0, os.SEEK_END)
        if not self.lockfile.tell():
            self.lockfile.write(b'0')
            self.lockfile.flush()
        self.lockfile.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.lockfile.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.lockfile.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.lockfile.close()
            raise JobError('已有一个病例库服务在使用此目录', 409) from None
        try:
            self.master = Store(master or self.root / 'master')
            with self.connect() as db:
                db.executescript(SCHEMA)
                columns = {row['name'] for row in db.execute('PRAGMA table_info(jobs)')}
                for column, declaration in (('operation', "TEXT NOT NULL DEFAULT 'intake'"),
                                            ('patient_name', 'TEXT'), ('material_date', 'TEXT')):
                    if column not in columns:
                        db.execute(f'ALTER TABLE jobs ADD COLUMN {column} {declaration}')
                uploads = {row['name'] for row in db.execute('PRAGMA table_info(uploads)')}
                for column, declaration in (('relative_path', 'TEXT'), ('received_bytes', 'INTEGER NOT NULL DEFAULT 0'),
                                            ('modified_ms', 'INTEGER')):
                    if column not in uploads:
                        db.execute(f'ALTER TABLE uploads ADD COLUMN {column} {declaration}')
                db.execute("UPDATE uploads SET status='pending' WHERE status='sending'")
                db.execute("""UPDATE jobs SET status='queued',message='服务恢复，正在等待继续处理'
                    WHERE operation IN ('intake','existing','fdi','merge_database','patient_folders')
                    AND status IN ('importing','verifying','analysing','graphing','exporting')""")
                pending = [row[0] for row in db.execute("""SELECT job_id FROM jobs
                    WHERE operation IN ('intake','existing','fdi','merge_database','patient_folders')
                    AND status='queued' ORDER BY created_at, rowid""")]
        except BaseException:
            self.lockfile.close()
            raise
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='casebook-intake')
        for job_id in pending:
            self.worker.submit(self.build, job_id)

    def close(self):
        self.worker.shutdown(wait=True)
        self.lockfile.close()

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.root / 'jobs.sqlite3', timeout=30)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA foreign_keys=ON')
            with db:
                yield db
        finally:
            db.close()

    def path(self, job_id):
        if not re.fullmatch('[0-9a-f]{32}', job_id):
            raise JobError('无效的任务编号', 404)
        return self.root / job_id

    def get(self, job_id):
        self.path(job_id)
        with self.connect() as db:
            row = db.execute("""SELECT * FROM jobs WHERE job_id=?
                AND operation IN ('intake','existing','fdi','merge_database','patient_folders')""",
                             (job_id,)).fetchone()
            if row is None:
                raise JobError('找不到这个入库任务', 404)
            result = dict(row)
            result['files'] = [dict(entry) for entry in db.execute("""SELECT slot,filename,size_bytes,status,
                relative_path,received_bytes,modified_ms FROM uploads WHERE job_id=? ORDER BY slot""", (job_id,))]
        result['result'] = json.loads(result.pop('result_json') or 'null')
        result.pop('patient_id', None)
        return result

    def list(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute("""SELECT j.job_id,j.label,j.status,j.message,j.operation,
                j.updated_at,count(u.slot) AS input_files FROM jobs j LEFT JOIN uploads u USING(job_id)
                WHERE j.operation IN ('intake','existing','merge_database','patient_folders') GROUP BY j.job_id
                ORDER BY j.created_at DESC, j.rowid DESC LIMIT 15""")]

    def create(self, label, files, *, patient_name=None, day=None, operation='intake'):
        folder = any(item.get('relative_path') is not None for item in files)
        if operation == 'merge_database':
            if (folder or len(files) != 1 or patient_name or day
                    or Path(files[0]['name']).suffix.casefold() not in MERGE_EXTENSIONS):
                raise JobError('合并时请选择一份病例库 SQLite 或完整备份 ZIP')
        limit = MAX_FOLDER_FILES if folder else 200
        if not 1 <= len(files) <= limit:
            raise JobError(f'每批请选择 1 至 {limit:,} 个文件')
        if folder:
            check_folder(files)
        total = 0
        for item in files:
            safe_filename(item['name'])
            if operation == 'intake' and Path(item['name']).suffix.casefold() in SQLITE_EXTENSIONS:
                raise JobError('病例库 SQLite 请通过数据库备份恢复接口导入')
            if not 0 <= item['size'] <= MAX_FILE:
                raise JobError('单个上传文件最大为 8 GiB')
            total += item['size']
        if total > MAX_TOTAL:
            raise JobError('每批文件合计最大为 32 GiB')
        if min(shutil.disk_usage(self.root).free, shutil.disk_usage(self.master.root).free) < 2 * total + 512 * 1024**2:
            raise JobError('磁盘空间不足以接收和归档这批资料', 507)
        if patient_name and not (patient_name := usable_name(patient_name)):
            raise JobError('请输入有效的患者姓名')
        if day and not (day := material_day(day)):
            raise JobError('请输入有效的资料日期')
        first = files[0].get('relative_path') or files[0]['name']
        label = label.strip() or first.split('/')[0]
        job_id = uuid.uuid4().hex
        self.path(job_id).mkdir()
        with self.connect() as db:
            title = '合并数据库备份 · ' + label if operation == 'merge_database' else label
            db.execute('INSERT INTO jobs(job_id,label,patient_name,material_date,operation) VALUES(?,?,?,?,?)',
                       (job_id, title[:100], patient_name, day, operation))
            db.executemany("""INSERT INTO uploads(job_id,slot,filename,size_bytes,relative_path,modified_ms)
                VALUES(?,?,?,?,?,?)""", ((job_id, i, item['name'], item['size'], item.get('relative_path'),
                                            item.get('modified_ms')) for i, item in enumerate(files)))
        return self.get(job_id)

    def claim_upload(self, job_id, slot):
        self.path(job_id)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("""SELECT u.*,j.status AS job_status FROM uploads u JOIN jobs j USING(job_id)
                WHERE job_id=? AND slot=? AND j.operation IN ('intake','merge_database')""", (job_id, slot)).fetchone()
            if row is None:
                raise JobError('找不到此待上传文件', 404)
            if row['status'] == 'ready':
                return dict(row)
            if row['job_status'] != 'uploading' or row['status'] == 'sending':
                raise JobError('文件正在上传，或任务已开始处理', 409)
            db.execute("UPDATE uploads SET status='sending' WHERE job_id=? AND slot=?", (job_id, slot))
        return dict(row)

    def upload_path(self, job_id, slot, name, relative_path=None):
        uploads = self.path(job_id) / 'uploads'
        if relative_path is not None:
            return uploads / Path(*safe_upload_path(relative_path, name))
        return uploads / f'{slot:04d}' / safe_filename(name)

    def finish_upload(self, job_id, slot, digest, received=0):
        with self.connect() as db:
            db.execute('UPDATE uploads SET status=?,sha256=?,received_bytes=? WHERE job_id=? AND slot=?',
                       ('ready' if digest else 'pending', digest, received, job_id, slot))

    def start(self, job_id, retry=False):
        record = self.get(job_id)
        if record['operation'] not in ('intake', 'merge_database'):
            raise JobError('请从分类目录发起现有资料整理', 409)
        submit = False
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            status = db.execute('SELECT status FROM jobs WHERE job_id=?', (job_id,)).fetchone()[0]
            if status not in WORKING and (status not in READY or retry):
                pending = db.execute("SELECT count(*) FROM uploads WHERE job_id=? AND status!='ready'", (job_id,)).fetchone()[0]
                if pending and not record['result']:
                    raise JobError('文件还未全部上传', 409)
                db.execute("""UPDATE jobs SET status='queued',message='等待解析和入库',error=NULL,
                    updated_at=CURRENT_TIMESTAMP WHERE job_id=?""", (job_id,))
                submit = True
        if submit:
            self.worker.submit(self.build, job_id)
        return self.get(job_id)

    def start_existing(self, operation='existing'):
        label, message = {'existing': ('现有资料分类', '等待整理现有归档'),
                          'patient_folders': ('补齐患者文件夹', '等待核对患者文件夹')}[operation]
        submit = False
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            active = db.execute("""SELECT job_id FROM jobs WHERE operation=?
                AND status IN ('queued','analysing') ORDER BY rowid DESC LIMIT 1""", (operation,)).fetchone()
            if active:
                job_id = active[0]
            else:
                job_id = uuid.uuid4().hex
                db.execute("""INSERT INTO jobs(job_id,label,operation,status,message)
                    VALUES(?,?,?,'queued',?)""", (job_id, label, operation, message))
                submit = True
        if submit:
            self.worker.submit(self.build, job_id)
        return self.get(job_id)

    def start_local_merge(self, value):
        path = Path(value.strip()).expanduser()
        if not path.is_absolute() or str(path).startswith('\\\\'):
            raise JobError('请输入本机的绝对路径')
        try:
            path = path.resolve(strict=True)
            if path.is_dir():
                path = (path / 'cases.sqlite3').resolve(strict=True)
        except (OSError, ValueError):
            raise JobError('找不到该病例库或备份') from None
        if path == self.master.db_path or not path.is_file() or path.suffix.casefold() not in MERGE_EXTENSIONS:
            raise JobError('请选择另一份病例库的目录、SQLite 或完整备份 ZIP')
        job_id = uuid.uuid4().hex
        with self.connect() as db:
            db.execute("""INSERT INTO jobs(job_id,label,operation,status,message,result_json)
                VALUES(?,?,'merge_database','queued','等待校验来源病例库',?)""",
                (job_id, ('合并数据库备份 · ' + path.name)[:100], json_text({'source_path': str(path)})))
        self.worker.submit(self.build, job_id)
        return self.get(job_id)

    def start_fdi(self, file_id, digest):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            active = db.execute("""SELECT job_id FROM jobs WHERE operation='fdi'
                AND status IN ('queued','analysing') AND json_extract(result_json,'$.digest')=?
                ORDER BY rowid DESC LIMIT 1""", (digest,)).fetchone()
            if active:
                job_id = active[0]
            else:
                job_id = uuid.uuid4().hex
                db.execute("""INSERT INTO jobs(job_id,label,operation,status,message,result_json)
                    VALUES(?,'PDF 牙位识别','fdi','queued','等待解析牙位',?)""",
                    (job_id, json_text({'file_id': file_id, 'digest': digest})))
        if not active:
            self.worker.submit(self.build, job_id)
        return self.get(job_id)

    def update(self, job_id, status, message, *, discovered=None, result=None, error=None):
        with self.connect() as db:
            db.execute("""UPDATE jobs SET status=?,message=?,discovered=coalesce(?,discovered),
                result_json=coalesce(?,result_json),error=?,updated_at=CURRENT_TIMESTAMP WHERE job_id=?""",
                (status, message, discovered, json_text(result) if result is not None else None, error, job_id))

    def intake_batch(self, job):
        job_id = job['job_id']
        recorded = job['result'] or {}
        batch = recorded.get('batch_id') or recorded.get('batch', {}).get('batch_id')
        if batch and recorded.get('storage') == 'master':
            return batch
        upload_root = self.path(job_id) / 'uploads'
        with self.connect() as db:
            rows = db.execute("""SELECT slot,filename,size_bytes,sha256,relative_path FROM uploads
                WHERE job_id=? ORDER BY slot""", (job_id,)).fetchall()
        expected = {}
        for row in rows:
            path = self.upload_path(job_id, row['slot'], row['filename'], row['relative_path'])
            expected[path.relative_to(upload_root).as_posix()] = (row['size_bytes'], row['sha256'])
        self.update(job_id, 'importing', '正在识别格式并保存原件')
        report = import_source(self.master, upload_root, progress=lambda count: self.update(
            job_id, 'importing', f'已检查 {count:,} 条文件及目录记录', discovered=count),
            link_patients=True, reuse_active=True, expected_files=expected)
        if not report['active'] or report['status'] == 'failed':
            raise JobError('有文件未完整接收，请重新上传此批资料')
        self.update(job_id, 'verifying', '正在核对原件完整性', discovered=report['entries'])
        batch_id = report['batch_id']
        valid = verify_received_batch(self.master, batch_id, expected)
        if valid and report.get('reused'):
            valid = verify(self.master, hashes=True, sources=True, batch_id=batch_id)['ok']
        if not valid:
            raise JobError('文件完整性核验未通过，请检查原件后重试')
        self.update(job_id, 'analysing', '正在解析和识别资料内容',
                    result={'batch_id': report['batch_id'], 'storage': 'master'})
        return report['batch_id']

    def build(self, job_id):
        try:
            job = self.get(job_id)
            if job['operation'] == 'merge_database':
                self.build_merge(job)
                return
            if job['operation'] == 'patient_folders':
                self.update(job_id, 'analysing', '正在检查并补齐患者文件夹')
                result = organize_patient_folders(self.master, lambda message: self.update(job_id, 'analysing', message))
                status = 'needs_review' if result['failed'] else 'complete'
                message = (f"已核对 {result['folders']:,} 个患者文件夹和 {result['files']:,} 份归档文件"
                           f" · 补齐 {result['added']:,} 份")
                if result['failed']:
                    message += f" · {result['failed']:,} 份目录链接无法写入"
                self.update(job_id, status, message, result={'patient_folders': result})
                return
            if job['operation'] == 'fdi':
                file_id, digest = job['result']['file_id'], job['result']['digest']
                self.update(job_id, 'analysing', '正在识别牙位并运行 MinerU')
                result = parse_document(self.master, file_id, 'fdi', force=True)
                with self.master.connect(write=True) as db:
                    db.execute("""UPDATE material_filing SET parse_id=?,
                        updated_at=CASE WHEN state='filed' THEN updated_at ELSE CURRENT_TIMESTAMP END,
                        reasons_json=(SELECT json_group_array(value) FROM json_each(material_filing.reasons_json)
                                      WHERE value NOT IN ('mineru_failed','mineru_pending'))
                        WHERE entry_id IN (SELECT entry_id FROM manifest_entries WHERE sha256=? AND format='pdf')""",
                        (result['parse_id'], digest))
                self.update(job_id, 'complete', 'PDF 牙位解析完成',
                            result={'file_id': file_id, 'digest': digest, 'parse_id': result['parse_id']})
                return
            historical = job['operation'] == 'existing'
            batch_id = None if historical else self.intake_batch(job)
            self.update(job_id, 'analysing', '正在解析并识别可归档资料')
            counts = prepare_materials(self.master, batch_id, name=job['patient_name'], day=job['material_date'],
                                       deep=not historical, ocr=not historical,
                                       progress=lambda message: self.update(job_id, 'analysing', message))
            result = {'batch_id': batch_id, 'storage': 'master', 'counts': counts}
            if batch_id is not None:
                result['inventory'] = intake_inventory(self.master, batch_id)
            unreadable = result.get('inventory', {}).get('unreadable', 0)
            if unreadable:
                self.update(job_id, 'needs_review', f'已处理可读取的资料，{unreadable:,} 项扫描异常', result=result)
            elif batch_id is not None and not (result['inventory']['filed'] or result['inventory']['pending']):
                self.update(job_id, 'needs_review', '本批没有可入库的文件', result=result)
            elif counts['pending']:
                self.update(job_id, 'needs_review', '处理完成，部分资料待补信息', result=result)
            else:
                self.update(job_id, 'complete', '分类入库完成', result=result)
        except Exception as exc:
            logging.error('Casebook intake %s: %s', job_id, type(exc).__name__)
            message = str(exc) if isinstance(exc, (JobError, ValueError)) else '处理失败，可重试'
            self.update(job_id, 'failed', message, error=type(exc).__name__)

    def build_merge(self, job):
        job_id = job['job_id']
        source_path = (job['result'] or {}).get('source_path')
        self.update(job_id, 'verifying', '正在校验病例库和原件')
        if source_path:
            path = Path(source_path)
        else:
            with self.connect() as db:
                row = db.execute('SELECT * FROM uploads WHERE job_id=? AND slot=0', (job_id,)).fetchone()
            if not row or row['status'] != 'ready':
                raise JobError('请先上传完整的病例库备份')
            path = self.upload_path(job_id, 0, row['filename'])
            if not path.is_file() or path.stat().st_size != row['size_bytes'] or file_hash(path) != row['sha256']:
                raise JobError('上传的病例库未通过完整性核验')
        progress = lambda message: self.update(job_id, 'analysing', message)
        result = merge_database(self.master, path, progress, live=bool(source_path))
        batches = result['batch_ids']
        pending = 0
        for batch_id in batches:
            prepare_materials(self.master, batch_id, deep=False, ocr=False, progress=progress, unregistered_only=True)
            pending += intake_inventory(self.master, batch_id)['pending']
        report = {'merge': result, 'batch_ids': batches, 'pending': pending}
        if source_path:
            report['source_path'] = source_path
        message = '这份病例库已合并过' if result['duplicate'] else '已合并到本机总库'
        if pending:
            message += f' · {pending:,} 份资料待确认'
        self.update(job_id, 'needs_review' if pending else 'complete', message, result=report)
