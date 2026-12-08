"""Loopback workbench for parsing, recognising and filing case materials."""

import argparse
import hashlib
import io
import json
import os
import zipfile
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
from typing import Literal
from urllib.parse import quote

import anyio
from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageOps
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .asset_analysis import get_report
from .filing import FOLDER, PATIENT_FOLDER, TYPES, complete_material, file_suffix, filed_original, latest_pdf_parse
from .knowledge import create_knowledge_base, find_filed_files, knowledge_base, list_knowledge_bases, list_sources, search_text
from .photo_view import MAX_PIXELS, PHOTO_VIEWS, available
from .material_identity import filename_fields
from .store import PROJECT, json_text
from .web_jobs import JobError, Jobs, MAX_FILE, MAX_FOLDER_FILES, READY


STATIC = Path(__file__).with_name('web_static')
UPLOAD_CHUNK = 32 * 1024**2
CHINA_TIME = timezone(timedelta(hours=8))
KINDS = """CASE WHEN m.modality='image' THEN 'photo'
    WHEN m.modality IN ('dicom','pdf','office','model','structured','text') THEN m.modality ELSE 'other' END"""
INCLUDE = """m.node_kind='file' AND m.sha256 IS NOT NULL
    AND m.role NOT IN ('support','prediction','incomplete') AND m.format!='windows_executable'"""
ARCHIVE_TIME = """CASE WHEN f.state='filed' THEN coalesce(nullif(f.filed_at,''),nullif(f.updated_at,'')) END"""
JOINS = """LEFT JOIN material_filing f USING(entry_id)
    LEFT JOIN named_materials n USING(material_id) LEFT JOIN encounters e USING(encounter_id)
    LEFT JOIN patients p ON p.patient_id=e.patient_id LEFT JOIN patient_folders pf ON pf.patient_id=n.subject_key"""


