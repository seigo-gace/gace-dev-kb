#!/usr/bin/env python3
"""Local, isolated candidate intake for the audited DebugAI dataset ZIP.

Uses the existing candidate contract; SQLite is an embedded transaction/ledger,
not another KB or search runtime. Never indexes, trains, or sends data externally.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import sqlite3
import stat
import sys
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

from learning_asset_contract import (
    ID_RE, MAX_ORIGIN_BYTES, SCHEMA_VERSION, LearningAssetContractError,
    assert_isolated_storage_allowed, validate_learning_bundle,
)

DATASET_NAME = "DebugAI Orchestration Distillation Dataset"
STORE_SCHEMA = 1
MAX_EXPANDED_BYTES = 128 * 1024 * 1024
MAX_FILES = 512
MEMBERS = {
    "candidates/training_sft.jsonl": ("sft", "train"),
    "candidates/training_recovery.jsonl": ("recovery", "train"),
    "candidates/training_preference.jsonl": ("preference_pairs", "train"),
    "evaluation/evaluation.jsonl": ("evaluation", "eval"),
}
PROMPTS = "evaluation/prompts_only.jsonl"
TRAINER = {"trainer_ready_format/sft_messages.jsonl": "unique_training_scenarios",
           "trainer_ready_format/dpo_pairs.jsonl": "preference_pairs"}


def fail(code: str) -> None:
    raise LearningAssetContractError(code)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json(raw: bytes) -> Any:
    def unique(pairs):
        out = {}
        for key, value in pairs:
            if key in out:
                fail("LEARNING_JSON_DUPLICATE_KEY")
            out[key] = value
        return out
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                          parse_constant=lambda _: fail("LEARNING_JSON_NONFINITE"))
    except (ValueError, UnicodeError) as exc:
        raise LearningAssetContractError("LEARNING_JSON_INVALID") from exc


def _jsonl(raw: bytes):
    for line in raw.splitlines(keepends=True):
        if not line.strip():
            fail("LEARNING_JSONL_EMPTY_LINE")
        row = _json(line)
        if not isinstance(row, dict):
            fail("LEARNING_JSONL_NOT_OBJECT")
        yield line, row


def _safe_member(name: str) -> bool:
    path = PurePosixPath(name)
    return (bool(name) and not path.is_absolute() and path.as_posix() == name
            and ".." not in path.parts and "\\" not in name and ":" not in name)


def _id(value: Any) -> str:
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        fail("LEARNING_DATASET_ID_INVALID")
    return value


def _prompt(value: Any) -> str:
    if isinstance(value, list):
        candidates = [x.get("content") for x in value if isinstance(x, dict) and x.get("role") == "user"]
        value = candidates[-1] if candidates else None
    if not isinstance(value, str) or not value.strip():
        fail("LEARNING_DATASET_PROMPT_INVALID")
    return " ".join(value.casefold().split())


def inspect_bundle(raw: bytes, expected_sha: str) -> tuple[dict, list[dict]]:
    """Verify exact archive and manifest; derive metadata, never expose labels."""
    if not raw or len(raw) > MAX_ORIGIN_BYTES or sha(raw) != expected_sha.lower():
        fail("LEARNING_DATASET_ARCHIVE_SHA_OR_SIZE_INVALID")
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            infos = archive.infolist()
            names = [i.filename for i in infos]
            if (not 1 <= len(infos) <= MAX_FILES or len(set(names)) != len(names)
                or sum(i.file_size for i in infos) > MAX_EXPANDED_BYTES
                or any(not _safe_member(i.filename) or i.is_dir() or stat.S_ISLNK(i.external_attr >> 16)
                       or i.flag_bits & 1 for i in infos)):
                fail("LEARNING_DATASET_ZIP_UNSAFE")
            if "dataset_manifest.json" not in names:
                fail("LEARNING_DATASET_MANIFEST_MISSING")
            manifest = _json(archive.read("dataset_manifest.json"))
            if not isinstance(manifest, dict) or manifest.get("dataset_name") != DATASET_NAME:
                fail("LEARNING_DATASET_MANIFEST_INVALID")
            version = manifest.get("version")
            if not isinstance(version, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}", version):
                fail("LEARNING_DATASET_VERSION_INVALID")
            if manifest.get("training_status") != "candidate_not_teacher_verified" or manifest.get("independent_eval_required") is not True:
                fail("LEARNING_DATASET_UNVERIFIED_STATUS_REQUIRED")
            files, counts = manifest.get("files"), manifest.get("counts")
            if (not isinstance(files, dict) or not isinstance(counts, dict)
                or set(names) != set(files) | {"dataset_manifest.json"}
                or not (set(MEMBERS) | {PROMPTS} | set(TRAINER)) <= set(files)):
                fail("LEARNING_DATASET_MANIFEST_MEMBERSHIP_INVALID")
            content = {}
            for name, descriptor in files.items():
                value = archive.read(name)
                if (not isinstance(descriptor, dict) or descriptor.get("bytes") != len(value)
                    or descriptor.get("sha256") != sha(value)):
                    fail("LEARNING_DATASET_MANIFEST_HASH_MISMATCH")
                if name in MEMBERS or name == PROMPTS or name in TRAINER:
                    content[name] = value
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError) as exc:
        raise LearningAssetContractError("LEARNING_DATASET_ZIP_INVALID") from exc

    records, eval_prompts, train_groups, pref_groups = [], [], set(), set()
    prompt_splits = {}
    case_ids = set()
    for name, (kind, split) in MEMBERS.items():
        rows = list(_jsonl(content[name]))
        if not rows or type(counts.get(kind)) is not int or len(rows) != counts[kind]:
            fail("LEARNING_DATASET_COUNT_MISMATCH")
        for index, (line, row) in enumerate(rows, 1):
            case, group = _id(row.get("id")), _id(row.get("scenario_group"))
            if case in case_ids:
                fail("LEARNING_DATASET_DUPLICATE_CASE")
            case_ids.add(case)
            if split == "train":
                if row.get("training_eligible") != "candidate_only" or row.get("provenance") != "assistant_authored_synthetic":
                    fail("LEARNING_DATASET_CANDIDATE_REQUIRED")
                if kind == "preference_pairs":
                    pref_groups.add(group)
                else:
                    if row.get("dataset_split") != kind:
                        fail("LEARNING_DATASET_SPLIT_MISMATCH")
                    train_groups.add(group)
            else:
                if row.get("training_eligible") is not False or row.get("dataset_split") != "evaluation":
                    fail("LEARNING_DATASET_EVAL_ISOLATION_INVALID")
                eval_prompts.append({"id": case, "instruction": row.get("instruction")})
            prompt_hash = sha(_prompt(row.get("prompt") if kind == "preference_pairs" else row.get("instruction")).encode())
            if prompt_hash in prompt_splits and prompt_splits[prompt_hash] != split:
                fail("LEARNING_DATASET_PROMPT_SPLIT_LEAK")
            prompt_splits[prompt_hash] = split
            record = {
                "schema_version": SCHEMA_VERSION, "learning_asset_id": f"debugai-v{version}:{case}",
                "dataset_version": version, "case_id": case, "source_sha256": sha(line),
                "verification_state": "candidate", "split": split, "example_group_id": group,
                "rights": {"classification": "internal_only", "external_transmission": "unknown",
                           "local_learning": "unknown", "public_git_export": "denied"},
                "kb_search_eligible": False,
                "provenance": {"origin": "audited_debugai_dataset_zip", "archive_sha256": expected_sha.lower(),
                               "member": name, "line": index, "kind": kind, "prompt_sha256": prompt_hash},
            }
            assert_isolated_storage_allowed(record)
            records.append(record)
    if (len(train_groups) != counts.get("unique_training_scenarios") or not pref_groups <= train_groups
        or [row for _, row in _jsonl(content[PROMPTS])] != eval_prompts):
        fail("LEARNING_DATASET_SPLIT_OR_PROMPT_MANIFEST_MISMATCH")
    for name, count_key in TRAINER.items():
        if len(list(_jsonl(content[name]))) != counts.get(count_key):
            fail("LEARNING_DATASET_TRAINER_COUNT_MISMATCH")
    validate_learning_bundle(records, expected_dataset_version=version)
    return manifest, records


def _real_dir(path: Path) -> Path:
    try:
        st = path.lstat()
        if not stat.S_ISDIR(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400:
            fail("LEARNING_STORE_DIRECTORY_UNSAFE")
        return path.resolve(strict=True)
    except OSError as exc:
        raise LearningAssetContractError("LEARNING_STORE_DIRECTORY_MISSING") from exc


def _db_path(root: Path, create: bool) -> Path:
    root = _real_dir(root)
    data = _real_dir(root / "data")
    if data.parent != root:
        fail("LEARNING_STORE_DATA_ROOT_MISMATCH")
    directory = data / "learning"
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    directory = _real_dir(directory)
    if directory.parent != data:
        fail("LEARNING_STORE_ROOT_MISMATCH")
    path = directory / "learning-assets.sqlite3"
    if os.path.lexists(path):
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400:
            fail("LEARNING_STORE_FILE_UNSAFE")
        if os.name == "posix" and stat.S_IMODE(st.st_mode) & 0o077:
            fail("LEARNING_STORE_FILE_PERMISSIONS_UNSAFE")
    elif not create:
        fail("LEARNING_STORE_NOT_INITIALIZED")
    elif os.name == "posix":
        # Do not rely on the process umask for the private learning store.
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.close(fd)
    return path


DDL = (
    "CREATE TABLE IF NOT EXISTS datasets(version TEXT PRIMARY KEY, archive_sha TEXT UNIQUE NOT NULL, archive BLOB NOT NULL, manifest TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS assets(asset_id TEXT PRIMARY KEY, version TEXT NOT NULL REFERENCES datasets(version), case_id TEXT NOT NULL, group_id TEXT NOT NULL, split TEXT NOT NULL CHECK(split IN ('train','eval','holdout')), origin_sha TEXT NOT NULL, prompt_sha TEXT NOT NULL, metadata TEXT NOT NULL, UNIQUE(version,case_id))",
    "CREATE INDEX IF NOT EXISTS assets_case ON assets(case_id)",
    "CREATE INDEX IF NOT EXISTS assets_group ON assets(group_id)",
    "CREATE INDEX IF NOT EXISTS assets_origin ON assets(origin_sha)",
    "CREATE INDEX IF NOT EXISTS assets_prompt ON assets(prompt_sha)",
)


def _connect(root: Path, create=False):
    path = _db_path(root, create)
    if create:
        db = sqlite3.connect(path, timeout=10, isolation_level=None)
        db.execute("PRAGMA journal_mode=DELETE")
        db.execute("PRAGMA synchronous=FULL")
    else:
        db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10, isolation_level=None)
    db.execute("PRAGMA foreign_keys=ON")
    return db


def _dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _ledger_rows(db, version):
    return [json.loads(r[0]) for r in db.execute("SELECT metadata FROM assets WHERE version=? ORDER BY asset_id", (version,))]


def _sorted(records):
    return sorted(records, key=lambda r: r["learning_asset_id"])


def _validate_ledger(db, version, archive_sha, raw, manifest, records):
    actual = db.execute("SELECT archive_sha,archive,manifest FROM datasets WHERE version=?", (version,)).fetchone()
    if actual != (archive_sha, raw, _dump(manifest)) or _ledger_rows(db, version) != _sorted(records):
        fail("LEARNING_STORE_READBACK_MISMATCH")
    columns = db.execute("SELECT asset_id,case_id,group_id,split,origin_sha,prompt_sha FROM assets WHERE version=? ORDER BY asset_id", (version,)).fetchall()
    expected = [(r["learning_asset_id"],r["case_id"],r["example_group_id"],r["split"],r["source_sha256"],r["provenance"]["prompt_sha256"]) for r in _sorted(records)]
    if columns != expected:
        fail("LEARNING_STORE_INDEX_MISMATCH")


def _audit_all(db):
    if db.execute("PRAGMA user_version").fetchone()[0] != STORE_SCHEMA:
        fail("LEARNING_STORE_SCHEMA_UNSUPPORTED")
    if db.execute("PRAGMA integrity_check").fetchone() != ("ok",) or db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        fail("LEARNING_STORE_INTEGRITY_FAILED")
    for version, digest, raw in db.execute("SELECT version,archive_sha,archive FROM datasets"):
        manifest, records = inspect_bundle(raw, digest)
        if manifest["version"] != version:
            fail("LEARNING_STORE_VERSION_MISMATCH")
        _validate_ledger(db, version, digest, raw, manifest, records)


def _summary(manifest, records, digest, status):
    return {"status": status, "dataset_version": manifest["version"], "archive_sha256": digest,
            "records": len(records), "counts": {k: manifest["counts"][k] for k in ("sft","recovery","preference_pairs","evaluation","unique_training_scenarios")},
            "verification_state": "candidate", "rights_ledger": "NOT_CONNECTED", "kb_search_eligible": False}


def register(root: Path, source: Path, expected_sha: str):
    st = source.lstat()
    if not stat.S_ISREG(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400 or st.st_size > MAX_ORIGIN_BYTES:
        fail("LEARNING_DATASET_SOURCE_UNSAFE")
    with source.open("rb") as handle:
        raw = handle.read(MAX_ORIGIN_BYTES + 1)
    manifest, records = inspect_bundle(raw, expected_sha)
    version, digest = manifest["version"], sha(raw)
    db = _connect(root, True)
    try:
        db.execute("BEGIN IMMEDIATE")
        schema = db.execute("PRAGMA user_version").fetchone()[0]
        if schema == 0:
            if db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchone() is not None:
                fail("LEARNING_STORE_UNRECOGNIZED_SCHEMA")
            for statement in DDL:
                db.execute(statement)
            db.execute(f"PRAGMA user_version={STORE_SCHEMA}")
        _audit_all(db)
        previous = db.execute("SELECT archive_sha FROM datasets WHERE version=?", (version,)).fetchone()
        if previous:
            if previous[0] != digest:
                fail("LEARNING_STORE_VERSION_CONFLICT")
            _validate_ledger(db, version, digest, raw, manifest, records)
            status = "ALREADY_REGISTERED"
        else:
            for r in records:
                case, group, split, origin, prompt = (r["case_id"],r["example_group_id"],r["split"],r["source_sha256"],r["provenance"]["prompt_sha256"])
                if db.execute("SELECT 1 FROM assets WHERE (case_id=? AND (group_id<>? OR split<>?)) OR (group_id=? AND split<>?) OR (origin_sha=? AND (case_id<>? OR split<>? OR group_id<>?)) OR (prompt_sha=? AND split<>?) LIMIT 1", (case,group,split,group,split,origin,case,split,group,prompt,split)).fetchone():
                    fail("LEARNING_STORE_CROSS_VERSION_CONFLICT")
            db.execute("INSERT INTO datasets VALUES(?,?,?,?)", (version,digest,raw,_dump(manifest)))
            db.executemany("INSERT INTO assets VALUES(?,?,?,?,?,?,?,?)", [(r["learning_asset_id"],version,r["case_id"],r["example_group_id"],r["split"],r["source_sha256"],r["provenance"]["prompt_sha256"],_dump(r)) for r in records])
            _validate_ledger(db, version, digest, raw, manifest, records)
            status = "REGISTERED"
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
    finally:
        db.close()
    # Independent read-only reopening: a commit is not counted as a successful import until readback.
    check = _connect(root)
    try:
        check.execute("BEGIN")
        _audit_all(check)
        _validate_ledger(check, version, digest, raw, manifest, records)
    finally:
        check.close()
    return _summary(manifest, records, digest, status)


def get_candidate(root: Path, asset_id: str, *, include_local_review_payload=False):
    """Local candidate readback. Evaluation records are never returned by this entrypoint."""
    _id(asset_id)
    db = _connect(root)
    try:
        db.execute("BEGIN")
        _audit_all(db)
        row = db.execute("SELECT a.metadata,a.split,d.archive FROM assets a JOIN datasets d ON d.version=a.version WHERE a.asset_id=?", (asset_id,)).fetchone()
        if row is None:
            fail("LEARNING_STORE_ASSET_NOT_FOUND")
        if row[1] != "train":
            fail("LEARNING_STORE_EVALUATION_ISOLATED")
        record = json.loads(row[0])
        if not include_local_review_payload:
            return record
        prov = record["provenance"]
        with zipfile.ZipFile(io.BytesIO(row[2])) as archive:
            line = archive.read(prov["member"]).splitlines(keepends=True)[prov["line"]-1]
        if sha(line) != record["source_sha256"]:
            fail("LEARNING_STORE_ORIGIN_READBACK_MISMATCH")
        return {"metadata": record, "local_review_only": _json(line)}
    finally:
        db.close()


def get_training_input(root: Path, asset_id: str):
    """Read the local-only, label-free candidate input for DebugAI trainingPacket.

    This is a data projection, never an execution or external-transmission grant.
    Preference labels and held-out answers are deliberately not accessible here.
    """
    stored = get_candidate(root, asset_id, include_local_review_payload=True)
    row = stored["local_review_only"]
    fields = ("id", "scenario_group", "dataset_split", "training_eligible", "provenance",
              "verification_status", "teacher_model", "category", "difficulty", "instruction", "context", "evidence")
    if (any(k not in row for k in fields) or row["dataset_split"] not in {"sft", "recovery"}
        or row["training_eligible"] != "candidate_only" or row["provenance"] != "assistant_authored_synthetic"
        or row["verification_status"] != "authored_and_static_review_not_executed_or_teacher_verified"
        or row["teacher_model"] is not None or row["scenario_group"] != row["id"]
        or row["category"] not in {"requirements", "orchestration", "debugging", "efficiency", "kb", "quality_control", "failure_recovery"}
        or type(row["difficulty"]) is not int or not 1 <= row["difficulty"] <= 5
        or not isinstance(row["instruction"], str) or not row["instruction"].strip()
        or not isinstance(row["context"], str) or not isinstance(row["evidence"], list) or not row["evidence"]):
        fail("LEARNING_STORE_TRAINING_INPUT_INVALID")
    for item in row["evidence"]:
        if (not isinstance(item, dict) or set(item) != {"kind", "observation"}
            or item["kind"] != "synthetic_fixture" or not isinstance(item["observation"], str)
            or not item["observation"].strip()):
            fail("LEARNING_STORE_TRAINING_OBSERVATION_INVALID")
    return {k: row[k] for k in fields}


def verify(root: Path):
    db = _connect(root)
    try:
        db.execute("BEGIN")
        _audit_all(db)
        result = []
        for digest, raw in db.execute("SELECT archive_sha,archive FROM datasets ORDER BY version"):
            manifest, records = inspect_bundle(raw, digest)
            result.append(_summary(manifest, records, digest, "VERIFIED"))
        return {"status": "PASS", "datasets": result}
    finally:
        db.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kb-root", required=True, type=Path)
    sub = parser.add_subparsers(dest="action", required=True)
    intake = sub.add_parser("register")
    intake.add_argument("--archive", required=True, type=Path)
    intake.add_argument("--sha256", required=True)
    get = sub.add_parser("get")
    get.add_argument("--id", required=True)
    get.add_argument("--view", choices=("metadata", "training-input"), default="metadata")
    sub.add_parser("verify")
    args = parser.parse_args()
    try:
        if args.action == "register":
            result = register(args.kb_root,args.archive,args.sha256)
        elif args.action == "get":
            result = (get_training_input(args.kb_root,args.id) if args.view == "training-input"
                      else get_candidate(args.kb_root,args.id))
        else:
            result = verify(args.kb_root)
        print(_dump(result))
    except (LearningAssetContractError, OSError, sqlite3.Error) as exc:
        code = str(exc) if isinstance(exc, LearningAssetContractError) else "LEARNING_STORE_IO_OR_DB_ERROR"
        print(_dump({"status":"FAIL","error":code}),file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
