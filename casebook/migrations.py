"""Additive migrations keep existing file, parse and revision IDs stable."""


def migrate(db):
    columns = {
        'sources': {'manifest_key': 'TEXT'},
        'files': {
            'document_type': "TEXT NOT NULL DEFAULT 'unclassified'",
            'classification_reason': "TEXT NOT NULL DEFAULT ''",
            'source_present': 'INTEGER NOT NULL DEFAULT 1',
        },
        'parses': {
            'quality_status': "TEXT NOT NULL DEFAULT 'unverified'",
            'quality_json': "TEXT NOT NULL DEFAULT '{}'",
        },
        'material_filing': {'filed_at': 'TEXT'},
    }
    for table, additions in columns.items():
        existing = {row['name'] for row in db.execute(f'PRAGMA table_info({table})')}
        for column, declaration in additions.items():
            if column not in existing:
                db.execute(f'ALTER TABLE {table} ADD COLUMN {column} {declaration}')
    definition = db.execute("SELECT sql FROM sqlite_master WHERE name='sources'").fetchone()[0]
    if "'archive'" not in definition:
        db.execute("""CREATE TABLE sources_v3 (
            source_id INTEGER PRIMARY KEY, source_key TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL CHECK(kind IN ('directory','zip','tar','archive')),
            location TEXT NOT NULL, imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, manifest_key TEXT
        )""")
        db.execute("""INSERT INTO sources_v3 SELECT source_id,source_key,kind,location,imported_at,manifest_key
                      FROM sources""")
        db.execute('DROP TABLE sources')
        db.execute('ALTER TABLE sources_v3 RENAME TO sources')
    db.execute('CREATE UNIQUE INDEX IF NOT EXISTS sources_manifest ON sources(manifest_key)')
    db.execute('CREATE INDEX IF NOT EXISTS files_digest ON files(sha256)')
    db.execute('PRAGMA user_version = 9')
