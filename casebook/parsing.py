import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import tomllib
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal
from urllib.parse import urlsplit

import httpx
import pypdfium2 as pdfium
from .documents import PDF_LOCK
from .quality import assess

from .store import MAX_BLOB, PROJECT, Store, json_text


Engine = Literal['mineru', 'fdi']
NOTATION = re.compile(r'FDI\{([1-8A-E]*)\}\{([1-8A-E]*)\}\{([1-8A-E]*)\}\{([1-8A-E]*)\}')
PARSE_COLUMNS = 'parse_id, file_id, engine, page_count, raw_sha256, created_at'
MAX_TEXT = 32 * 1024 * 1024


@dataclass
class Parsed:
    markdown: str
    blocks: list[dict]
    sidecar: dict | list | None


def settings() -> dict:
    file = Path(os.environ.get('CASEBOOK_SETTINGS') or PROJECT / 'settings.toml')
    with file.open('rb') as stream:
        return tomllib.load(stream).get('parser', {})


def parser_target(engine: Engine) -> tuple[str, str | Path, dict]:
    config = settings()
    url = os.environ.get(f'CASEBOOK_{engine.upper()}_URL') or config.get(f'{engine}_url')
    if not url and engine == 'mineru' and config.get('mineru_cli'):
        executable = (PROJECT / config['mineru_cli']).resolve()
        if not executable.is_file():
            raise ValueError('找不到 settings.toml 配置的本机 MinerU CLI')
        return 'cli', executable, config
    if not url:
        raise ValueError(f'请在 settings.toml 配置本机 {engine}_url，或导入同一 PDF 的解析结果')
    parsed = urlsplit(url)
    if (parsed.scheme not in ('http', 'https') or parsed.hostname not in ('127.0.0.1', '::1')
            or parsed.username is not None or parsed.query or parsed.fragment
            or not parsed.path.endswith('/file_parse')):
        raise ValueError('解析地址须为本机数值回环地址及 /file_parse 路径')
    return 'http', url, config


def response_bytes(response: httpx.Response, limit: int = MAX_BLOB) -> bytes:
    if response.status_code != 200:
        raise ValueError(f'本机解析服务返回 HTTP {response.status_code}')
    chunks = bytearray()
    for chunk in response.iter_bytes():
        chunks.extend(chunk)
        if len(chunks) > limit:
            raise ValueError('解析输出超过大小上限')
    return bytes(chunks)


def request_parse(url: str, path: Path, file_id: int, engine: Engine, *, resume: str | None = None) -> bytes:
    modern = engine == 'mineru' and urlsplit(url).path.endswith('/v1/file_parse')
    if resume and (not modern or not re.fullmatch(rf'casebook-{file_id}-[a-f0-9]{{32}}', resume)):
        raise ValueError('恢复请求须使用此 PDF 对应的 MinerU 4.1 请求 ID')
    request_id = resume or f'casebook-{file_id}-{uuid.uuid4().hex}'
    with httpx.Client(timeout=httpx.Timeout(600, connect=5), trust_env=False, follow_redirects=False) as client:
        try:
            if not resume:
                with path.open('rb') as pdf:
                    field = 'file' if modern else 'files'
                    options = ({'request_id': request_id, 'wait_timeout': '0', 'page_range': 'all',
                                'ocr_mode': 'auto', 'output_formats': 'default'} if modern else
                               {'return_md': 'true', 'return_content_list': 'true',
                                'response_format_zip': 'true', 'parse_method': 'auto'})
                    with client.stream('POST', url, data=options,
                                       files={field: (f'case-{file_id}.pdf', pdf, 'application/pdf')}) as response:
                        if response.status_code != 202 or not modern:
                            return response_bytes(response)
            status_url = f'{url}/{request_id}'
            deadline = time.monotonic() + 540
            while time.monotonic() < deadline:
                with client.stream('GET', status_url, timeout=15) as response:
                    reply = json.loads(response_bytes(response, MAX_TEXT))
                if not isinstance(reply, dict) or not isinstance(reply.get('status'), str):
                    raise ValueError('MinerU 返回的请求状态格式无效')
                status = reply['status']
                if status == 'completed':
                    with client.stream('GET', f'{status_url}/result') as response:
                        return response_bytes(response)
                if status in ('failed', 'canceled', 'submission_unknown'):
                    raise ValueError(f'本机 MinerU 请求状态为 {status}，请求 ID {request_id}')
                time.sleep(2)
            raise ValueError(f'MinerU 仍在运行。可用原请求 ID 恢复收取结果 {request_id}')
        except httpx.TransportError as exc:
            suffix = f'。请求 ID {request_id}' if modern else ''
            raise ValueError(f'连接本机 {engine} 解析服务失败{suffix}') from exc


