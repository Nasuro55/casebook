CREATE TABLE IF NOT EXISTS sources (
    source_id INTEGER PRIMARY KEY,
    source_key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK (kind IN ('directory', 'zip', 'tar', 'archive')),
    location TEXT NOT NULL,
    imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS patients (
    patient_id TEXT PRIMARY KEY,
    source_id INTEGER NOT NULL REFERENCES sources,
    source_key TEXT NOT NULL,
    display_name TEXT NOT NULL,
    search_name TEXT NOT NULL,
    UNIQUE (source_id, source_key)
);
CREATE INDEX IF NOT EXISTS patients_search ON patients(search_name, patient_id);

CREATE TABLE IF NOT EXISTS encounters (
    encounter_id INTEGER PRIMARY KEY,
    source_id INTEGER NOT NULL REFERENCES sources,
    group_key TEXT NOT NULL,
    patient_id TEXT REFERENCES patients,
    phase TEXT NOT NULL CHECK (phase IN ('pre', 'post', 'unknown')),
    encounter_date TEXT,
    UNIQUE (source_id, group_key)
);
CREATE INDEX IF NOT EXISTS encounters_patient ON encounters(patient_id, encounter_date, encounter_id);

CREATE TABLE IF NOT EXISTS files (
    file_id INTEGER PRIMARY KEY,
    source_id INTEGER NOT NULL REFERENCES sources,
    encounter_id INTEGER NOT NULL REFERENCES encounters,
    relative_path TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('pdf', 'image', 'dicom', 'model')),
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    sha256 TEXT,
    is_current INTEGER NOT NULL DEFAULT 1 CHECK (is_current IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (source_id, relative_path, fingerprint)
);
CREATE UNIQUE INDEX IF NOT EXISTS files_current ON files(source_id, relative_path) WHERE is_current = 1;
CREATE INDEX IF NOT EXISTS files_by_encounter ON files(encounter_id, kind, is_current, file_id);

CREATE TABLE IF NOT EXISTS parses (
    parse_id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES files,
    engine TEXT NOT NULL,
    raw_sha256 TEXT NOT NULL,
    result_sha256 TEXT NOT NULL,
    markdown TEXT NOT NULL,
    blocks_json TEXT NOT NULL CHECK (json_valid(blocks_json)),
    fdi_json TEXT CHECK (fdi_json IS NULL OR json_valid(fdi_json)),
    page_count INTEGER NOT NULL CHECK (page_count > 0),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (file_id, engine, result_sha256)
);

