"""Combine the records already filed in the local library."""

import hashlib
import re
import uuid
from collections import defaultdict
from functools import lru_cache

from .store import json_text, search_key


FILE_SEARCH_PAGE = 50
CJK = r'\u3400-\u9fff\uf900-\ufaff\U00020000-\U000323af'
CJK_SPACING = re.compile(fr'(?<=[{CJK}])\s+(?=[{CJK}])')
FILE_SEPARATOR = re.compile(r'[\W_]+')


def search_text(value):
    """Normalize common spelling differences while retaining word boundaries."""
    return CJK_SPACING.sub('', ' '.join(search_key(value or '').split()))


def matching_files(db, token):
    if not token:
        return []
    normalize = lru_cache(maxsize=4096)(search_text)

    def matches(patient_name, canonical_name, raw_name, archive_path):
        if normalize(patient_name).startswith(token) or normalize(canonical_name).startswith(token):
            return True
        for filename in (raw_name, archive_path.rsplit('/', 1)[-1]):
            value = normalize(filename)
            if value.startswith(token) or any(value.startswith(token, item.end()) for item in FILE_SEPARATOR.finditer(value)):
                return True
        return False

    db.create_function('matches_file_prefix', 4, matches, deterministic=True)
    return db.execute("""SELECT f.material_id,min(f.entry_id) AS entry_id
        FROM material_filing f JOIN manifest_entries m USING(entry_id)
        JOIN named_materials n USING(material_id) JOIN patients p ON p.patient_id=n.subject_key
        WHERE f.state='filed'
          AND (EXISTS (SELECT 1 FROM inventory_heads h WHERE h.batch_id=m.batch_id)
               OR f.material_id IN (SELECT material_id FROM knowledge_base_members))
          AND matches_file_prefix(f.patient_name,p.display_name,m.raw_name,n.relative_path)
        GROUP BY f.material_id ORDER BY f.material_id""").fetchall()


def selection_revision(token, rows):
    return hashlib.sha256(json_text([token, [row['material_id'] for row in rows]]).encode('utf-8')).hexdigest()


def find_filed_files(store, prefix, offset):
    token = search_text(prefix)
    with store.connect() as db:
        db.execute('BEGIN')
        matches = matching_files(db, token)
        ids = [row['entry_id'] for row in matches[offset:offset + FILE_SEARCH_PAGE]]
        items = [dict(row) for row in db.execute("""SELECT f.entry_id,f.type,f.view,
            coalesce(f.patient_name,p.display_name) AS patient_name,n.material_date,m.raw_name,
            n.relative_path AS archive_path FROM json_each(?) page
            JOIN material_filing f ON f.entry_id=page.value JOIN manifest_entries m USING(entry_id)
            JOIN named_materials n USING(material_id) JOIN patients p ON p.patient_id=n.subject_key
            ORDER BY page.key""", (json_text(ids),))]
    return {'items': items, 'total': len(matches), 'offset': offset,
            'previous': max(0, offset - FILE_SEARCH_PAGE) if offset else None,
            'next': offset + FILE_SEARCH_PAGE if offset + FILE_SEARCH_PAGE < len(matches) else None,
            'revision': selection_revision(token, matches)}


def list_knowledge_bases(store):
    with store.connect() as db:
        return [dict(row) for row in db.execute("""SELECT k.knowledge_id,k.name,k.created_at,count(*) AS file_count
            FROM knowledge_bases k JOIN knowledge_base_members m USING(knowledge_id)
            GROUP BY k.knowledge_id ORDER BY k.created_at DESC,k.name""")]


def knowledge_base(store, knowledge_id):
    with store.connect() as db:
        row = db.execute("""SELECT knowledge_id,name,(SELECT count(*) FROM knowledge_base_members m
            WHERE m.knowledge_id=k.knowledge_id) AS file_count FROM knowledge_bases k WHERE knowledge_id=?""",
            (knowledge_id,)).fetchone()
    return dict(row) if row else None