def invoke_mineru(cli, config, inputs, output, working, *, timeout=600):
    state = (PROJECT / config.get('mineru_state_dir', '.mineru-runtime/state')).resolve()
    environment = {**os.environ, 'MINERU_HOME': str(state), 'HF_HUB_CACHE': str(state / 'hub'),
                   'MINERU_MODEL_SOURCE': 'huggingface', 'HF_HUB_OFFLINE': '1',
                   'MINERU_TELEMETRY_DISABLED': '1', 'HF_HUB_DISABLE_TELEMETRY': '1', 'PYTHONUTF8': '1'}
    environment['MINERU_TOOTH_NOTATION_ENABLE'] = '0'
    environment.pop('MINERU_CONFIG', None)
    tier = config.get('mineru_tier', 'basic')
    return subprocess.run(
        [str(cli), 'parse', *map(str, inputs), '--output', str(output), '--format', 'zip',
         '--pages', 'all', '--tier', tier, '--ocr-mode', 'auto'],
        cwd=working, env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0), timeout=timeout,
    )


def read_mineru_zip(path):
    if path.stat().st_size > MAX_BLOB:
        raise ValueError('解析输出超过大小上限')
    return path.read_bytes()


def run_mineru_cli(store: Store, cli: Path, config: dict, path: Path, file_id: int) -> bytes:
    with tempfile.TemporaryDirectory(prefix='.parse-', dir=store.root) as working:
        name = Path(working) / f'case-{file_id}.pdf'
        output = Path(working) / 'parsed.zip'
        shutil.copyfile(path, name)
        try:
            result = invoke_mineru(cli, config, [name], output, working)
        except subprocess.TimeoutExpired as exc:
            raise ValueError('本机 MinerU OCR 超时，请按单份 PDF 重试') from exc
        if result.returncode or not output.is_file():
            raise ValueError(f'本机 MinerU CLI 未生成 ZIP（退出码 {result.returncode}），请检查本地模型和版本')
        return read_mineru_zip(output)


def parse_fdi_batch(store: Store, file_ids, progress=None):
    """Use one local MinerU invocation for a small group of uncached PDFs."""
    if len(file_ids) < 2:
        return
    from .fdi_output import finish_pdf, prepare_pdf

    try:
        transport, cli, config = parser_target('mineru')
    except (OSError, ValueError):
        return
    if transport != 'cli' or os.environ.get('CASEBOOK_FDI_URL') or config.get('fdi_url'):
        return
    with tempfile.TemporaryDirectory(prefix='.parse-batch-', dir=store.root) as tmp:
        root = Path(tmp)
        output = root / 'result'
        output.mkdir()
        staged = {}
        for file_id in file_ids:
            try:
                _, source = store.document(file_id)
                name = root / f'case-{file_id}.pdf'
                with PDF_LOCK, pdfium.PdfDocument(source) as document:
                    pages = len(document)
                if pages > 20 or source.stat().st_size > 32 * 1024**2:
                    continue
                prepared = prepare_pdf(source, config, name)
                if prepared.input_path != name:
                    shutil.copyfile(prepared.input_path, name)
                staged[file_id] = (name, prepared, pages)
            except (OSError, ValueError, RuntimeError):
                continue
        if not staged:
            return
        if progress:
            progress(f'正在批量识别 {len(staged)} 份 PDF 的正文和牙位')
        try:
            invoke_mineru(cli, config, [item[0] for item in staged.values()], output, root, timeout=600 * len(staged))
        except (OSError, subprocess.TimeoutExpired):
            pass
        for file_id, (name, prepared, pages) in staged.items():
            result = output / name.with_suffix('.zip').name
            if not result.is_file():
                continue
            try:
                def parse_again(path):
                    return run_mineru_cli(store, cli, config, path, file_id)

                raw = finish_pdf(prepared, read_mineru_zip(result), parse_again,
                                 lambda payload: parse_payload(payload, 'mineru', pages))
                save_parse(store, file_id, 'fdi', raw)
            except (OSError, ValueError, RuntimeError, zipfile.BadZipFile):
                continue