class UploadItem(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(min_length=1, max_length=180)
    size: int = Field(ge=0, le=MAX_FILE, strict=True)
    relative_path: str | None = Field(default=None, min_length=3, max_length=900)
    modified_ms: int | None = Field(default=None, strict=True, ge=0, le=8_640_000_000_000_000)


class NewJob(BaseModel):
    model_config = ConfigDict(extra='forbid')
    label: str = Field(default='', max_length=100)
    operation: Literal['intake', 'merge_database'] = 'intake'
    patient_name: str | None = Field(default=None, max_length=100)
    material_date: str | None = Field(default=None, max_length=16)
    files: list[UploadItem] = Field(min_length=1, max_length=MAX_FOLDER_FILES)


class Completion(BaseModel):
    model_config = ConfigDict(extra='forbid')
    patient_name: str = Field(min_length=1, max_length=100)
    material_date: str = Field(min_length=10, max_length=10)
    view: str | None = Field(default=None, max_length=24)


class LocalMerge(BaseModel):
    model_config = ConfigDict(extra='forbid')
    path: str = Field(min_length=1, max_length=2048)


class KnowledgeSource(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: Literal['batch', 'patient', 'library']
    id: str = Field(min_length=1, max_length=128)


class FileSearchSelection(BaseModel):
    model_config = ConfigDict(extra='forbid')
    prefix: str = Field(min_length=1, max_length=100)
    revision: str = Field(pattern=r'^[0-9a-f]{64}$')


class NewKnowledgeBase(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(min_length=1, max_length=80)
    sources: list[KnowledgeSource] = Field(default_factory=list, max_length=2000)
    entries: list[int] = Field(default_factory=list, max_length=30000)
    file_searches: list[FileSearchSelection] = Field(default_factory=list, max_length=2000)


def archive_time(value):
    if not value:
        return None
    try:
        timestamp = datetime.fromisoformat(value)
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        return timestamp.astimezone(CHINA_TIME).isoformat(timespec='seconds')
    except (OverflowError, ValueError):
        return None


def digest_path(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def in_job(jobs, job_id):
    if not job_id:
        return '', ()
    job = jobs.get(job_id)
    if job['status'] not in READY:
        raise JobError('任务完成后可以查看此批资料', 409)
    result = job['result'] or {}
    if job['operation'] == 'merge_database':
        batches = result.get('batch_ids') or []
        return (' AND m.batch_id IN (SELECT value FROM json_each(?))', (json_text(batches),)) if batches else ('', ())
    batch = result.get('batch_id') or result.get('batch', {}).get('batch_id')
    if batch is None and job['operation'] != 'existing':
        raise JobError('此批资料缺少已入库的批次编号', 404)
    return (' AND m.batch_id=?', (batch,)) if batch is not None else ('', ())


def knowledge_scope(knowledge):
    if not knowledge:
        return '', ()
    return (""" AND m.entry_id IN (SELECT min(f.entry_id)
        FROM knowledge_base_members k JOIN material_filing f USING(material_id)
        WHERE k.knowledge_id=? AND f.state='filed' GROUP BY k.material_id)""", (knowledge,))


def entries(store, where, values, limit=101, *, sort='', after=None, historical=False):
    source = 'manifest_entries' if historical else 'current_manifest'
    order = 'm.entry_id'
    with store.connect() as db:
        db.create_function('casebook_search', 1, search_text, deterministic=True)
        if sort:
            direction, later = ('DESC', '<') if sort == 'newest' else ('ASC', '>')
            order = f'({ARCHIVE_TIME}) IS NULL, ({ARCHIVE_TIME}) {direction}, m.entry_id {direction}'
            if after:
                anchor = db.execute(f'SELECT {ARCHIVE_TIME} FROM material_filing f WHERE entry_id=?', (after,)).fetchone()
                time = anchor[0] if anchor else None
                if time is None:
                    where += f' AND ({ARCHIVE_TIME}) IS NULL AND m.entry_id {later} ?'
                    values += (after,)
                else:
                    where += f""" AND (({ARCHIVE_TIME}) IS NULL OR ({ARCHIVE_TIME}) {later} ?
                        OR (({ARCHIVE_TIME})=? AND m.entry_id {later} ?))"""
                    values += (time, time, after)
        elif after is not None:
            where += ' AND m.entry_id>?'
            values += (after,)
        return [dict(row) for row in db.execute(f"""SELECT m.entry_id,m.raw_name,m.relative_path AS input_path,
            m.modality,m.format,m.declared_bytes AS size_bytes,m.issue,m.sha256,
            coalesce(f.type,{KINDS}) AS type,f.view,f.suggested_view,f.score,
            coalesce(f.patient_name,p.display_name) AS patient_name,
            coalesce(f.material_date,e.encounter_date) AS material_date,
            coalesce(f.state,'pending') AS state,f.reasons_json,f.evidence_json,f.parse_id,
            n.relative_path AS archive_path,m.file_id,n.subject_key AS archive_patient_id,
            pf.folder_name AS patient_folder,f.filed_at,f.updated_at AS last_registered_at
            FROM {source} m {JOINS} WHERE {INCLUDE} {where} ORDER BY {order} LIMIT ?""", (*values, limit))]


def visible(row):
    result = dict(row)
    last_registered_at = result.pop('last_registered_at')
    result['filed_at_historical'] = result['state'] == 'filed' and not result['filed_at']
    result['filed_at'] = archive_time(result['filed_at'] or (last_registered_at if result['filed_at_historical'] else None))
    result['reasons'] = json.loads(result.pop('reasons_json') or '[]')
    result['evidence'] = json.loads(result.pop('evidence_json') or '{}')
    if result['state'] == 'pending':
        name, day = filename_fields(result['input_path'])
        if name and (not result['patient_name'] or result['evidence'].get('name') in ('input', None)):
            result['patient_name'] = name
            result['evidence']['name'] = 'filename'
            result['reasons'] = [reason for reason in result['reasons'] if reason != 'missing_name']
        if day and not result['material_date']:
            result['material_date'] = day
            result['evidence']['date'] = 'filename'
            result['reasons'] = [reason for reason in result['reasons'] if reason != 'missing_date']
    result.pop('sha256')
    result.pop('file_id')
    return result


def photo_preview(path):
    with Image.open(path) as original:
        if original.width * original.height > MAX_PIXELS:
            raise ValueError('照片超过预览像素上限')
        original.draft('RGB', (1200, 1200))
        photo = ImageOps.exif_transpose(original).convert('RGB')
        photo.thumbnail((1000, 760))
        with io.BytesIO() as out:
            photo.save(out, 'JPEG', quality=87)
            return out.getvalue()


def create_app(workspace=None, existing=None):
    workspace = Path(workspace or PROJECT / 'web-data')
    existing = Path(existing or PROJECT / 'data')

    @asynccontextmanager
    async def lifespan(app):
        jobs = Jobs(workspace, existing)
        app.state.jobs = jobs
        try:
            yield
        finally:
            await anyio.to_thread.run_sync(jobs.close)

    app = FastAPI(title='本机病例资料入库', lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=['127.0.0.1', 'localhost'])

    @app.middleware('http')
    async def local_requests(request, call_next):
        if request.headers.get('origin') not in (None, str(request.base_url).rstrip('/')):
            return JSONResponse({'detail': '请从本机病例库页面操作'}, status_code=403)
        if request.method in ('POST', 'PUT') and request.headers.get('x-casebook-request') != '1':
            return JSONResponse({'detail': '缺少本机请求标记'}, status_code=403)
        response = await call_next(request)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['Content-Security-Policy'] = ("default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        return response

    @app.exception_handler(JobError)
    async def job_error(_, error):
        return JSONResponse({'detail': str(error)}, status_code=error.status_code)

    @app.get('/')
    def home():
        return FileResponse(STATIC / 'index.html', media_type='text/html')

    @app.get('/api/health')
    def health():
        return {'app': 'casebook-local', 'status': 'ok'}

    @app.get('/api/config')
    def config(request: Request):
        store = request.app.state.jobs.master
        return {'version': '3.5.4', 'library_directory': str(store.root / FOLDER),
                'patient_directory': str(store.root / PATIENT_FOLDER),
                'max_files': 200, 'max_folder_files': MAX_FOLDER_FILES, 'max_file_bytes': MAX_FILE,
                'upload_chunk_bytes': UPLOAD_CHUNK, 'types': TYPES, 'views': PHOTO_VIEWS,
                'photo_recognition': available()}

    @app.get('/api/jobs')
    def jobs_list(request: Request):
        return request.app.state.jobs.list()

    @app.post('/api/jobs', status_code=201)
    def jobs_create(payload: NewJob, request: Request):
        return request.app.state.jobs.create(payload.label, [item.model_dump() for item in payload.files],
                                           patient_name=payload.patient_name, day=payload.material_date,
                                           operation=payload.operation)

    @app.post('/api/jobs/organize', status_code=202)
    def jobs_organize(request: Request):
        return request.app.state.jobs.start_existing()

    @app.post('/api/jobs/patient-folders', status_code=202)
    def jobs_patient_folders(request: Request):
        return request.app.state.jobs.start_existing('patient_folders')

    @app.post('/api/jobs/merge-local', status_code=202)
    def jobs_merge_local(request: Request, payload: LocalMerge):
        return request.app.state.jobs.start_local_merge(payload.path)

    @app.get('/api/jobs/{job_id}')
    def jobs_get(job_id: str, request: Request, files: bool = False):
        row = request.app.state.jobs.get(job_id)
        if not files:
            row.pop('files', None)
        return row

    @app.post('/api/jobs/{job_id}/start', status_code=202)
    def jobs_start(job_id: str, request: Request, retry: bool = False):
        row = request.app.state.jobs.start(job_id, retry)
        row.pop('files', None)
        return row

    @app.put('/api/jobs/{job_id}/files/{slot}')
    async def upload(job_id: str, slot: int, request: Request):
        jobs = request.app.state.jobs
        item = jobs.claim_upload(job_id, slot)
        if item['status'] == 'ready':
            return {'status': 'ready', 'received_bytes': item['size_bytes']}
        target = jobs.upload_path(job_id, slot, item['filename'], item['relative_path'])
        partial = jobs.path(job_id) / f'.receiving-{slot}'
        checkpoint = item['received_bytes']
        received = 0
        committed = False
        try:
            if checkpoint and not partial.is_file() and target.is_file() and target.stat().st_size == item['size_bytes']:
                os.replace(target, partial)
            if checkpoint and (not partial.is_file() or partial.stat().st_size < checkpoint):
                checkpoint = 0
                raise JobError('本机上传片段缺失，请重新选择原文件以恢复', 409)
            start, length = 0, item['size_bytes']
            if content_range := request.headers.get('content-range'):
                matched = re.fullmatch(r'bytes ([0-9]{1,15})-([0-9]{1,15})/([0-9]{1,15})', content_range)
                if not matched:
                    raise JobError('上传分段格式不正确', 416)
                start, end, total = map(int, matched.groups())
                length = end - start + 1
                if total != item['size_bytes'] or end >= total or not 1 <= length <= UPLOAD_CHUNK:
                    raise JobError('分段超出文件大小或单段上限', 416)
                if start != checkpoint:
                    raise JobError(f'本机已接收 {checkpoint} 字节，请继续此任务以恢复上传', 409)
            else:
                checkpoint = 0
            hasher = hashlib.sha256() if not start and length == item['size_bytes'] else None
            target.parent.mkdir(parents=True, exist_ok=True)
            async with await anyio.open_file(partial, 'r+b' if start else 'wb') as out:
                if start:
                    await out.seek(start)
                    await out.truncate(start)
                async for chunk in request.stream():
                    received += len(chunk)
                    if received > length:
                        raise JobError('实际上传大小超过申报值', 413)
                    if hasher is not None:
                        hasher.update(chunk)
                    await out.write(chunk)
                await out.flush()
                await anyio.to_thread.run_sync(os.fsync, out.wrapped.fileno())
            if received != length:
                raise JobError('上传尚未完整，请重试')
            offset = start + received
            if offset < item['size_bytes']:
                jobs.finish_upload(job_id, slot, None, offset)
                committed = True
                return {'status': 'pending', 'received_bytes': offset}
            digest = hasher.hexdigest() if hasher is not None else await anyio.to_thread.run_sync(digest_path, partial)
            os.replace(partial, target)
            jobs.finish_upload(job_id, slot, digest, offset)
            committed = True
            return {'status': 'ready', 'received_bytes': offset}
        finally:
            if not committed:
                try:
                    if not checkpoint:
                        partial.unlink(missing_ok=True)
                finally:
                    jobs.finish_upload(job_id, slot, None, checkpoint)

    @app.get('/api/knowledge-bases')
    def list_libraries(request: Request):
        return {'libraries': list_knowledge_bases(request.app.state.jobs.master)}

    @app.get('/api/knowledge-bases/sources')
    def merge_sources(request: Request, kind: Literal['batch', 'patient', 'library']):
        jobs = request.app.state.jobs
        rows = list_sources(jobs.master, kind)
        if kind == 'batch':
            with jobs.connect() as db:
                labels = dict(db.execute("""SELECT cast(coalesce(json_extract(result_json,'$.batch_id'),
                    json_extract(result_json,'$.batch.batch_id')) AS text),label FROM jobs
                    WHERE operation='intake' AND json_valid(result_json) ORDER BY created_at"""))
            for item in rows:
                label = labels.get(item['id']) or Path(item['label']).name
                item['label'] = f"批次 {item['id']}" + (f' · {label}' if label and label != 'uploads' else '')
        for item in rows:
            item['added_at'] = archive_time(item['added_at'])
        return {'sources': rows}

    @app.get('/api/knowledge-bases/files')
    def merge_files(request: Request, prefix: str = Query(..., min_length=1, max_length=100),
                    offset: int = Query(0, ge=0)):
        return find_filed_files(request.app.state.jobs.master, prefix, offset)

    @app.post('/api/knowledge-bases', status_code=201)
    def merge_library(payload: NewKnowledgeBase, request: Request):
        try:
            return create_knowledge_base(request.app.state.jobs.master, payload.name,
                                         [(source.kind, source.id) for source in payload.sources], payload.entries,
                                         [(selection.prefix, selection.revision) for selection in payload.file_searches])
        except ValueError as exc:
            raise JobError(str(exc), 422) from exc

    @app.get('/api/materials/summary')
    def summary(request: Request, job_id: str = '', patient: str = Query('', max_length=128),
                knowledge: str = Query('', max_length=64)):
        jobs = request.app.state.jobs
        where, values = in_job(jobs, job_id)
        scope, params = knowledge_scope(knowledge)
        where += scope
        values += params
        saved_library = knowledge_base(jobs.master, knowledge) if knowledge else None
        if knowledge and not saved_library:
            raise JobError('找不到此数据库', 404)
        if patient:
            where += ' AND coalesce(n.subject_key,e.patient_id)=?'
            values += (patient,)
        source = 'manifest_entries' if knowledge else 'current_manifest'
        with jobs.master.connect() as db:
            rows = [dict(row) for row in db.execute(f"""SELECT coalesce(f.type,{KINDS}) AS type,
                count(DISTINCT CASE WHEN f.state='filed' THEN f.material_id END) AS files,
                count(*) FILTER(WHERE f.state='filed') AS filed,
                count(*) FILTER(WHERE f.state='pending' OR f.state IS NULL) AS pending
                FROM {source} m {JOINS} WHERE {INCLUDE} {where} GROUP BY 1""", values)]
            person = db.execute("""SELECT p.display_name,pf.folder_name FROM patients p
                LEFT JOIN patient_folders pf USING(patient_id) WHERE p.patient_id=?""", (patient,)).fetchone() if patient else None
        return {'types': rows, 'patient': dict(person) if person else None, 'knowledge': saved_library}

    @app.get('/api/materials')
    def materials(request: Request, job_id: str = '', type: str = '',
                  state: Literal['', 'filed', 'pending'] = '',
                  query: str = Query('', max_length=100), after: int = Query(0, ge=0),
                  patient: str = Query('', max_length=128), knowledge: str = Query('', max_length=64),
                  sort: Literal['', 'newest', 'oldest'] = ''):
        jobs = request.app.state.jobs
        where, values = in_job(jobs, job_id)
        scope, params = knowledge_scope(knowledge)
        where += scope
        values += params
        if type:
            if type not in TYPES:
                raise JobError('未知的文件类型')
            where += f' AND coalesce(f.type,{KINDS})=?'
            values += (type,)
        if patient:
            where += ' AND coalesce(n.subject_key,e.patient_id)=?'
            values += (patient,)
        if state:
            where += " AND coalesce(f.state,'pending')=?"
            values += (state,)
        if token := search_text(query):
            where += """ AND (instr(casebook_search(f.patient_name),?)>0
                OR instr(casebook_search(p.display_name),?)>0 OR instr(casebook_search(m.relative_path),?)>0
                OR instr(casebook_search(m.raw_name),?)>0 OR instr(casebook_search(n.relative_path),?)>0
                OR instr(coalesce(f.material_date,e.encounter_date,''),?)>0"""
            values += (token,) * 6
            if knowledge:
                where += """ OR EXISTS (SELECT 1 FROM material_filing alt JOIN manifest_entries original USING(entry_id)
                    WHERE alt.material_id=f.material_id AND alt.state='filed'
                    AND (instr(casebook_search(original.raw_name),?)>0
                         OR instr(casebook_search(original.relative_path),?)>0))"""
                values += (token, token)
            where += ')'
        rows = entries(jobs.master, where, values, 51, sort=sort, after=after, historical=bool(knowledge))
        return {'items': [visible(row) for row in rows[:50]],
                'next': rows[49]['entry_id'] if len(rows) > 50 else None}

    def selected(request, entry_id):
        store = request.app.state.jobs.master
        rows = entries(store, ' AND m.entry_id=?', (entry_id,), 1)
        if not rows:
            rows = entries(store, """ AND m.entry_id=? AND f.state='filed'
                AND EXISTS (SELECT 1 FROM knowledge_base_members k WHERE k.material_id=f.material_id)""",
                (entry_id,), 1, historical=True)
        if not rows:
            raise JobError('找不到此原件', 404)
        return store, rows[0]

    @app.get('/api/materials/{entry_id}')
    def material(request: Request, entry_id: int):
        store, row = selected(request, entry_id)
        result = visible(row)
        if (result['state'] == 'pending' and result['patient_name'] and not result['material_date']
                and not any('conflict' in reason for reason in result['reasons'])):
            with store.connect() as db:
                prior = filed_original(db, row['sha256'], result['patient_name'])
            if prior:
                result['material_date'] = prior[0]
                result['evidence']['date'] = 'original'
                result['reasons'] = [reason for reason in result['reasons'] if reason != 'missing_date']
        report = get_report(store, row['sha256'], row['format'], limit=15)
        expected = file_suffix(row)
        actual = Path(row['raw_name']).suffix.casefold()
        aliases = {'.jpg': {'.jpeg', '.jpe', '.jfif'}, '.tif': {'.tiff'}, '.dcm': {'.dicom'},
                   '.ole': {'.doc', '.xls', '.ppt'}}
        if row['format'] != 'unknown' and actual != expected and actual not in aliases.get(expected, set()):
            result['detected_extension'] = expected
        if report:
            result['analysis'] = {**report, 'records': [{
                'ref': block['ref'], 'text': str(block.get('text', ''))[:450]} for block in report['records']]}
        if row['format'] == 'pdf':
            result['can_parse_fdi'] = row['file_id'] is not None and row['issue'] != 'invalid_pdf'
            parse = latest_pdf_parse(store, row['sha256'])
            if parse:
                result['mineru'] = {'page_count': parse['page_count'], 'quality_status': parse['quality_status'],
                                    'excerpt': parse['markdown'][:4000]}
                result['parse_id'] = parse['parse_id']
                if parse['engine'] == 'fdi':
                    result['fdi'] = json.loads(parse['fdi_json'] or 'null')
        return result

    @app.post('/api/materials/{entry_id}/fdi', status_code=202)
    def parse_fdi(request: Request, entry_id: int):
        _, row = selected(request, entry_id)
        if row['format'] != 'pdf' or row['file_id'] is None or row['issue'] == 'invalid_pdf':
            raise JobError('此资料缺少可读取的病例 PDF', 422)
        return request.app.state.jobs.start_fdi(row['file_id'], row['sha256'])

    def fdi_package(request, entry_id):
        store, row = selected(request, entry_id)
        parse = latest_pdf_parse(store, row['sha256']) if row['format'] == 'pdf' else None
        if not parse or parse['engine'] != 'fdi':
            raise JobError('此文件暂无牙位解析结果', 404)
        path = store.object_path(parse['raw_sha256'])
        if not path.is_file() or not zipfile.is_zipfile(path):
            raise JobError('此结果暂无牙位解析 ZIP', 404)
        return row, path

    @app.get('/api/materials/{entry_id}/fdi/package')
    def download_fdi(request: Request, entry_id: int):
        row, path = fdi_package(request, entry_id)
        filename = Path(row['archive_path'] or row['raw_name']).stem + '_牙位解析.zip'
        return FileResponse(path, filename=filename, media_type='application/zip')

    @app.get('/api/materials/{entry_id}/fdi/crops/{identity}.png')
    def crop_fdi(request: Request, entry_id: int, identity: str):
        if not re.fullmatch(r'p[0-9]{4,}_d[0-9]{3}', identity):
            raise JobError('牙位裁图编号无效', 404)
        _, path = fdi_package(request, entry_id)
        with zipfile.ZipFile(path) as archive:
            try:
                crop = archive.getinfo(f'tooth_notation_crops/{identity}.png')
            except KeyError:
                raise JobError('找不到这张牙位裁图', 404) from None
            if crop.file_size > 2 * 1024**2:
                raise JobError('牙位裁图超过预览大小上限', 422)
            return Response(archive.read(crop), media_type='image/png')

    @app.get('/api/materials/{entry_id}/file')
    def original(request: Request, entry_id: int):
        store, row = selected(request, entry_id)
        if row['archive_path']:
            base = (store.root / FOLDER).resolve()
            path = (base / row['archive_path']).resolve()
            if not path.is_relative_to(base):
                raise JobError('分类文件路径无效', 404)
            filename = path.name
        else:
            path = store.object_path(row['sha256'])
            filename = row['raw_name']
        if not path.is_file():
            raise JobError('找不到该资料文件', 404)
        return FileResponse(path, filename=filename, media_type='application/octet-stream')

    @app.get('/api/materials/{entry_id}/preview')
    def preview(request: Request, entry_id: int):
        store, row = selected(request, entry_id)
        if row['modality'] != 'image':
            raise JobError('只有照片可以预览', 404)
        try:
            photo = photo_preview(store.object_path(row['sha256']))
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            raise JobError('照片无法预览', 422) from exc
        return Response(photo, media_type='image/jpeg')

    @app.get('/api/materials/{entry_id}/parsed-text')
    def parsed_text(request: Request, entry_id: int):
        store, row = selected(request, entry_id)
        item = latest_pdf_parse(store, row['sha256']) if row['format'] == 'pdf' else None
        if not item:
            raise JobError('未找到 MinerU 解析结果', 404)
        filename = Path(row['archive_path'] or row['raw_name']).stem + '.md'
        return Response(item['markdown'], media_type='text/plain',
                        headers={'Content-Disposition': "attachment; filename*=utf-8''" + quote(filename, safe='')})

    @app.post('/api/materials/{entry_id}/complete')
    def complete(request: Request, entry_id: int, payload: Completion):
        store, _ = selected(request, entry_id)
        try:
            complete_material(store, entry_id, payload.patient_name, payload.material_date, payload.view)
        except (ValueError, OSError) as error:
            raise JobError(str(error) if isinstance(error, ValueError) else '分类文件写入失败', 422) from error
        return material(request, entry_id)

    app.mount('/static', StaticFiles(directory=STATIC), name='static')
    return app


def main():
    import uvicorn

    parser = argparse.ArgumentParser(description='本机病例资料入库')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--workspace', type=Path)
    parser.add_argument('--existing', type=Path)
    args = parser.parse_args()
    print(f'病例库网页 http://127.0.0.1:{args.port}', flush=True)
    uvicorn.run(create_app(args.workspace, args.existing), host='127.0.0.1', port=args.port,
                access_log=False, log_level='warning')


if __name__ == '__main__':
    main()