SOURCE_LISTS = {
    'batch': """SELECT cast(m.batch_id AS text) AS id,b.location AS label,
               coalesce(b.finished_at,b.started_at) AS added_at,count(DISTINCT f.material_id) AS file_count
               FROM current_manifest m JOIN material_filing f USING(entry_id) JOIN import_batches b USING(batch_id)
               WHERE f.state='filed' GROUP BY m.batch_id ORDER BY added_at DESC,m.batch_id DESC""",
    'patient': """SELECT n.subject_key AS id,coalesce(pf.folder_name,p.display_name) AS label,
               NULL AS added_at,count(DISTINCT f.material_id) AS file_count
               FROM current_manifest m JOIN material_filing f USING(entry_id) JOIN named_materials n USING(material_id)
               JOIN patients p ON p.patient_id=n.subject_key LEFT JOIN patient_folders pf ON pf.patient_id=p.patient_id
               WHERE f.state='filed' GROUP BY n.subject_key ORDER BY p.search_name,n.subject_key""",
    'library': """SELECT k.knowledge_id AS id,k.name AS label,k.created_at AS added_at,count(*) AS file_count
               FROM knowledge_bases k JOIN knowledge_base_members m USING(knowledge_id)
               GROUP BY k.knowledge_id ORDER BY k.created_at DESC,k.name""",
}


def list_sources(store, kind):
    with store.connect() as db:
        return [dict(row) for row in db.execute(SOURCE_LISTS[kind])]


SOURCE_ROWS = {
    'batch': """SELECT DISTINCT cast(m.batch_id AS text) AS id,f.material_id FROM current_manifest m
                JOIN material_filing f USING(entry_id) WHERE f.state='filed'
                AND m.batch_id IN (SELECT cast(value AS integer) FROM json_each(?))""",
    'patient': """SELECT DISTINCT n.subject_key AS id,f.material_id FROM current_manifest m
                  JOIN material_filing f USING(entry_id) JOIN named_materials n USING(material_id)
                  WHERE f.state='filed' AND n.subject_key IN (SELECT value FROM json_each(?))""",
    'library': """SELECT knowledge_id AS id,material_id FROM knowledge_base_members
                  WHERE knowledge_id IN (SELECT value FROM json_each(?))""",
}


def create_knowledge_base(store, name, sources, entry_ids, file_searches=()):
    name = ' '.join(name.split())
    if not name or any(ord(c) < 32 for c in name):
        raise ValueError('请输入数据库名称')
    selected = defaultdict(set)
    for kind, source_id in sources:
        selected[kind].add(source_id)
    with store.connect(write=True) as db:
        if db.execute('SELECT 1 FROM knowledge_bases WHERE name_key=?', (search_key(name),)).fetchone():
            raise ValueError('已有同名数据库，请换一个名称')
        materials = set()
        for prefix, revision in set(file_searches):
            token = search_text(prefix)
            matches = matching_files(db, token)
            if not matches or revision != selection_revision(token, matches):
                raise ValueError('搜索结果已变化，请重新搜索并选择')
            materials.update(row['material_id'] for row in matches)
        for kind, source_ids in selected.items():
            rows = db.execute(SOURCE_ROWS[kind], (json_text(sorted(source_ids)),)).fetchall()
            if {row['id'] for row in rows} != source_ids:
                raise ValueError('有资料来源已经变化，请重新选择')
            materials.update(row['material_id'] for row in rows)
        if entry_ids:
            rows = db.execute("""SELECT m.entry_id,f.material_id FROM manifest_entries m
                JOIN material_filing f USING(entry_id) WHERE f.state='filed'
                AND m.entry_id IN (SELECT value FROM json_each(?)) AND
                (EXISTS (SELECT 1 FROM inventory_heads h WHERE h.batch_id=m.batch_id)
                  OR EXISTS (SELECT 1 FROM knowledge_base_members k WHERE k.material_id=f.material_id))""",
                (json_text(entry_ids),)).fetchall()
            if {row['entry_id'] for row in rows} != set(entry_ids):
                raise ValueError('只能合并已入库的资料，请重新选择')
            materials.update(row['material_id'] for row in rows)
        if not materials:
            raise ValueError('请选择要合并的已入库资料')
        knowledge_id = uuid.uuid4().hex
        db.execute('INSERT INTO knowledge_bases(knowledge_id,name,name_key) VALUES(?,?,?)',
                   (knowledge_id, name, search_key(name)))
        db.executemany('INSERT INTO knowledge_base_members(knowledge_id,material_id) VALUES(?,?)',
                       ((knowledge_id, material_id) for material_id in sorted(materials)))
    return {'knowledge_id': knowledge_id, 'name': name, 'file_count': len(materials)}
