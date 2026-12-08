CREATE TABLE IF NOT EXISTS import_batches (
    batch_id INTEGER PRIMARY KEY,
    source_id INTEGER NOT NULL REFERENCES sources,
    location TEXT NOT NULL,
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TEXT,
    status TEXT NOT NULL CHECK(status IN ('building','complete','needs_review','failed')),
    error_code TEXT,
    discovered INTEGER NOT NULL DEFAULT 0,
    UNIQUE(batch_id, source_id)
);
CREATE TABLE IF NOT EXISTS inventory_heads (
    source_id INTEGER PRIMARY KEY REFERENCES sources,
    batch_id INTEGER NOT NULL UNIQUE,
    FOREIGN KEY(batch_id, source_id) REFERENCES import_batches(batch_id, source_id)
);
CREATE TABLE IF NOT EXISTS original_objects (
    sha256 TEXT PRIMARY KEY CHECK(length(sha256)=64),
    size_bytes INTEGER NOT NULL CHECK(size_bytes>=0)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS manifest_entries (
    entry_id INTEGER PRIMARY KEY,
    batch_id INTEGER NOT NULL REFERENCES import_batches,
    parent_id INTEGER REFERENCES manifest_entries,
    ordinal INTEGER NOT NULL,
    raw_name TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    node_kind TEXT NOT NULL CHECK(node_kind IN ('directory','archive','file','special')),
    declared_bytes INTEGER,
    source_stamp TEXT,
    declared_crc32 TEXT,
    sha256 TEXT REFERENCES original_objects,
    modality TEXT NOT NULL DEFAULT 'other',
    format TEXT NOT NULL DEFAULT 'unknown',
    parse_state TEXT NOT NULL DEFAULT 'pending',
    metadata_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(metadata_json)),
    role TEXT NOT NULL DEFAULT 'source',
    issue TEXT,
    encounter_id INTEGER REFERENCES encounters,
    file_id INTEGER REFERENCES files,
    UNIQUE(batch_id, parent_id, ordinal)
);
CREATE INDEX IF NOT EXISTS manifest_by_batch ON manifest_entries(batch_id, entry_id);
CREATE INDEX IF NOT EXISTS manifest_by_encounter ON manifest_entries(encounter_id, batch_id, entry_id);
CREATE INDEX IF NOT EXISTS manifest_by_object ON manifest_entries(sha256);
CREATE INDEX IF NOT EXISTS manifest_by_file ON manifest_entries(file_id);
CREATE VIEW IF NOT EXISTS current_manifest AS
    SELECT m.*, h.source_id FROM manifest_entries m JOIN inventory_heads h USING(batch_id);

CREATE TABLE IF NOT EXISTS dicom_instances (
    sha256 TEXT PRIMARY KEY REFERENCES original_objects,
    study_uid TEXT NOT NULL,
    series_uid TEXT NOT NULL,
    instance_uid TEXT NOT NULL,
    sop_class_uid TEXT NOT NULL,
    modality TEXT NOT NULL,
    instance_number INTEGER,
    rows INTEGER,
    columns INTEGER,
    frames INTEGER,
    geometry_json TEXT NOT NULL CHECK(json_valid(geometry_json))
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS dicom_series_lookup ON dicom_instances(study_uid, series_uid);
CREATE TABLE IF NOT EXISTS dicom_patient_hints (
    sha256 TEXT PRIMARY KEY REFERENCES dicom_instances,
    display_name TEXT NOT NULL,
    identity_key TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS patient_identifiers (
    identity_key TEXT PRIMARY KEY,
    patient_id TEXT NOT NULL REFERENCES patients
) WITHOUT ROWID;
CREATE VIEW IF NOT EXISTS current_dicom_series AS
    SELECT m.source_id, m.encounter_id, d.study_uid, d.series_uid, d.modality,
           count(*) AS file_occurrences, count(DISTINCT d.instance_uid) AS instances,
           count(DISTINCT d.sha256) AS distinct_objects
    FROM current_manifest m JOIN dicom_instances d USING(sha256)
    WHERE m.node_kind='file' AND m.format='dicom' AND m.role!='incomplete'
    GROUP BY m.source_id, m.encounter_id, d.study_uid, d.series_uid, d.modality;

CREATE TABLE IF NOT EXISTS source_fields (
    sha256 TEXT NOT NULL REFERENCES original_objects,
    json_pointer TEXT NOT NULL,
    section TEXT NOT NULL,
    field TEXT NOT NULL,
    value_json TEXT NOT NULL CHECK(json_valid(value_json)),
    PRIMARY KEY(sha256, json_pointer)
) WITHOUT ROWID;
CREATE VIEW IF NOT EXISTS current_source_fields AS
    SELECT m.entry_id, m.encounter_id, m.source_id, f.*, 'source_unreviewed' AS review_status
    FROM current_manifest m JOIN source_fields f USING(sha256)
    WHERE m.role='case_export' AND m.issue IS NULL;

CREATE TABLE IF NOT EXISTS asset_analysis (
    sha256 TEXT NOT NULL REFERENCES original_objects,
    format TEXT NOT NULL,
    version INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('complete','needs_review','failed')),
    report_json TEXT NOT NULL CHECK(json_valid(report_json)),
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(sha256,format)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS named_materials (
    material_id INTEGER PRIMARY KEY,
    sha256 TEXT NOT NULL REFERENCES original_objects,
    subject_key TEXT NOT NULL REFERENCES patients,
    material_date TEXT NOT NULL,
    directory TEXT NOT NULL,
    extension TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    path_key TEXT NOT NULL UNIQUE,
    naming_group TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK(ordinal >= 1),
    UNIQUE(sha256,directory,subject_key,material_date,extension),
    UNIQUE(naming_group,ordinal)
);
CREATE TABLE IF NOT EXISTS material_filing (
    entry_id INTEGER PRIMARY KEY REFERENCES manifest_entries,
    material_id INTEGER REFERENCES named_materials,
    type TEXT NOT NULL,
    view TEXT,
    suggested_view TEXT,
    score REAL,
    patient_name TEXT,
    material_date TEXT,
    parse_id INTEGER REFERENCES parses,
    state TEXT NOT NULL CHECK(state IN ('pending','filed')),
    reasons_json TEXT NOT NULL CHECK(json_valid(reasons_json)),
    evidence_json TEXT NOT NULL CHECK(json_valid(evidence_json)),
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    filed_at TEXT,
    CHECK((state='filed' AND material_id IS NOT NULL) OR (state='pending' AND material_id IS NULL))
);
CREATE INDEX IF NOT EXISTS filing_material ON material_filing(material_id);
CREATE INDEX IF NOT EXISTS filing_type ON material_filing(type, state, entry_id);

CREATE TABLE IF NOT EXISTS patient_folders (
    patient_id TEXT PRIMARY KEY REFERENCES patients,
    folder_name TEXT NOT NULL,
    folder_key TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS merged_databases (
    sha256 TEXT PRIMARY KEY,
    filename TEXT NOT NULL,
    result_json TEXT NOT NULL CHECK(json_valid(result_json)),
    merged_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS merged_source_origins (
    source_id INTEGER PRIMARY KEY REFERENCES sources,
    origin_key TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS knowledge_bases (
    knowledge_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    name_key TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS knowledge_base_members (
    knowledge_id TEXT NOT NULL REFERENCES knowledge_bases,
    material_id INTEGER NOT NULL REFERENCES named_materials,
    PRIMARY KEY (knowledge_id,material_id)
) WITHOUT ROWID;

