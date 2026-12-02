"""对登记、材料、核验写入提供一致事务。"""

from contextlib import contextmanager
from pathlib import Path
import sqlite3

from .contracts import Refusal

SCHEMA_VERSION = 2

CONFLICT_TABLES = """
CREATE TABLE conflicts(
    code TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(code),
    category TEXT NOT NULL,
    reviewer TEXT NOT NULL REFERENCES people(code),
    reporter TEXT NOT NULL REFERENCES people(code),
    reason TEXT NOT NULL CHECK(reason IN
        ('close_relationship','financial_interest','prior_involvement','other_regulated')),
    state TEXT NOT NULL CHECK(state IN ('open','confirmed','declined','disputed')),
    signing_order TEXT NOT NULL CHECK(signing_order IN ('signed_before_review','review_before_signing')),
    created INTEGER NOT NULL,
    resolved INTEGER,
    decision TEXT CHECK(decision IN ('confirmed','declined')),
    replacement TEXT REFERENCES permissions(code)
);
CREATE UNIQUE INDEX conflict_scope ON conflicts(case_id,category,reviewer)
    WHERE state IN ('open','confirmed','disputed');
CREATE INDEX conflict_case ON conflicts(case_id,state,code);
CREATE INDEX conflict_reviewer ON conflicts(reviewer,state,code);
CREATE TABLE conflict_votes(
    conflict TEXT NOT NULL REFERENCES conflicts(code),
    role TEXT NOT NULL CHECK(role IN ('coordinator','auditor')),
    actor TEXT NOT NULL REFERENCES people(code),
    decision TEXT NOT NULL CHECK(decision IN ('confirmed','declined')),
    decided INTEGER NOT NULL,
    PRIMARY KEY(conflict,role)
);
CREATE TABLE finding_reviews(
    finding INTEGER NOT NULL REFERENCES findings(seq),
    conflict TEXT NOT NULL REFERENCES conflicts(code),
    state TEXT NOT NULL CHECK(state IN ('pending','cleared','superseded')),
    updated INTEGER NOT NULL,
    PRIMARY KEY(finding,conflict)
);
CREATE INDEX finding_review_state ON finding_reviews(finding,state);
CREATE TABLE certificate_reviews(
    seq INTEGER PRIMARY KEY,
    certificate TEXT NOT NULL REFERENCES certificates(code),
    conflict TEXT NOT NULL REFERENCES conflicts(code),
    state TEXT NOT NULL CHECK(state IN ('needs_check','checked')),
    created INTEGER NOT NULL,
    checked INTEGER,
    checker TEXT REFERENCES people(code),
    affected INTEGER,
    UNIQUE(certificate,conflict)
);
CREATE INDEX certificate_review_open ON certificate_reviews(certificate,state);
"""

