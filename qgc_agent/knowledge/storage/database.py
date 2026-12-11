"""SQLite storage for typed data, skill ports and latest observations."""

import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS data_type (
    id TEXT PRIMARY KEY, version INTEGER NOT NULL, spec TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS skill_contract (
    id TEXT PRIMARY KEY, spec TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS skill_port (
    skill_id TEXT REFERENCES skill_contract(id) ON DELETE CASCADE,
    direction TEXT CHECK(direction IN ('input', 'optional_input', 'output')),
    data_id TEXT REFERENCES data_type(id),
    PRIMARY KEY(skill_id, direction, data_id)
);
CREATE TABLE IF NOT EXISTS derivation (
    id TEXT PRIMARY KEY, operation TEXT NOT NULL, field TEXT NOT NULL,
    input_id TEXT NOT NULL REFERENCES data_type(id),
    output_id TEXT NOT NULL REFERENCES data_type(id)
);
CREATE INDEX IF NOT EXISTS skill_port_by_data ON skill_port(data_id, direction);
CREATE TABLE IF NOT EXISTS observation (
    vehicle TEXT NOT NULL, data_id TEXT REFERENCES data_type(id),
    value TEXT NOT NULL, PRIMARY KEY(vehicle, data_id)
);
"""


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)


class KnowledgeDatabase:
    def __init__(self, path):
        self.path = Path(path).expanduser()

    @contextmanager
    def connect(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            fd = None
        if fd is not None:
            os.close(fd)
        conn = sqlite3.connect(self.path)
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.executescript(SCHEMA)
            with conn:
                yield conn
        finally:
            conn.close()

    @staticmethod
    def _sync(db, definitions, contracts):
        """Reconcile catalog rows and edges within the caller's write transaction."""
        old_definitions = dict(db.execute("SELECT id, spec FROM data_type"))
        active_types = set()
        for item in definitions:
            key = item["id"]
            if key in active_types:
                raise ValueError(f"重复的数据类型 ID：{key}")
            active_types.add(key)
            spec = encode(item)
            previous = old_definitions.get(key)
            if spec == previous:
                continue
            if previous is not None:
                old = json.loads(previous)
                if any(old.get(field) != item.get(field) for field in ("version", "unit", "frame_id")):
                    db.execute("DELETE FROM observation WHERE data_id=?", (key,))
            db.execute("""
                INSERT INTO data_type(id, version, spec) VALUES (?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET version=excluded.version, spec=excluded.spec
            """, (key, item["version"], spec))

        old_skills = dict(db.execute("SELECT id, spec FROM skill_contract"))
        active_skills = set()
        for item in contracts:
            key = item["id"]
            if key in active_skills:
                raise ValueError(f"重复的 Skill ID：{key}")
            active_skills.add(key)
            spec = encode(item)
            previous = old_skills.get(key)
            if spec == previous:
                continue
            old_ports = KnowledgeDatabase._ports(json.loads(previous)) if previous else set()
            ports = KnowledgeDatabase._ports(item)
            db.execute("""
                INSERT INTO skill_contract(id, spec) VALUES (?, ?)
                ON CONFLICT(id) DO UPDATE SET spec=excluded.spec
            """, (key, spec))
            db.executemany("DELETE FROM skill_port WHERE skill_id=? AND direction=? AND data_id=?",
                           ((key, direction, port) for direction, port in old_ports - ports))
            db.executemany("INSERT INTO skill_port(skill_id, direction, data_id) VALUES (?, ?, ?)",
                           ((key, direction, port) for direction, port in ports - old_ports))

        db.executemany("DELETE FROM skill_contract WHERE id=?",
                       ((key,) for key in old_skills.keys() - active_skills))
        return old_definitions.keys() - active_types

    @staticmethod
    def _ports(contract):
        ports = set()
        for direction, field in (("input", "inputs"), ("optional_input", "optional_inputs"),
                                 ("output", "outputs")):
            for port in contract[field]:
                if (direction, port) in ports:
                    raise ValueError(f"Skill {contract['id']} 的 {field} 含重复端口：{port}")
                ports.add((direction, port))
        return ports

    @staticmethod
    def _sync_rules(db, rules):
        existing = {row[0]: row[1:] for row in db.execute(
            "SELECT id, operation, field, input_id, output_id FROM derivation")}
        active = set()
        for rule in rules:
            key = rule["id"]
            if key in active:
                raise ValueError(f"重复的转换规则 ID：{key}")
            active.add(key)
            fields = (rule["operation"], rule["field"], rule["input_id"], rule["output_id"])
            if existing.get(key) != fields:
                db.execute("""
                    INSERT INTO derivation(id, operation, field, input_id, output_id)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET operation=excluded.operation, field=excluded.field,
                        input_id=excluded.input_id, output_id=excluded.output_id
                """, (key, *fields))
        db.executemany("DELETE FROM derivation WHERE id=?", ((key,) for key in existing.keys() - active))

    @staticmethod
    def _store(db, vehicle, values, *, replace=False):
        vehicle_id = encode(vehicle)
        db.executemany(
            """INSERT INTO observation(vehicle, data_id, value) VALUES (?, ?, ?)
               ON CONFLICT(vehicle, data_id) DO UPDATE SET value=excluded.value
               WHERE observation.value <> excluded.value""",
            ((vehicle_id, key, encode(value)) for key, value in values.items()),
        )
        if replace:
            stored = {row[0] for row in db.execute(
                "SELECT data_id FROM observation WHERE vehicle=?", (vehicle_id,))}
            db.executemany("DELETE FROM observation WHERE vehicle=? AND data_id=?",
                           ((vehicle_id, key) for key in stored - values.keys()))

    @staticmethod
    def _describe(db, skill_id, vehicle):
        definitions = [json.loads(value) for value, in db.execute(
            "SELECT spec FROM data_type ORDER BY id")]
        skills = [json.loads(value) for value, in db.execute(
            "SELECT spec FROM skill_contract WHERE ? IS NULL OR id = ? ORDER BY id",
            (skill_id, skill_id))]
        links = [{"producer": producer, "consumer": consumer, "data_id": data_id,
                  "optional": direction == "optional_input"}
                 for producer, consumer, data_id, direction in db.execute("""
            SELECT a.skill_id, b.skill_id, a.data_id, b.direction
            FROM skill_port a JOIN skill_port b USING(data_id)
            WHERE a.direction='output' AND b.direction IN ('input', 'optional_input') AND a.skill_id != b.skill_id
            AND (? IS NULL OR ? IN (a.skill_id, b.skill_id))
            ORDER BY a.skill_id, b.skill_id, a.data_id
        """, (skill_id, skill_id))]
        samples = {} if vehicle is None else {
            key: json.loads(value) for key, value in db.execute(
                "SELECT data_id, value FROM observation WHERE vehicle=?", (encode(vehicle),))}
        derivations = [dict(zip(("id", "operation", "field", "input_id", "output_id"), row))
                       for row in db.execute("SELECT id, operation, field, input_id, output_id FROM derivation ORDER BY id")]
        return {"derivations": derivations, "definitions": definitions, "skills": skills,
                "links": links, "observations": samples, "vehicle": vehicle}

    def refresh(self, definitions, contracts, rules, skill_id=None, vehicle=None, values=None):
        """Publish and read one consistent catalog revision and vehicle snapshot."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            retired = self._sync(db, definitions, contracts)
            self._sync_rules(db, rules)
            db.executemany("DELETE FROM observation WHERE data_id=?", ((key,) for key in retired))
            db.executemany("DELETE FROM data_type WHERE id=?", ((key,) for key in retired))
            if vehicle is not None:
                if values is None:
                    raise ValueError("刷新车辆快照需要提供观测字典")
                self._store(db, vehicle, values, replace=True)
            return self._describe(db, skill_id, vehicle)

    def describe(self, skill_id=None, vehicle=None):
        with self.connect() as db:
            db.execute("BEGIN")
            return self._describe(db, skill_id, vehicle)

    def synchronize(self, definitions, contracts):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._sync(db, definitions, contracts)

    def store(self, vehicle, values):
        with self.connect() as db:
            self._store(db, vehicle, values)