def read_zip(raw: bytes) -> tuple[str, object, object | None]:
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        members = [info for info in archive.infolist() if not info.is_dir()]

        def read_any(predicate, *, required=True):
            chosen = [info for info in members if predicate(PurePosixPath(info.filename).name.lower())]
            if not chosen and not required:
                return None
            if len(chosen) != 1 or chosen[0].file_size > MAX_TEXT:
                raise ValueError('结果 ZIP 缺少预期文件，包含多份结果或文本过大')
            return archive.read(chosen[0]).decode('utf-8-sig')

        markdown = read_any(lambda name: name.endswith('.md'))
        blocks = read_any(lambda name: name.endswith('_content_list.json') or name == 'content_list.json', required=False)
        if blocks is None:
            blocks = read_any(lambda name: name == 'structured_content.json' or name.endswith('_structured_content.json'))
        sidecar = read_any(lambda name: name.endswith('_tooth_notation.json') or name == 'tooth_notation.json', required=False)
        return markdown, json.loads(blocks), json.loads(sidecar) if sidecar is not None else None


def read_json(raw: bytes) -> tuple[str, object, object | None]:
    result = json.loads(raw.decode('utf-8-sig'))
    if not isinstance(result, dict):
        raise ValueError('解析 JSON 须包含单份 MinerU 文档结果')
    if 'results' in result:
        results = result['results']
        if not isinstance(results, dict) or len(results) != 1:
            raise ValueError('解析 JSON 须包含单份 MinerU 文档结果')
        result = next(iter(results.values()))
    if not isinstance(result, dict):
        raise ValueError('解析 JSON 缺少文档对象')
    markdown = result.get('md_content', result.get('markdown'))
    blocks = result.get('content_list', result.get('structured_content'))
    sidecar = result.get('tooth_notation')
    return markdown, json.loads(blocks) if isinstance(blocks, str) else blocks, (
        json.loads(sidecar) if isinstance(sidecar, str) else sidecar
    )


def parse_payload(raw: bytes, engine: Engine, page_count: int) -> Parsed:
    markdown, blocks, sidecar = read_zip(raw) if raw.startswith(b'PK\x03\x04') else read_json(raw)
    if not isinstance(markdown, str) or not markdown.strip():
        raise ValueError('MinerU 结果缺少正文 Markdown')
    if isinstance(blocks, dict) and isinstance(blocks.get('pages'), list):
        flattened = []
        for page in blocks['pages']:
            if not isinstance(page, dict) or not isinstance(page.get('blocks'), list):
                raise ValueError('MinerU structured_content 页结构无效')
            for block in page['blocks']:
                if not isinstance(block, dict):
                    raise ValueError('MinerU structured_content 块结构无效')
                flattened.append({**block, 'page_idx': page.get('page_idx')})
        blocks = flattened
    if not isinstance(blocks, list) or not blocks:
        raise ValueError('MinerU 结果缺少带页码的结构化内容')
    for block in blocks:
        idx = block.get('page_idx') if isinstance(block, dict) else None
        if type(idx) is not int or not 0 <= idx < page_count:
            raise ValueError('解析块存在未定义或超出 PDF 范围的页码')
    if engine == 'fdi' and not isinstance(sidecar, (dict, list)):
        raise ValueError('FDI 网关结果缺少牙位识别 sidecar')
    if sidecar is not None and not isinstance(sidecar, (dict, list)):
        raise ValueError('牙位识别 sidecar 格式无效')
    return Parsed(markdown, blocks, sidecar)


def save_parse(store: Store, file_id: int, engine: Engine, raw: bytes) -> dict:
    _, path = store.document(file_id)
    with PDF_LOCK, pdfium.PdfDocument(path) as pdf:
        page_count = len(pdf)
    parsed = parse_payload(raw, engine, page_count)
    signature = hashlib.sha256(json_text([parsed.markdown, parsed.blocks, parsed.sidecar]).encode('utf-8')).hexdigest()
    sha256 = store.save_object(io.BytesIO(raw), expected_size=len(raw))
    blocks = json_text(parsed.blocks)
    fdi = json_text(parsed.sidecar) if parsed.sidecar is not None else None
    quality = assess(parsed.blocks, parsed.markdown, parsed.sidecar, page_count, engine)
    with store.connect(write=True) as db:
        row = db.execute(f'''
            INSERT INTO parses (file_id, engine, raw_sha256, result_sha256, markdown, blocks_json, fdi_json,
                                page_count, quality_status, quality_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (file_id, engine, result_sha256) DO NOTHING
            RETURNING {PARSE_COLUMNS}
        ''', (file_id, engine, sha256, signature, parsed.markdown, blocks, fdi, page_count,
              quality['status'], json_text(quality))).fetchone()
        if row is None:
            row = db.execute(f'SELECT {PARSE_COLUMNS} FROM parses WHERE file_id = ? AND engine = ? AND result_sha256 = ?',
                             (file_id, engine, signature)).fetchone()
    return dict(row)