SCHEMA = """
CREATE TABLE offices(
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    area TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE people(
    code TEXT PRIMARY KEY,
    office TEXT REFERENCES offices(code),
    name TEXT NOT NULL,
    role TEXT NOT NULL,
    salt BLOB NOT NULL,
    key BLOB NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    epoch INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE sessions(
    code TEXT PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,
    person TEXT NOT NULL REFERENCES people(code),
    epoch INTEGER NOT NULL,
    created INTEGER NOT NULL,
    expires INTEGER NOT NULL,
    renewed INTEGER,
    ended INTEGER
);
CREATE INDEX sessions_person_idx ON sessions(person,ended);
CREATE TABLE attempts(
    person TEXT PRIMARY KEY,
    from_time INTEGER NOT NULL,
    misses INTEGER NOT NULL,
    until_time INTEGER NOT NULL
);
CREATE TABLE consultations(
    code TEXT PRIMARY KEY,
    booth TEXT NOT NULL REFERENCES offices(code),
    creator TEXT NOT NULL REFERENCES people(code),
    topic TEXT NOT NULL,
    topic_revision INTEGER NOT NULL DEFAULT 1,
    card_hash TEXT UNIQUE,
    card_until INTEGER NOT NULL,
    card_issued INTEGER NOT NULL,
    card_generation INTEGER NOT NULL DEFAULT 1,
    state TEXT NOT NULL CHECK(state IN ('open','claimed','discarded')),
    created INTEGER NOT NULL,
    claimed_by TEXT REFERENCES people(code),
    claimed_at INTEGER
);
CREATE TABLE card_updates(
    consultation TEXT NOT NULL REFERENCES consultations(code),
    generation INTEGER NOT NULL,
    previous_card_hash TEXT NOT NULL,
    operator TEXT NOT NULL REFERENCES people(code),
    request TEXT NOT NULL,
    topic TEXT NOT NULL,
    PRIMARY KEY(consultation,generation),
    UNIQUE(operator,request)
);
CREATE INDEX consult_booth_idx ON consultations(booth,code);
CREATE TABLE cases(
    code TEXT PRIMARY KEY REFERENCES consultations(code),
    owner TEXT NOT NULL REFERENCES people(code),
    office TEXT NOT NULL REFERENCES offices(code),
    topic TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    cycle INTEGER NOT NULL DEFAULT 1,
    state TEXT NOT NULL CHECK(state IN ('collecting','certified','closed')),
    created INTEGER NOT NULL,
    changed INTEGER NOT NULL
);
CREATE INDEX case_owner_idx ON cases(owner,code);
CREATE INDEX case_office_idx ON cases(office,state,code);
CREATE TABLE material(
    case_id TEXT NOT NULL REFERENCES cases(code),
    category TEXT NOT NULL,
    revision INTEGER NOT NULL,
    digest TEXT NOT NULL,
    deposited INTEGER NOT NULL,
    retired INTEGER,
    PRIMARY KEY(case_id,category,revision)
);
CREATE UNIQUE INDEX current_material ON material(case_id,category) WHERE retired IS NULL;
CREATE TABLE permissions(
    code TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(code),
    owner TEXT NOT NULL REFERENCES people(code),
    reviewer TEXT NOT NULL REFERENCES people(code),
    office TEXT NOT NULL REFERENCES offices(code),
    category TEXT NOT NULL,
    material_revision INTEGER NOT NULL,
    material_digest TEXT NOT NULL,
    issued INTEGER NOT NULL,
    expires INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('issued','viewed','used','withdrawn')),
    opened INTEGER,
    ended INTEGER,
    close_reason TEXT,
    FOREIGN KEY(case_id,category,material_revision) REFERENCES material(case_id,category,revision)
);
CREATE UNIQUE INDEX permission_pending ON permissions(case_id,category) WHERE state IN ('issued','viewed');
CREATE INDEX permission_reviewer ON permissions(reviewer,state,code);
CREATE TABLE findings(
    seq INTEGER PRIMARY KEY,
    permission TEXT NOT NULL UNIQUE REFERENCES permissions(code),
    case_id TEXT NOT NULL REFERENCES cases(code),
    category TEXT NOT NULL,
    material_revision INTEGER NOT NULL,
    digest TEXT NOT NULL,
    reviewer TEXT NOT NULL REFERENCES people(code),
    office TEXT NOT NULL REFERENCES offices(code),
    result TEXT NOT NULL CHECK(result IN ('verified','needs_correction')),
    reason TEXT NOT NULL,
    decided INTEGER NOT NULL,
    FOREIGN KEY(case_id,category,material_revision) REFERENCES material(case_id,category,revision)
);
CREATE INDEX finding_case ON findings(case_id,category,material_revision,seq);
CREATE TABLE certificates(
    seq INTEGER PRIMARY KEY,
    code TEXT NOT NULL UNIQUE,
    case_id TEXT NOT NULL REFERENCES cases(code),
    cycle INTEGER NOT NULL,
    case_version INTEGER NOT NULL,
    issuer TEXT NOT NULL REFERENCES people(code),
    owner TEXT NOT NULL REFERENCES people(code),
    office TEXT NOT NULL REFERENCES offices(code),
    issued INTEGER NOT NULL,
    payload TEXT NOT NULL,
    signature TEXT NOT NULL,
    UNIQUE(case_id,cycle)
);
CREATE TABLE audit(
    seq INTEGER PRIMARY KEY,
    occurred INTEGER NOT NULL,
    action TEXT NOT NULL,
    actor TEXT NOT NULL,
    subject TEXT NOT NULL,
    case_id TEXT REFERENCES cases(code),
    details TEXT NOT NULL,
    offices TEXT NOT NULL,
    previous TEXT NOT NULL,
    fingerprint TEXT NOT NULL
);
CREATE TABLE audience(
    office TEXT NOT NULL REFERENCES offices(code),
    seq INTEGER NOT NULL REFERENCES audit(seq),
    PRIMARY KEY(office,seq)
);
CREATE TABLE requests(
    person TEXT NOT NULL REFERENCES people(code),
    request TEXT NOT NULL,
    digest TEXT NOT NULL,
    action TEXT NOT NULL,
    response TEXT NOT NULL,
    recorded INTEGER NOT NULL,
    PRIMARY KEY(person,request)
);
CREATE TRIGGER immutable_finding_update BEFORE UPDATE ON findings
BEGIN SELECT RAISE(ABORT,'immutable'); END;
CREATE TRIGGER immutable_finding_delete BEFORE DELETE ON findings
BEGIN SELECT RAISE(ABORT,'immutable'); END;
CREATE TRIGGER immutable_certificate_update BEFORE UPDATE ON certificates
BEGIN SELECT RAISE(ABORT,'immutable'); END;
CREATE TRIGGER immutable_certificate_delete BEFORE DELETE ON certificates
BEGIN SELECT RAISE(ABORT,'immutable'); END;
CREATE TRIGGER immutable_audit_update BEFORE UPDATE ON audit
BEGIN SELECT RAISE(ABORT,'immutable'); END;
CREATE TRIGGER immutable_audit_delete BEFORE DELETE ON audit
BEGIN SELECT RAISE(ABORT,'immutable'); END;
"""


class Store:
    """初始化及打开 SQLite，失败时回收未提交的写入。"""

    def __init__(self, path, timeout=4):
        self.path, self.timeout = Path(path).resolve(), timeout

    def connect(self, *, provisional=False):
        mode = "rwc" if provisional else "rw"
        db = sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True, timeout=self.timeout,
                             isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA trusted_schema = OFF")
        return db

    def initialize(self):
        db = self.connect(provisional=True)
        try:
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == SCHEMA_VERSION:
                db.commit()
                return
            if version not in {0, 1}:
                raise RuntimeError("无法识别数据库版本")
            if version == 1:
                db.executescript(CONFLICT_TABLES)
                db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                db.commit()
                return
            statement = ""
            for line in (SCHEMA + CONFLICT_TABLES).splitlines(keepends=True):
                statement += line
                if sqlite3.complete_statement(statement):
                    db.execute(statement)
                    statement = ""
            if statement.strip():
                raise RuntimeError("数据库结构不完整")
            db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            db.commit()
        finally:
            db.close()

    @contextmanager
    def transaction(self, *, write=False):
        db = self.connect()
        try:
            if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                raise RuntimeError("数据库尚未初始化")
            if not write:
                db.execute("PRAGMA query_only = ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except sqlite3.OperationalError as err:
            if getattr(err, "sqlite_errorcode", 0) & 255 in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                raise Refusal("busy", "服务暂忙，请使用同一请求编号重试", 503) from err
            raise
        finally:
            db.close()