def parse_document(store: Store, file_id: int, engine: Engine, *, force: bool = False, resume: str | None = None) -> dict:
    if not force and not resume:
        with store.connect() as db:
            row = db.execute(f'SELECT {PARSE_COLUMNS} FROM parses WHERE file_id = ? AND engine = ? ORDER BY parse_id DESC LIMIT 1',
                             (file_id, engine)).fetchone()
        if row is not None:
            return {**dict(row), 'cached': True}
    _, path = store.document(file_id)
    if engine == 'fdi' and not (os.environ.get('CASEBOOK_FDI_URL') or settings().get('fdi_url')):
        from .fdi_output import parse_pdf

        if resume:
            raise ValueError('本机牙位识别请从原 PDF 重试')
        transport, target, config = parser_target('mineru')

        def run_mineru(source):
            if transport == 'cli':
                return run_mineru_cli(store, target, config, source, file_id)
            return request_parse(target, source, file_id, 'mineru')

        with PDF_LOCK, pdfium.PdfDocument(path) as document:
            page_count = len(document)
        raw = parse_pdf(path, config, store.root, run_mineru, lambda payload: parse_payload(payload, 'mineru', page_count))
        return {**save_parse(store, file_id, engine, raw), 'cached': False}
    transport, target, config = parser_target(engine)
    if transport == 'cli':
        if resume:
            raise ValueError('本机 CLI 解析没有 HTTP 请求 ID')
        raw = run_mineru_cli(store, target, config, path, file_id)
    else:
        raw = request_parse(target, path, file_id, engine, resume=resume)
    return {**save_parse(store, file_id, engine, raw), 'cached': False}


def list_parses(store: Store, file_id: int) -> list[dict]:
    with store.connect() as db:
        rows = db.execute(f'SELECT {PARSE_COLUMNS}, fdi_json IS NOT NULL AS has_fdi_report FROM parses '
                          'WHERE file_id = ? ORDER BY parse_id DESC LIMIT 50', (file_id,))
        return [dict(row) for row in rows]


def get_parse(store: Store, parse_id: int):
    with store.connect() as db:
        row = db.execute('SELECT * FROM parses WHERE parse_id = ?', (parse_id,)).fetchone()
    if row is None:
        raise ValueError('找不到此解析结果 ID')
    return row


def block_text(block: dict) -> str:
    def span_text(value):
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            return ' '.join(span_text(item) for item in value)
        if isinstance(value, dict):
            for key in ('text', 'content', 'latex'):
                if key in value:
                    return span_text(value[key])
        return ''

    return ' '.join(span_text(block[key]) for key in ('text', 'content', 'list_items', 'table_body',
                    'image_caption', 'table_caption', 'fdi_text', 'notation') if key in block)


def read_page(store: Store, parse_id: int, page: int, offset: int = 0, limit: int = 12) -> dict:
    row = get_parse(store, parse_id)
    if not 1 <= page <= row['page_count'] or offset < 0:
        raise ValueError('页码从 1 开始，偏移从 0 开始')
    blocks = [(i, b) for i, b in enumerate(json.loads(row['blocks_json'])) if b['page_idx'] == page - 1]
    portion = blocks[offset:offset + max(1, min(20, limit))]
    return {'page': page, 'parse_id': parse_id, 'file_id': row['file_id'], 'page_count': row['page_count'],
            'blocks': [{'block_index': i, 'type': b.get('type'), 'bbox': b.get('bbox'), 'text': block_text(b)[:2000]}
                       for i, b in portion],
            'next_offset': offset + len(portion) if offset + len(portion) < len(blocks) else None}


def read_markdown(store: Store, parse_id: int, offset: int = 0, limit: int = 6000) -> dict:
    row = get_parse(store, parse_id)
    if offset < 0:
        raise ValueError('偏移从 0 开始')
    markdown = row['markdown']
    part = markdown[offset:offset + max(1, min(12000, limit))]
    return {'parse_id': parse_id, 'markdown': part,
            'next_offset': offset + len(part) if offset + len(part) < len(markdown) else None}
