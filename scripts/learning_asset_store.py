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
from contextlib import closing
from typing import Any

from learning_asset_contract import (
    ID_RE, MAX_ORIGIN_BYTES, SCHEMA_VERSION, LearningAssetContractError,
    assert_isolated_storage_allowed, validate_learning_bundle,
    assert_local_learning_execution_allowed, rights_readback_binding,
    REVIEW_LABEL_FIELDS, iter_review_text, normalize_review_text, dev_label_fingerprints, evaluation_purpose,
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


def _inspect_audited_bundle(raw: bytes, expected_sha: str, *, on_train_row=None, on_family_prompt=None, on_dev_fingerprints=None) -> tuple[dict, list[dict]]:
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
            normalized_prompt = _prompt(row.get("prompt") if kind == "preference_pairs" else row.get("instruction"))
            prompt_hash = sha(normalized_prompt.encode())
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
            if on_train_row is not None and split == "train":
                on_train_row(record, line)
            if on_family_prompt is not None and kind in ("sft","recovery","evaluation"):
                on_family_prompt(record, normalized_prompt)
            if on_dev_fingerprints is not None and split=="eval":
                on_dev_fingerprints(dev_label_fingerprints(row))
    if (len(train_groups) != counts.get("unique_training_scenarios") or not pref_groups <= train_groups
        or [row for _, row in _jsonl(content[PROMPTS])] != eval_prompts):
        fail("LEARNING_DATASET_SPLIT_OR_PROMPT_MANIFEST_MISMATCH")
    for name, count_key in TRAINER.items():
        if len(list(_jsonl(content[name]))) != counts.get(count_key):
            fail("LEARNING_DATASET_TRAINER_COUNT_MISMATCH")
    validate_learning_bundle(records, expected_dataset_version=version)
    return manifest, records


def inspect_bundle(raw, expected_sha, *, on_train_row=None, on_family_prompt=None, on_dev_fingerprints=None, on_source_evidence=None):
    from learning_asset_original_intake import SCHEMA, GENERIC_SCHEMA, inspect
    if len(raw) <= MAX_ORIGIN_BYTES and sha(raw) == expected_sha.lower():
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                i=z.getinfo("dataset_manifest.json")
                if i.file_size <= 1024*1024:
                    manifest=_json(z.read(i))
                    if isinstance(manifest,dict) and manifest.get("schema") in (SCHEMA,GENERIC_SCHEMA):
                        original_schema = True
                    else:
                        original_schema = False
                else:
                    original_schema = False
        except (zipfile.BadZipFile,KeyError):
            original_schema = False
        # Once identified, an original bundle must use its own validator.
        # Never reinterpret a validator or evidence-callback failure as legacy.
        if original_schema:
            return inspect(raw,expected_sha.lower(),on_train_row=on_train_row,on_family_prompt=on_family_prompt,on_dev_fingerprints=on_dev_fingerprints,on_source_evidence=on_source_evidence)
    return _inspect_audited_bundle(raw,expected_sha,on_train_row=on_train_row,on_family_prompt=on_family_prompt,on_dev_fingerprints=on_dev_fingerprints)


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
    if create and os.name == "posix" and not os.path.lexists(path):
        # Concurrent first registration may win O_EXCL. Revalidate the actual
        # file below rather than failing a legitimate second SQLite writer.
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
    if os.path.lexists(path):
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400:
            fail("LEARNING_STORE_FILE_UNSAFE")
        if os.name == "posix" and stat.S_IMODE(st.st_mode) & 0o077:
            fail("LEARNING_STORE_FILE_PERMISSIONS_UNSAFE")
    elif not create or os.name == "posix":
        fail("LEARNING_STORE_NOT_INITIALIZED")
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


def _sorted(records):
    return sorted(records, key=lambda r: r["learning_asset_id"])


def _validate_ledger(db, version, archive_sha, raw, manifest, records, snapshot_row=None):
    # The audit already read the exact archive/manifest in this transaction.
    # Independent registration/repair readback still queries the stored bytes.
    actual = snapshot_row if snapshot_row is not None else db.execute(
        "SELECT archive_sha,archive,manifest FROM datasets WHERE version=?", (version,)).fetchone()
    if actual != (archive_sha, raw, _dump(manifest)):
        fail("LEARNING_STORE_READBACK_MISMATCH")
    expected=_sorted(records)
    rows=db.execute("SELECT asset_id,case_id,group_id,split,origin_sha,prompt_sha,metadata FROM assets WHERE version=? ORDER BY asset_id",(version,))
    count=0;index_mismatch=False
    for row in rows:
        if count>=len(expected):
            fail("LEARNING_STORE_READBACK_MISMATCH")
        r=expected[count];count+=1
        try:
            metadata=json.loads(row[6])
        except (TypeError,ValueError) as exc:
            raise LearningAssetContractError("LEARNING_STORE_READBACK_MISMATCH") from exc
        if metadata!=r:
            fail("LEARNING_STORE_READBACK_MISMATCH")
        columns=(r["learning_asset_id"],r["case_id"],r["example_group_id"],r["split"],r["source_sha256"],r["provenance"]["prompt_sha256"])
        index_mismatch |= row[:6]!=columns
    if count!=len(expected):
        fail("LEARNING_STORE_READBACK_MISMATCH")
    if index_mismatch:
        fail("LEARNING_STORE_INDEX_MISMATCH")


def _check_store_structure(db):
    if db.execute("PRAGMA user_version").fetchone()[0] != STORE_SCHEMA:
        fail("LEARNING_STORE_SCHEMA_UNSUPPORTED")
    if db.execute("PRAGMA integrity_check").fetchone() != ("ok",) or db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        fail("LEARNING_STORE_INTEGRITY_FAILED")


def _audit_all(db, on_verified=None, *, active_only=False, prevalidated=None, on_train_row=None, on_family_prompt=None, on_dev_fingerprints=None, on_source_evidence=None):
    """Audit all selected archives; reuse only exact bytes validated in this call.

    prevalidated is the private register operation's incoming inspected bundle,
    not a persisted PASS, mtime cache or caller-provided authorization.
    """
    _check_store_structure(db)
    sql="SELECT version,archive_sha,archive,manifest FROM datasets"
    params=()
    if active_only:
        from learning_asset_original_intake import excluded_digests
        params=tuple(sorted(excluded_digests()))
        sql+=" WHERE archive_sha NOT IN ("+",".join("?" for _ in params)+")"
    for version, digest, raw, stored_manifest in db.execute(sql+" ORDER BY version",params):
        if prevalidated is not None and (version, digest, raw) == prevalidated[:3] and on_train_row is None and on_family_prompt is None and on_dev_fingerprints is None and on_source_evidence is None:
            manifest, records = prevalidated[3:]
        elif on_train_row is not None or on_family_prompt is not None or on_dev_fingerprints is not None or on_source_evidence is not None:
            # Training rows or local family prompt features only. Holdout
            # payloads and evaluation answers are not passed to callbacks.
            # No result leaves the snapshot until archive and ledger checks pass.
            manifest, records = inspect_bundle(raw, digest, on_train_row=on_train_row, on_family_prompt=on_family_prompt, on_dev_fingerprints=on_dev_fingerprints, on_source_evidence=on_source_evidence)
        else:
            manifest, records = inspect_bundle(raw, digest)
        if manifest["version"] != version:
            fail("LEARNING_STORE_VERSION_MISMATCH")
        _validate_ledger(db, version, digest, raw, manifest, records,(digest,raw,stored_manifest))
        if on_verified is not None:
            on_verified(manifest, records, digest)


def _candidate_registration_receipt(manifest, records, archive_sha):
    # Derived from the independently reopened/audited durable SQLite rows.
    # Stable across re-registration; does not certify learning rights.
    assets=[{"asset_id":r["learning_asset_id"],"source_sha256":r["source_sha256"],
             "scenario_group":r["example_group_id"],"split":r["split"],
             "provenance":r["provenance"]} for r in _sorted(records)]
    body={"schema":"gace.kb.candidate-registration-readback.v1",
          "dataset_version":manifest["version"],"archive_sha256":archive_sha,
          "manifest_sha256":sha(_dump(manifest).encode()),
          "asset_count":len(assets),"assets_sha256":sha(_dump(assets).encode()),
          "authority":"CANDIDATE_STORAGE_ONLY"}
    return {**body,"receipt_sha256":sha(_dump(body).encode())}


def stable_asset_identity(record):
    # Content identity across dataset versions, without replacing existing IDs.
    body={k:record[k] for k in ("case_id","example_group_id","split","source_sha256")}
    return sha(_dump(body).encode())


def _snapshot_candidate_groups(db, *, verified_records=None):
    # Existing direct readback path remains available for explicit isolation
    # diagnostics. Admission passes metadata verified in the same transaction.
    if verified_records is None:
        from learning_asset_original_intake import excluded_digests
        excluded=tuple(sorted(excluded_digests()))
        sql="SELECT a.metadata FROM assets a JOIN datasets d ON a.version=d.version WHERE d.archive_sha NOT IN ("+",".join("?" for _ in excluded)+") ORDER BY a.asset_id"
        records=[_json(row[0].encode()) for row in db.execute(sql,excluded)]
    else:
        records=sorted(verified_records,key=lambda r:r["learning_asset_id"])
    # Exact dedup is not independent semantic verification.
    splits={};purposes={}
    for r in records:
        keys=(("case",r["case_id"]),("scenario",r["example_group_id"]),
              ("source",r["source_sha256"]),("prompt",r["provenance"]["prompt_sha256"]))
        for key in keys:
            if key in splits and splits[key]!=r["split"]:
                fail("LEARNING_SNAPSHOT_SPLIT_CONFLICT")
            splits[key]=r["split"]
            purpose=evaluation_purpose(r)
            if purpose is not None:
                if key in purposes and purposes[key]!=purpose:
                    fail("LEARNING_SNAPSHOT_EVALUATION_PURPOSE_CONFLICT")
                purposes[key]=purpose
    train=[r for r in records if r["split"]=="train" and r["provenance"]["kind"] in ("sft","recovery")]
    parent=list(range(len(train)))
    def find(i):
        while parent[i]!=i:
            parent[i]=parent[parent[i]]
            i=parent[i]
        return i
    seen={}
    for i,r in enumerate(train):
        keys=(("identity",stable_asset_identity(r)),("group",r["example_group_id"]),
              ("prompt",r["provenance"]["prompt_sha256"]))
        for key in keys:
            if key in seen:
                a,b=find(i),find(seen[key])
                parent[max(a,b)]=min(a,b)
            else:seen[key]=i
    groups={}
    for i,r in enumerate(train):
        groups.setdefault(find(i),[]).append({"asset_id":r["learning_asset_id"],
                "stable_identity":stable_asset_identity(r)})
    members=sorted([sorted(v,key=lambda r:r["asset_id"]) for v in groups.values()],
                   key=lambda g:g[0]["asset_id"])
    # The readback is a commitment to the complete candidate metadata,
    # not a permission to export labels or an independently accepted holdout.
    def split_commitment(split):
        selected=[r for r in records if r["split"]==split]
        return len(selected), sha(_dump(selected).encode()) if selected else None
    eval_count, eval_digest=split_commitment("eval")
    holdout_count, holdout_digest=split_commitment("holdout")
    layers={}
    for purpose in ("DEV","ADOPTION","FINAL","UNASSIGNED"):
        selected=[r for r in records if evaluation_purpose(r)==purpose]
        layers[purpose]={"candidate_count":len(selected),
                         "candidate_manifest_sha256":sha(_dump(selected).encode()) if selected else None,
                         "declared_owner_count":len({r["provenance"]["evaluation_owner_ref"] for r in selected if "evaluation_owner_ref" in r["provenance"]}),
                         "owner_verified":False,"access_history_verified":False,
                         "use_count":None,"independent_receipt_sha256":None}
    return {"candidate_provenance_sha256":sha(_dump(records).encode()),
            "evaluation_layers":layers,
            "evaluation_candidate_count":eval_count,
            "evaluation_candidate_sha256":eval_digest,
            "holdout_candidate_count":holdout_count,
            "holdout_candidate_sha256":holdout_digest,
            "holdout_sha256":None,
            "holdout_status":"NOT_INDEPENDENTLY_VERIFIED" if holdout_count else "NOT_REGISTERED",
            "unique_candidate_groups":len(members),
            "duplicate_candidate_count":len(train)-len(members),
            "candidate_groups_sha256":sha(_dump(members).encode()),
            "evaluation_isolation":"PASS_EXACT_CASE_GROUP_SOURCE_PROMPT"}


def audit_dataset_gate(root, target_model):
    """Read-only admission audit, not a trainer export or rights issuer.
    No evaluation payload is read out. Absent owner proof excludes the affected
    candidate. Never fabricate a formal dataset hash for an empty selection.
    """
    if not isinstance(target_model,str) or not target_model.strip():
        fail("LEARNING_RIGHTS_MODEL_REQUIRED")
    db=_connect(root)
    try:
        db.execute("BEGIN")
        from learning_asset_original_intake import excluded_digests
        excluded=tuple(sorted(excluded_digests()))
        receipts=[];records=[]
        def collect(manifest,rows,digest):
            receipts.append(_candidate_registration_receipt(manifest,rows,digest))
            records.extend(rows)
        _audit_all(db,collect,active_only=True)
        if tuple(sorted(excluded_digests()))!=excluded:
            fail("LEARNING_STORE_EXCLUSION_POLICY_CHANGED")
        group_audit=_snapshot_candidate_groups(db,verified_records=records)
        candidates=[]; counts={}; unverified={"sft":0,"recovery":0}
        def exclude(code):counts[code]=counts.get(code,0)+1
        excluded_count=db.execute("SELECT COUNT(*) FROM assets a JOIN datasets d ON d.version=a.version WHERE d.archive_sha IN ("+",".join("?" for _ in excluded)+")",excluded).fetchone()[0]
        if excluded_count:
            counts["MASTER_SOURCE_EXCLUDED"]=excluded_count
        for record in sorted(records,key=lambda r:r["learning_asset_id"]):
            if record["split"]!="train":
                exclude("EVALUATION_ISOLATED")
                continue
            if record["provenance"]["kind"] not in ("sft","recovery"):
                exclude("NON_SFT_RECOVERY")
                continue
            binding=rights_readback_binding(record,purpose="local_learning",target_model=target_model)
            candidates.append(binding)
            # Candidate metadata and teacher assertions are not independent
            # verification or execution evidence. Keep both origins excluded,
            # even if a legacy rights check unexpectedly returns.
            unverified[record["provenance"]["kind"]]+=1
            try:
                assert_local_learning_execution_allowed(record)
            except LearningAssetContractError as exc:
                exclude(str(exc))
                continue
            # Defensive: the legacy gate returns no authenticated receipt or
            # independent acceptance, so a permissive flag cannot admit rows.
            exclude("LEARNING_OWNER_RECEIPT_AND_INDEPENDENT_ACCEPTANCE_REQUIRED")
        body={"schema":"gace.kb.dataset-gate-audit.v1","target_model":target_model,
              "candidate_registration_receipts":receipts,
              "audit_scope":"ACTIVE_ONLY_EXCLUDED_HISTORY_NOT_VERIFIED",
              "candidate_bindings_sha256":sha(_dump(candidates).encode()),
              "candidate_count":len(candidates),"excluded_counts":counts,
              **group_audit,
              "independent_verification_status":"NOT_CONNECTED",
              "unverified_candidate_counts":unverified,
              "teacher_output_admitted_count":0,
              "execution_verified_recovery_admitted_count":0,
              "admitted_count":0,"dataset_sha256":None,"rights_receipts":[],
              "status":"BLOCKED_RIGHTS_OWNER"}
        return {**body,"audit_sha256":sha(_dump(body).encode())}
    finally:
        db.close()


def _summary(manifest, records, digest, status):
    return {"status": status, "dataset_version": manifest["version"], "archive_sha256": digest,
            "records": len(records), "counts": {k: manifest["counts"][k] for k in ("sft","recovery","preference_pairs","evaluation","unique_training_scenarios")},
            "verification_state": "candidate", "rights_ledger": "NOT_CONNECTED", "kb_search_eligible": False,
            "registration_receipt": _candidate_registration_receipt(manifest, records, digest)}


def _read_regular_bytes(path: Path, limit: int) -> bytes:
    """Bound allocation by the actual file size, preserving the hard limit.

    Recheck the opened descriptor and path, and reject growth, truncation,
    replacement or concurrent mutation. Never preallocate the global archive
    limit for each small file (especially on Windows).
    """
    def validate(st):
        if (not stat.S_ISREG(st.st_mode) or
                getattr(st, "st_file_attributes", 0) & 0x400 or
                not 0 <= st.st_size <= limit):
            fail("LEARNING_DATASET_SOURCE_UNSAFE")

    def identity(st):
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns,
                getattr(st, "st_birthtime_ns", None))

    def same_observation(st):
        return identity(st) + (st.st_ctime_ns,)

    before = path.lstat()
    validate(before)
    flags = (os.O_RDONLY | getattr(os, "O_BINARY", 0) |
             getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as handle:
        opened = os.fstat(handle.fileno())
        validate(opened)
        # On Windows path stat can expose creation time as ctime while fd
        # stat exposes metadata change time (CPython #157671). Compare
        # identity across APIs; compare ctime only within the same API.
        if (identity(opened) != identity(before) or
                (os.name != "nt" and same_observation(opened) != same_observation(before))):
            fail("LEARNING_DATASET_SOURCE_CHANGED")
        raw = handle.read(opened.st_size + 1)
        after = os.fstat(handle.fileno())
        current = path.lstat()
        validate(after)
        validate(current)
        if (len(raw) != opened.st_size or
                same_observation(after) != same_observation(opened) or
                same_observation(current) != same_observation(before)):
            fail("LEARNING_DATASET_SOURCE_CHANGED")
    return raw


def register(root: Path, source: Path, expected_sha: str):
    raw = _read_regular_bytes(source, MAX_ORIGIN_BYTES)
    return _register_raw(root,raw,expected_sha)


def _register_raw(root,raw,expected_sha):
    from learning_asset_original_intake import excluded_digests, SCHEMA
    excluded=excluded_digests()
    if sha(raw) in excluded:fail("LEARNING_STORE_SOURCE_EXCLUDED")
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
        # One full historical integrity audit before using existing metadata
        # for cross-version conflict/exclusion checks. For exact replay, reuse
        # the freshly inspected incoming archive only after byte equality.
        _audit_all(db, prevalidated=(version,digest,raw,manifest,records))
        if excluded_digests()!=excluded:
            fail("LEARNING_STORE_EXCLUSION_POLICY_CHANGED")
        previous = db.execute("SELECT archive_sha FROM datasets WHERE version=?", (version,)).fetchone()
        if previous:
            if previous[0] != digest:
                fail("LEARNING_STORE_VERSION_CONFLICT")
            _validate_ledger(db, version, digest, raw, manifest, records)
            status = "ALREADY_REGISTERED"
        else:
            # Existing bundle validation already checks intra-bundle identity
            # and split isolation. Cross-version queries are meaningful only
            # when historical asset rows actually exist.
            historical=db.execute("SELECT 1 FROM assets LIMIT 1").fetchone() is not None
            # Only candidate metadata; prevent reuse across evaluation purposes
            # even when both purposes have the same physical holdout split.
            excluded_sql=",".join("?" for _ in excluded)
            excluded_params=tuple(sorted(excluded))
            for r in records if historical else ():
                case, group, split, origin, prompt = (r["case_id"],r["example_group_id"],r["split"],r["source_sha256"],r["provenance"]["prompt_sha256"])
                # Existing pinned owner-approved originals keep their historical identity.
                # New imports matching the excluded archive require lineage review.
                if manifest.get("schema")!=SCHEMA and db.execute("SELECT 1 FROM assets a JOIN datasets d ON d.version=a.version WHERE d.archive_sha IN ("+excluded_sql+") AND (a.case_id=? OR a.group_id=? OR a.origin_sha=? OR a.prompt_sha=?) LIMIT 1",(*excluded_params,case,group,origin,prompt)).fetchone():
                    fail("LEARNING_STORE_EXCLUDED_LINEAGE_REVIEW_REQUIRED")
                if db.execute("SELECT 1 FROM assets WHERE (case_id=? AND (group_id<>? OR split<>?)) OR (group_id=? AND split<>?) OR (origin_sha=? AND (case_id<>? OR split<>? OR group_id<>?)) OR (prompt_sha=? AND split<>?) LIMIT 1", (case,group,split,group,split,origin,case,split,group,prompt,split)).fetchone():
                    fail("LEARNING_STORE_CROSS_VERSION_CONFLICT")
                purpose=evaluation_purpose(r)
                if purpose is not None:
                    for (old_metadata,) in db.execute("SELECT metadata FROM assets WHERE split=? AND (case_id=? OR group_id=? OR origin_sha=? OR prompt_sha=?)",(split,case,group,origin,prompt)):
                        if evaluation_purpose(_json(old_metadata.encode()))!=purpose:
                            fail("LEARNING_STORE_EVALUATION_PURPOSE_CONFLICT")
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
        if check.execute("PRAGMA user_version").fetchone()[0] != STORE_SCHEMA:
            fail("LEARNING_STORE_SCHEMA_UNSUPPORTED")
        # Independent exact target readback. Do not decompress and re-audit
        # every unrelated historical archive a second time after this write.
        _validate_ledger(check, version, digest, raw, manifest, records)
    finally:
        check.close()
    return _summary(manifest, records, digest, status)



def _case_teacher_digest(value):
    return sha(_dump(value).encode())


def _case_teacher_hash(value):
    return isinstance(value,str) and bool(re.fullmatch("[a-f0-9]{64}",value))


def _case_teacher_answer(packet):
    return packet["teacher_answer"] if packet["schema"]=="gace.dq.teacher-candidate-return/v3" else packet["revision"]


def _validate_direct_case_teacher_packet(packet):
    fields={"schema","source","teacher_answer","data_class","training_execution_authorized",
            "external_transmission_authorized","candidate_digest"}
    if (set(packet)!=fields or packet["data_class"]!="LOCAL_ONLY"
            or packet["training_execution_authorized"] is not False
            or packet["external_transmission_authorized"] is not False
            or packet["candidate_digest"]!=_case_teacher_digest({k:v for k,v in packet.items() if k!="candidate_digest"})):
        fail("LEARNING_CASE_TEACHER_PACKET_INVALID")
    source,answer=packet["source"],packet["teacher_answer"]
    if (not isinstance(source,dict) or (source.get("schema"),source.get("authority")) not in
            (("gace.kb.original-candidate-review-input.v1","CANDIDATE_REVIEW_ONLY"),
             ("gace.direct-native-review/v1","DIRECT_ORIGINAL_READ_ONLY"))
            or source.get("execution_authorized") is not False
            or source.get("kind") not in ("sft","recovery")
            or source.get("review_sha256")!=_case_teacher_digest({k:v for k,v in source.items() if k!="review_sha256"})):
        fail("LEARNING_CASE_TEACHER_SOURCE_INVALID")
    _id(source.get("asset_id"))
    if (not isinstance(answer,dict) or set(answer)!={"schema","binding","answer","finish_reason","data_class",
                "quality_status","training_execution_authorized","result_digest"}
            or answer["schema"]!="gace.ai-core.direct-teacher-answer/v1" or answer["finish_reason"]!="stop"
            or answer["data_class"]!="LOCAL_ONLY" or answer["quality_status"]!="NOT_INDEPENDENTLY_VERIFIED"
            or answer["training_execution_authorized"] is not False or not isinstance(answer["answer"],str)
            or not answer["answer"].strip() or answer["result_digest"]!=_case_teacher_digest({k:v for k,v in answer.items() if k!="result_digest"})):
        fail("LEARNING_CASE_TEACHER_DIRECT_ANSWER_INVALID")
    b=answer["binding"]
    keys={"asset_id","case_id","review_sha256","target_model"}
    if (not isinstance(b,dict) or set(b)!=keys|{"case_teacher_effect_id","teacher_receipt_digest","request_digest"}
            or any(b[k]!=source.get(k) for k in ("asset_id","case_id","review_sha256"))
            or b["target_model"] not in ("Qwen/Qwen3.5-4B","Qwen/Qwen2.5-Coder-7B-Instruct")
            or not all(_case_teacher_hash(b[k]) for k in ("request_digest","teacher_receipt_digest"))
            or b["case_teacher_effect_id"]!="case-teacher-direct-"+_case_teacher_digest(
                ["direct-teacher-v1",{k:b[k] for k in keys},b["request_digest"]])):
        fail("LEARNING_CASE_TEACHER_TRAJECTORY_BINDING")
    if source["schema"]=="gace.direct-native-review/v1":
        if (b["target_model"]!="Qwen/Qwen3.5-4B" or source.get("kind")!="sft"
                or not isinstance(source.get("dataset_version"),str)
                or not source["dataset_version"].startswith("direct-native-")
                or source["dataset_version"].startswith("direct-native-decision-")
                or source.get("asset_id")!=source.get("case_id")
                or not re.fullmatch(r"native-[a-f0-9]{64}",source.get("case_id",""))):
            fail("LEARNING_CASE_TEACHER_NATIVE_WEIGHT_BINDING")
    return source,b["target_model"]


def _validate_case_teacher_packet(packet):
    """Bind a Core-owned complete trajectory, not a caller's quality verdict."""
    if isinstance(packet,dict) and packet.get("schema")=="gace.dq.teacher-candidate-return/v3":
        return _validate_direct_case_teacher_packet(packet)
    fields={"schema","source","initial","teacher_guidance","revision","data_class",
            "training_execution_authorized","external_transmission_authorized","candidate_digest"}
    if (not isinstance(packet,dict) or set(packet)!=fields
            or packet["schema"]!="gace.dq.teacher-candidate-return/v2"
            or packet["data_class"]!="LOCAL_ONLY"
            or packet["training_execution_authorized"] is not False
            or packet["external_transmission_authorized"] is not False
            or packet["candidate_digest"]!=_case_teacher_digest({k:v for k,v in packet.items() if k!="candidate_digest"})):
        fail("LEARNING_CASE_TEACHER_PACKET_INVALID")
    source,initial,guidance,revision=(packet[k] for k in ("source","initial","teacher_guidance","revision"))
    if not all(isinstance(v,dict) for v in (source,initial,guidance,revision)):
        fail("LEARNING_CASE_TEACHER_PACKET_INVALID")
    native=source.get("schema")=="gace.direct-native-review/v1"
    if ((source.get("schema"),source.get("authority")) not in
            (("gace.kb.original-candidate-review-input.v1","CANDIDATE_REVIEW_ONLY"),
             ("gace.direct-native-review/v1","DIRECT_ORIGINAL_READ_ONLY"))
            or source.get("execution_authorized") is not False
            or source.get("kind") not in ("sft","recovery")
            or source.get("review_sha256")!=_case_teacher_digest({k:v for k,v in source.items() if k!="review_sha256"})):
        fail("LEARNING_CASE_TEACHER_SOURCE_INVALID")
    _id(source.get("asset_id"))
    for record,schema in ((initial,"gace.ai-core.student-practice-result/v1"),
                          (revision,"gace.ai-core.guided-student-practice/v1")):
        if (record.get("schema")!=schema or record.get("data_class")!="LOCAL_ONLY"
                or record.get("quality_status")!="NOT_INDEPENDENTLY_VERIFIED"
                or record.get("teacher_called") is not False or record.get("training_execution_authorized") is not False
                or record.get("finish_reason")!="stop" or not isinstance(record.get("answer"),str)
                or not record["answer"].strip() or not isinstance(record.get("binding"),dict)
                or not isinstance(record.get("weight_identity"),dict)
                or record["weight_identity"].get("status") not in ("NOT_VERIFIED","PROMOTED_VERIFIED")
                or record.get("result_digest")!=_case_teacher_digest({k:v for k,v in record.items() if k!="result_digest"})):
            fail("LEARNING_CASE_TEACHER_STUDENT_INVALID")
    base,rev=initial["binding"],revision["binding"]
    if native:
        version=source.get("dataset_version");weight=initial["weight_identity"]
        if (source.get("kind")!="sft" or not isinstance(version,str) or not version.startswith("direct-native-")
                or version.startswith("direct-native-decision-") or base.get("run_id")!=version
                or base.get("dataset_version")!=version or source.get("asset_id")!=source.get("case_id")
                or not re.fullmatch(r"native-[a-f0-9]{64}",source.get("case_id",""))
                or weight!=revision["weight_identity"] or weight.get("schema")!="gace.ai-core.inference-weight/v1"
                or weight.get("model_id")!=base.get("target_model")
                or not isinstance(weight.get("training_run_id"),str)
                or not weight["training_run_id"].startswith(("direct-native-","native-education-"))
                or weight["training_run_id"].startswith("direct-native-decision-")
                or not all(_case_teacher_hash(weight.get(k)) for k in ("trained_binding_digest","artifact_sha256"))):
            fail("LEARNING_CASE_TEACHER_NATIVE_WEIGHT_BINDING")
    identity=["case-guidance-v1",initial["result_digest"]]
    if "recoach" in base:fail("LEARNING_CASE_TEACHER_TRAJECTORY_BINDING")
    if "recoach" in rev:
        lineage=rev["recoach"]
        if (not isinstance(lineage,dict) or set(lineage)!={"parent_effect_id","parent_receipt_digest",
                    "parent_candidate_digest","parent_revision_result_digest","feedback_digest"}
                or not isinstance(lineage["parent_effect_id"],str)
                or not re.fullmatch(r"case-teacher-[a-f0-9]{64}",lineage["parent_effect_id"])
                or lineage["parent_effect_id"]==rev.get("case_teacher_effect_id")
                or not all(_case_teacher_hash(lineage[k]) for k in ("parent_receipt_digest","parent_candidate_digest",
                    "parent_revision_result_digest","feedback_digest"))):
            fail("LEARNING_CASE_TEACHER_RECOACH_LINEAGE_INVALID")
        identity=["case-guidance-v2",initial["result_digest"],lineage]
    model=base.get("target_model")
    gate={"Qwen/Qwen3.5-4B":"qwen35","Qwen/Qwen2.5-Coder-7B-Instruct":"coder"}.get(model)
    if (gate is None or any(r["weight_identity"].get("gate_model")!=gate for r in (initial,revision))
            or any(base.get(k)!=source.get(k) for k in ("asset_id","case_id","review_sha256"))
            or any(rev.get(k)!=v for k,v in base.items() if k!="prompt_sha256")
            or not all(_case_teacher_hash(v) for v in (base.get("prompt_sha256"),rev.get("prompt_sha256"),rev.get("teacher_receipt_digest")))
            or revision.get("case_specific_teacher_review") is not True
            or rev.get("baseline_result_digest")!=initial["result_digest"]
            or rev.get("case_teacher_effect_id")!="case-teacher-"+_case_teacher_digest(identity)
            or "guidance_digest" in rev
            or set(guidance)!={"feedback","correction","verification_criteria"}
            or not all(isinstance(v,str) and v.strip() and len(v.encode())<=6000 for v in guidance.values())
            or rev.get("case_teacher_guidance_digest")!=_case_teacher_digest(guidance)):
        fail("LEARNING_CASE_TEACHER_TRAJECTORY_BINDING")
    return source,model


def _validate_case_teacher_verification(packet,proof,*,expected_decision="PASS"):
    fields={"schema","candidate_digest","source_review_sha256","revision_result_digest","owner_id",
            "method","test_digest","evidence_sha256","decision","receipt_sha256"}
    source=packet["source"];revision=_case_teacher_answer(packet)
    if (not isinstance(proof,dict) or set(proof)!=fields
            or proof["schema"]!="gace.kb.case-teacher-verification/v1"
            or proof["candidate_digest"]!=packet["candidate_digest"]
            or proof["source_review_sha256"]!=source["review_sha256"]
            or proof["revision_result_digest"]!=revision["result_digest"]
            or expected_decision not in ("PASS","FAIL") or proof["decision"]!=expected_decision or proof["method"] not in ("SANDBOX","INDEPENDENT_EVALUATION")
            or not all(_case_teacher_hash(proof[k]) for k in ("test_digest","evidence_sha256","receipt_sha256"))
            or proof["receipt_sha256"]!=_case_teacher_digest({k:v for k,v in proof.items() if k!="receipt_sha256"})):
        fail("LEARNING_CASE_TEACHER_VERIFICATION_INVALID")
    _id(proof["owner_id"])
    if proof["owner_id"].casefold() in ("self","anonymous","teacher_model","deepseek","qwen35","coder",
            "qwen/qwen3.5-4b","qwen/qwen2.5-coder-7b-instruct","deepseek/deepseek-v4.1-flash-1017"):
        fail("LEARNING_CASE_TEACHER_VERIFIER_NOT_INDEPENDENT")


def _check_case_source(root,source,model,read_rights,read_native_source):
    if source.get("schema")=="gace.direct-native-review/v1":
        if not callable(read_native_source) or read_native_source(source,model)!=source:
            fail("LEARNING_CASE_TEACHER_SOURCE_CHANGED")
        return
    reviews,_=_read_rights_bound_practice(root,[source["asset_id"]],model,read_rights)
    if reviews!=[source]:fail("LEARNING_CASE_TEACHER_SOURCE_CHANGED")


def read_native_education_source(root,source,model,*,read_selection,read_rights,read_queue):
    """Re-read the exact original range via the existing pinned owner queue.
    No registration, synthetic rubric, external send or new right is granted.
    """
    from learning_asset_public_intake import read_direct_native_training_range
    if not all(callable(x) for x in (read_selection,read_rights,read_queue)):
        fail("LEARNING_FORMAL_OWNER_NOT_CONNECTED")
    version=source.get("dataset_version")
    queue=_json(_dump(read_native_queue_for_progress(read_queue,[])).encode())
    next_native_training([],lambda:queue)
    entries=[e for e in queue if e["dataset_version"]==version and e["target_model"]==model
             and e.get("objective")!="decision-v1"]
    if len(entries)!=1:fail("LEARNING_CASE_TEACHER_SOURCE_CHANGED")
    request={"dataset_version":version,"target_model":model,"dev_holdout_digest":entries[0]["dev_holdout_digest"]}
    selected=_json(_dump(read_selection(request)).encode())
    if (selected.get("dataset_version")!=version or selected.get("target_model")!=model
            or not isinstance(selected.get("direct_source"),dict)):
        fail("LEARNING_CASE_TEACHER_SOURCE_CHANGED")
    span=selected["direct_source"]
    grant=direct_source_right(root,span,model,"local_learning",read_rights)
    rows=read_direct_native_training_range(root,span,dataset_version=version,target_model=model)
    matches=[direct_original_review(row) for row in rows if direct_original_review(row)["case_id"]==source.get("case_id")]
    if (matches!=[source] or read_selection(request)!=selected or read_native_queue_for_progress(read_queue,[])!=queue
            or direct_source_right(root,span,model,"local_learning",read_rights)!=grant):
        fail("LEARNING_CASE_TEACHER_SOURCE_CHANGED")
    return matches[0]


def read_case_teacher_rubric(root,packet,*,read_rights,read_case_rubric,read_native_source=None):
    """Independent owner rubric for the exact local teaching trajectory.

    A teacher's verification_criteria is not an independent rubric. This
    reads the installed owner's decision and current original local rights;
    it creates neither a rubric nor a grant.
    """
    if not callable(read_rights) or not callable(read_case_rubric):
        fail("LEARNING_CASE_TEACHER_RUBRIC_OWNER_NOT_CONNECTED")
    if isinstance(packet,dict) and packet.get("schema")=="gace.kb.case-rubric-source/v1":
        # Before any paid effect, the same owner may read the existing
        # independent rubric by exact source identity and current local right.
        # This lookup issues no grant, teacher request or verification receipt.
        fields={"schema","asset_id","target_model","source_review_sha256"}
        if (set(packet) not in (fields,fields|{"source"})
                or not _case_teacher_hash(packet["source_review_sha256"])
                or packet["target_model"] not in ("Qwen/Qwen3.5-4B","Qwen/Qwen2.5-Coder-7B-Instruct")):
            fail("LEARNING_CASE_TEACHER_RUBRIC_SOURCE_INVALID")
        _id(packet["asset_id"])
        if "source" in packet:
            source=packet["source"]
            if (not isinstance(source,dict) or source.get("schema")!="gace.direct-native-review/v1"
                    or packet["target_model"]!="Qwen/Qwen3.5-4B"
                    or source.get("asset_id")!=packet["asset_id"]
                    or source.get("review_sha256")!=packet["source_review_sha256"]):
                fail("LEARNING_CASE_TEACHER_SOURCE_CHANGED")
            _check_case_source(root,source,packet["target_model"],read_rights,read_native_source)
        else:
            reviews,_=_read_rights_bound_practice(root,[packet["asset_id"]],packet["target_model"],read_rights)
            if len(reviews)!=1 or reviews[0]["review_sha256"]!=packet["source_review_sha256"]:
                fail("LEARNING_CASE_TEACHER_SOURCE_CHANGED")
            source=reviews[0]
    else:
        source,model=_validate_case_teacher_packet(packet)
        _check_case_source(root,source,model,read_rights,read_native_source)
    # An explicit absence from the configured owner is a case-local wait.
    # Malformed, changed or unconfigured authority remains a hard denial.
    value=read_case_rubric(source["review_sha256"])
    if value is None:
        fail("CASE_EVAL_RUBRIC_NOT_AVAILABLE")
    rubric=_json(_dump(value).encode())
    fields={"schema","source_review_sha256","owner_id","method","scope","criteria","rubric_digest"}
    if (not isinstance(rubric,dict) or set(rubric)!=fields
            or rubric["schema"]!="gace.kb.case-evaluation-rubric/v1"
            or rubric["source_review_sha256"]!=source["review_sha256"]
            or rubric["method"]!="INDEPENDENT_EVALUATION" or rubric["scope"]!="TEXT_ONLY"
            or not _case_teacher_hash(rubric["rubric_digest"])
            or rubric["rubric_digest"]!=_case_teacher_digest({k:v for k,v in rubric.items() if k!="rubric_digest"})
            or not isinstance(rubric["criteria"],list) or not 1<=len(rubric["criteria"])<=24):
        fail("LEARNING_CASE_TEACHER_RUBRIC_INVALID")
    _id(rubric["owner_id"])
    if rubric["owner_id"].casefold() in ("self","anonymous","deepseek","teacher_model","qwen35","coder",
            "qwen/qwen3.5-4b","qwen/qwen2.5-coder-7b-instruct","deepseek/deepseek-v4.1-flash-1017"):
        fail("LEARNING_CASE_TEACHER_VERIFIER_NOT_INDEPENDENT")
    ids=set()
    for criterion in rubric["criteria"]:
        if (not isinstance(criterion,dict) or set(criterion)!={"id","requirement"}
                or not isinstance(criterion["id"],str) or not re.fullmatch("[A-Za-z0-9_-]{1,80}",criterion["id"])
                or criterion["id"] in ids or not isinstance(criterion["requirement"],str)
                or not criterion["requirement"].strip() or len(criterion["requirement"].encode())>4000):
            fail("LEARNING_CASE_TEACHER_RUBRIC_INVALID")
        ids.add(criterion["id"])
    if "exact_answer_sha256" in ids and (
            len(rubric["criteria"])!=1 or not re.fullmatch(
                r"canonical-json-sha256:[a-f0-9]{64}",rubric["criteria"][0]["requirement"])):
        fail("LEARNING_CASE_TEACHER_RUBRIC_INVALID")
    if _json(_dump(read_case_rubric(source["review_sha256"])).encode())!=rubric:
        fail("LEARNING_CASE_TEACHER_RUBRIC_CHANGED")
    return rubric


def register_case_teacher_candidate(root,packet,*,read_rights,read_case_verification,read_native_source=None):
    """Reuse the existing private owner and candidate archive for general KB cases.

    The pinned independent verifier must read actual evidence for this exact
    trajectory (including the Core teacher ledger). A PASS supplied by the
    caller or by the teacher itself is never accepted. The new archive is
    still only a candidate; existing rights and formal v2 owner checks apply.
    """
    from learning_asset_original_intake import build_generic
    if not callable(read_rights) or not callable(read_case_verification):
        fail("LEARNING_CASE_TEACHER_VERIFIER_NOT_CONNECTED")
    packet=_json(_dump(packet).encode())
    source,model=_validate_case_teacher_packet(packet)
    _check_case_source(root,source,model,read_rights,read_native_source)
    proof=_json(_dump(read_case_verification(_json(_dump(packet).encode()))).encode())
    _validate_case_teacher_verification(packet,proof)
    if source.get("schema")=="gace.direct-native-review/v1":
        _check_case_source(root,source,model,read_rights,read_native_source)
    # Preserve exact original task and the whole trajectory. Store the latter
    # as serialized private evidence so the label-free projection cannot
    # accidentally expose the initial/revised answers or teacher guidance.
    candidate=packet["candidate_digest"]
    version="3."+str(int(candidate[:30],16))
    case="dq-case-"+candidate
    original={"id":case,**source["review_input"],
              "teacher_output":{"packet_json":_dump(packet),"verification_json":_dump(proof)}}
    member=(_dump(original)+"\n").encode()
    name="candidates/teacher_case.jsonl"
    descriptors={name:{"role":"training_"+source["kind"],"source_id":case,
        "sha256":sha(member),"bytes":len(member),"count":1,
        "lineage_sha256":[source["archive_sha256"],source["source_sha256"],source["review_sha256"],
                         candidate,*([packet["initial"]["result_digest"]] if "initial" in packet else []),
                         _case_teacher_answer(packet)["result_digest"],
                         _case_teacher_answer(packet)["binding"]["teacher_receipt_digest"],proof["receipt_sha256"]]}}
    bundle=build_generic(version,descriptors,{name:member})
    result=_register_raw(root,bundle,sha(bundle))
    return {"schema":"gace.kb.teacher-candidate-return/v2","status":result["status"],
            "asset_id":"original-v"+version+":"+case,"source_asset_id":source["asset_id"],
            "candidate_digest":candidate,"verification_receipt_sha256":proof["receipt_sha256"],
            "archive_sha256":result["archive_sha256"],"registration_receipt":result["registration_receipt"],
            "training_execution_authorized":False,"external_transmission_authorized":False}


def project_case_teacher_messages(packet,proof,record_kind,system):
    """Deterministic trainer projection; no grant or verifier receipt is issued."""
    source,_=_validate_case_teacher_packet(packet)
    _validate_case_teacher_verification(packet,proof)
    if not isinstance(system,str) or not system.strip():
        fail("LEARNING_CASE_TEACHER_FORMAL_BINDING")
    messages=[{"role":"system","content":system},
              {"role":"user","content":_dump(source["review_input"])}]
    if source["kind"]=="recovery":
        if record_kind!="RECOVERY":
            fail("LEARNING_CASE_TEACHER_FORMAL_BINDING")
        if packet["schema"]=="gace.dq.teacher-candidate-return/v2":
            messages.extend([{"role":"assistant","content":packet["initial"]["answer"]},
                         {"role":"user","content":_dump({"case_specific_teacher_guidance":packet["teacher_guidance"],
                           "task":"Correct the original answer using the supplied guidance. Preserve the original requirements."})}])
    elif record_kind not in ("NATURAL_DIALOGUE","CODE_PATCH"):
        fail("LEARNING_CASE_TEACHER_FORMAL_BINDING")
    messages.append({"role":"assistant","content":_case_teacher_answer(packet)["answer"]})
    return messages,[len(messages)-1]


def project_case_teacher_formal_row(stored,context,model_format):
    """Build the existing v2 row from a registered, independently passed case.

    The pinned owner supplies only model-specific formatting and purpose.
    This deterministic transformation is not an independent verdict or a
    rights grant; the existing formal owner receipt must bind its exact hash.
    """
    raw=stored["local_review_only"].get("teacher_output")
    if not isinstance(raw,dict) or set(raw)!={"packet_json","verification_json"}:
        fail("LEARNING_CASE_TEACHER_FORMAL_BINDING")
    packet=_json(raw["packet_json"].encode())
    proof=_json(raw["verification_json"].encode())
    source,model=_validate_case_teacher_packet(packet)
    _validate_case_teacher_verification(packet,proof)
    record=stored["metadata"]
    review=_project_original_review(stored,record["learning_asset_id"])
    if (context.get("source_binding")!=rights_readback_binding(record,purpose="local_learning",target_model=model)
            or context.get("review_sha256")!=review["review_sha256"]
            or review["review_input"]!=source["review_input"] or review["kind"]!=source["kind"]):
        fail("LEARNING_CASE_TEACHER_FORMAL_BINDING")
    required={"record_kind","system","purpose","base_revision","tokenizer_sha256","template_sha256"}
    if not isinstance(model_format,dict) or set(model_format)!=required:
        fail("LEARNING_CASE_TEACHER_MODEL_FORMAT_INVALID")
    if (not isinstance(model_format["base_revision"],str)
            or not re.fullmatch("[a-f0-9]{40}",model_format["base_revision"])
            or not all(_case_teacher_hash(model_format[k]) for k in ("tokenizer_sha256","template_sha256"))
            or model_format["purpose"] not in (tuple("G"+str(i) for i in range(1,8)) if model=="Qwen/Qwen3.5-4B"
                  else tuple("C"+str(i) for i in range(1,7)))+("cooperation",)):
        fail("LEARNING_CASE_TEACHER_MODEL_FORMAT_INVALID")
    messages,targets=project_case_teacher_messages(packet,proof,model_format["record_kind"],model_format["system"])
    row={"schema":"debugai.teacher-training-candidate/v2","source_asset_id":record["learning_asset_id"],
         "source_sha256":record["source_sha256"],"case_id":record["case_id"],
         "scenario_group":record["example_group_id"],"dataset_version":context["dataset_version"],
         "dataset_split":record["provenance"]["kind"],"student_model":model,
         "teacher_model":"deepseek/deepseek-v4.1-flash-1017",
         "provenance":"case_teacher_direct_verified" if packet["schema"]=="gace.dq.teacher-candidate-return/v3" else "case_teacher_verified",
         "rights_decision_ref":context["rights_decision_ref"],"verifier_digest":proof["evidence_sha256"],
         "attempt_digest":_case_teacher_answer(packet)["result_digest"],"candidate_digest":packet["candidate_digest"],
         "test_digest":proof["test_digest"],"evidence_digest":proof["evidence_sha256"],
         **{k:v for k,v in model_format.items() if k!="system"},
         "messages":messages,"assistant_targets":targets,
         "prompt_digest":sha(_dump([m for i,m in enumerate(messages) if i not in targets]).encode()),
         "output_digest":sha(_dump([messages[i] for i in targets]).encode())}
    row["example_digest"]=sha(_dump(row).encode())
    return row


def _bind_case_teacher_formal_row(stored,row):
    """A formal row for a derived case must train the exact verified revision."""
    raw=stored["local_review_only"].get("teacher_output")
    education=row.get("dataset_version","").startswith("native-education-")
    if not isinstance(raw,dict) or "packet_json" not in raw:
        if education:fail("LEARNING_CASE_TEACHER_FORMAL_BINDING")
        return
    if set(raw)!={"packet_json","verification_json"} or not all(isinstance(v,str) for v in raw.values()):
        fail("LEARNING_CASE_TEACHER_FORMAL_BINDING")
    packet=_json(raw["packet_json"].encode())
    source,model=_validate_case_teacher_packet(packet)
    if education and (source.get("schema")!="gace.direct-native-review/v1"
            or (packet.get("schema"),row.get("provenance")) not in
                (("gace.dq.teacher-candidate-return/v2","case_teacher_verified"),
                 ("gace.dq.teacher-candidate-return/v3","case_teacher_direct_verified"))):
        fail("LEARNING_CASE_TEACHER_FORMAL_BINDING")
    receipt=_json(raw["verification_json"].encode())
    _validate_case_teacher_verification(packet,receipt)
    revision=_case_teacher_answer(packet)
    messages=row.get("messages")
    if not isinstance(messages,list) or not messages or not isinstance(messages[0],dict):
        fail("LEARNING_CASE_TEACHER_FORMAL_BINDING")
    expected_messages,targets=project_case_teacher_messages(packet,receipt,row.get("record_kind"),messages[0].get("content"))
    if (messages!=expected_messages or row.get("assistant_targets")!=targets
            or row.get("teacher_model")!="deepseek/deepseek-v4.1-flash-1017"
            or row.get("student_model")!=model
            or ((row.get("provenance")=="case_teacher_direct_verified")!=(packet["schema"]=="gace.dq.teacher-candidate-return/v3"))
            or row.get("attempt_digest")!=revision["result_digest"]
            or row.get("candidate_digest")!=packet["candidate_digest"]
            or row.get("test_digest")!=receipt["test_digest"]
            or row.get("evidence_digest")!=receipt["evidence_sha256"]
            or not isinstance(messages,list) or len(messages)<3
            or any(not isinstance(m,dict) for m in messages)
            or messages[1].get("role")!="user" or not isinstance(messages[1].get("content"),str)
            or _json(messages[1]["content"].encode())!=source["review_input"]
            or messages[-1]!={"role":"assistant","content":revision["answer"]}
            or row.get("assistant_targets")!=[len(messages)-1]):
        fail("LEARNING_CASE_TEACHER_FORMAL_BINDING")


def register_teacher_candidate(root: Path, packet, *, read_rights=None, read_case_verification=None, read_native_source=None):
    """Intake one DQ synthetic, sandbox-bound candidate using the existing store.

    The authenticated Core owner supplies the original DQ bytes and its
    existing distill adapter projection. This is only candidate registration:
    no training right, independent owner attestation, selection or optimizer
    permission is issued here. Formal v2 rows still require the existing
    read_rights and read_verified_row owners.
    """
    if isinstance(packet,dict) and packet.get("schema") in ("gace.dq.teacher-candidate-return/v2","gace.dq.teacher-candidate-return/v3"):
        return register_case_teacher_candidate(root,packet,read_rights=read_rights,
                                               read_case_verification=read_case_verification,
                                               read_native_source=read_native_source)
    from learning_asset_original_intake import build_generic
    if not isinstance(packet,dict) or set(packet)!={"schema","record_json","record_sha256","row"} or packet["schema"]!="gace.dq.teacher-candidate-return/v1":
        fail("LEARNING_TEACHER_RETURN_INVALID")
    raw=packet["record_json"]
    if not isinstance(raw,str) or not 0<len(raw.encode())<=24000 or sha(raw.encode())!=packet["record_sha256"]:
        fail("LEARNING_TEACHER_RETURN_SOURCE_HASH")
    record=_json(raw.encode());row=packet["row"]
    if not isinstance(record,dict) or not isinstance(row,dict):
        fail("LEARNING_TEACHER_RETURN_INVALID")
    rid=record.get("id")
    hex64=lambda x:isinstance(x,str) and bool(re.fullmatch("[a-f0-9]{64}",x))
    if (not isinstance(rid,str) or not re.fullmatch("[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}",rid)
        or record.get("schema")!="debugai.interactive-teaching-kb-candidate/v1"
        or record.get("topic")!="javascript" or record.get("training_eligible") is not True
        or record.get("verdict")!="TEACHER_PASS" or record.get("verification")!="SANDBOX_PASS"
        or not hex64(record.get("digest"))):
        fail("LEARNING_TEACHER_RETURN_SOURCE_INVALID")
    expected={"schema":"debugai.teacher-training-candidate/v1","source_schema":record["schema"],
        "source_id":rid,"source_digest":record["digest"],"teacher_model":"deepseek/deepseek-v4.1-flash-1017",
        "student_model":"Qwen/Qwen3.5-4B","dataset_split":"sft","interactive_topic":"javascript",
        "interactive_verdict":"TEACHER_PASS","interactive_verification":"SANDBOX_PASS",
        "training_execution_allowed":False,"execution_authority":"NONE","provenance":"interactive_teaching_kb",
        "independent_check":"SANDBOX_BOUND","verification_status":"interactive_teaching_sandbox_pass"}
    if any(row.get(k)!=v for k,v in expected.items()) or row.get("training_execution_allowed") is not False:
        fail("LEARNING_TEACHER_RETURN_ROW_BINDING")
    case="itc-javascript-"+rid
    if row.get("case_id")!=case or row.get("scenario_group")!=case or row.get("scenario_family")!="interactive:javascript":
        fail("LEARNING_TEACHER_RETURN_CASE_BINDING")
    binding=record.get("evidence_binding");receipt=record.get("sandbox_evidence")
    if not isinstance(binding,dict) or not isinstance(receipt,dict):
        fail("LEARNING_TEACHER_RETURN_EVIDENCE_INVALID")
    unit=binding.get("execution_unit")
    code=record.get("student_answer",{}).get("code")
    if (not isinstance(unit,dict) or not isinstance(code,str) or not code.strip()
        or not hex64(binding.get("execution_unit_digest")) or row.get("execution_unit_digest")!=binding["execution_unit_digest"]
        or row.get("student_execution_unit")!=unit or binding.get("candidate_sha256")!=sha(code.encode())
        or unit.get("candidate_sha256")!=binding["candidate_sha256"] or receipt.get("candidate_sha256")!=binding["candidate_sha256"]
        or not hex64(binding.get("test_sha256")) or receipt.get("test_sha256")!=binding["test_sha256"]
        or unit.get("test_sha256")!=binding["test_sha256"] or receipt.get("execution_unit_digest")!=binding["execution_unit_digest"]
        or receipt.get("pass") is not True or receipt.get("code")!=0 or receipt.get("timed_out") is not False
        or receipt.get("assertion_count")!=9 or receipt.get("verified_assertion_count")!=9):
        fail("LEARNING_TEACHER_RETURN_EVIDENCE_INVALID")
    messages=row.get("messages")
    if (not isinstance(messages,list) or len(messages)!=3
        or any(not isinstance(m,dict) or set(m)!={"role","content"} or m["role"]!=role or not isinstance(m["content"],str)
               for m,role in zip(messages,("system","user","assistant")))):
        fail("LEARNING_TEACHER_RETURN_MESSAGES_INVALID")
    task=_json(messages[1]["content"].encode());answer=_json(messages[2]["content"].encode())
    if not isinstance(task,dict) or set(task)!={"task"} or not isinstance(answer,dict) or answer.get("correction")!=code:
        fail("LEARNING_TEACHER_RETURN_ANSWER_BINDING")
    task=task["task"]
    if (not isinstance(task,dict) or task.get("case_id")!=case or task.get("data_class")!="SYNTHETIC_QUALIFICATION"
        or not isinstance(task.get("instruction"),str) or not task["instruction"].strip()):
        fail("LEARNING_TEACHER_RETURN_TASK_BINDING")
    # Stable version from source identity, not mutable receipt timestamps.
    # Exact existing source + projection is retained in the original archive;
    # the practice projection exposes only the task, never teacher labels.
    version="2."+str(int(rid.replace("-","")[:30],16))
    original={"id":case,"instruction":task["instruction"],
        "context":"Fixed synthetic JavaScript development exercise.",
        "teacher_output":{"record_json":raw,"record_sha256":packet["record_sha256"],"row":row}}
    member=(_dump(original)+"\n").encode()
    name="candidates/teacher_sft.jsonl"
    descriptors={name:{"role":"training_sft","source_id":"dq-"+rid,
        "sha256":sha(member),"bytes":len(member),"count":1,
        "lineage_sha256":[packet["record_sha256"],record["digest"],binding["candidate_sha256"],binding["test_sha256"]]}}
    bundle=build_generic(version,descriptors,{name:member})
    result=_register_raw(root,bundle,sha(bundle))
    return {"schema":"gace.kb.teacher-candidate-return/v1","status":result["status"],
        "asset_id":"original-v"+version+":"+case,"source_id":rid,"source_digest":record["digest"],
        "archive_sha256":result["archive_sha256"],"registration_receipt":result["registration_receipt"],
        "training_execution_authorized":False,"external_transmission_authorized":False}


def register_original_manifest(root: Path, manifest_path: Path, expected_sha: str):
    """Register new original JSONL data via an exact manifest; no source edit."""
    from learning_asset_original_intake import GENERIC_SCHEMA, safe_jsonl_name, build_generic
    parent=_real_dir(manifest_path.parent)
    raw=_read_regular_bytes(parent/manifest_path.name,1024*1024)
    if sha(raw)!=expected_sha:fail("ORIGINAL_MANIFEST_HASH")
    spec=_json(raw)
    if not isinstance(spec,dict) or set(spec)!={"schema","version","files"} or spec["schema"]!=GENERIC_SCHEMA or not isinstance(spec["files"],dict) or not 1<=len(spec["files"])<=31:
        fail("ORIGINAL_MANIFEST_INVALID")
    members={};total=0
    for name in spec["files"]:
        parts=safe_jsonl_name(name).parts
        directory=parent
        for part in parts[:-1]:
            next_dir=_real_dir(directory/part)
            if next_dir.parent!=directory:fail("LEARNING_DATASET_SOURCE_UNSAFE")
            directory=next_dir
        data=_read_regular_bytes(directory/parts[-1],32*1024*1024)
        total+=len(data)
        if total>128*1024*1024:fail("ORIGINAL_ARCHIVE_LIMIT")
        members[name]=data
    archive=build_generic(spec["version"],spec["files"],members)
    return _register_raw(root,archive,sha(archive))


def _candidate_from_snapshot(db, asset_id, include_local_review_payload, verified_lines, verified_records):
    record=verified_records.get(asset_id)
    if record is None:
        # Only missing/excluded IDs require a lookup. Never read their payload.
        row=db.execute("SELECT a.split,d.archive_sha FROM assets a JOIN datasets d ON d.version=a.version WHERE a.asset_id=?",(asset_id,)).fetchone()
        if row is None:
            fail("LEARNING_STORE_ASSET_NOT_FOUND")
        if row[0]!="train":
            fail("LEARNING_STORE_EVALUATION_ISOLATED")
        from learning_asset_original_intake import excluded_digests
        if row[1] in excluded_digests():
            fail("LEARNING_STORE_SOURCE_EXCLUDED")
        fail("LEARNING_STORE_READBACK_MISMATCH")
    if record["split"]!="train":
        fail("LEARNING_STORE_EVALUATION_ISOLATED")
    if not include_local_review_payload:
        return record
    line = verified_lines.get(asset_id)
    if line is None or sha(line) != record["source_sha256"]:
        fail("LEARNING_STORE_ORIGIN_READBACK_MISMATCH")
    return {"metadata": record, "local_review_only": _json(line)}


def get_candidate_batch(root: Path, asset_ids, *, include_local_review_payload=False):
    """Local review only. All-or-nothing reads from one audited SQLite snapshot."""
    return _read_candidate_batch(root,asset_ids,include_local_review_payload=include_local_review_payload)


def _read_candidate_batch(root, asset_ids, *, include_local_review_payload=False, projector=None):
    """One audited snapshot for the raw local or protected projected view.

    DEV fingerprints are derived only for protected projections and never
    returned. This is not FINAL evaluation access or a grant to execute.
    """
    if not isinstance(asset_ids, (list, tuple)) or not asset_ids:
        fail("LEARNING_STORE_BATCH_IDS_INVALID")
    ids = tuple(asset_ids)
    for asset_id in ids:
        _id(asset_id)
    if len(set(ids)) != len(ids):
        fail("LEARNING_STORE_BATCH_DUPLICATE_ID")
    db = _connect(root)
    try:
        db.execute("BEGIN")
        from learning_asset_original_intake import excluded_digests
        excluded=excluded_digests()
        requested = set(ids)
        verified_lines = {}
        verified_records = {}
        def capture(record, line):
            if record["learning_asset_id"] in requested:
                verified_lines[record["learning_asset_id"]] = line
        def collect(manifest,records,digest):
            for record in records:
                if record["learning_asset_id"] in requested:
                    verified_records[record["learning_asset_id"]]=record
        fingerprints=set()
        if projector is not None:
            _audit_all(db, collect, active_only=True, on_train_row=capture,
                       on_dev_fingerprints=fingerprints.update)
        elif include_local_review_payload:
            _audit_all(db, collect, active_only=True, on_train_row=capture)
        else:
            _audit_all(db, collect, active_only=True)
        if excluded_digests()!=excluded:
            fail("LEARNING_STORE_EXCLUSION_POLICY_CHANGED")
        rows=[_candidate_from_snapshot(db, asset_id, include_local_review_payload or projector is not None, verified_lines, verified_records) for asset_id in ids]
        if projector is None:
            return rows
        output=[projector(row,aid) for row,aid in zip(rows,ids)]
        _check_dev_label_leak(output,fingerprints)
        return output
    finally:
        db.close()


def read_original_rights_evidence_batch(root, asset_ids, *, purpose, target_model, provider=None):
    """Read actual original source claims for the existing rights owner.

    No permission is inferred from a declared license, a URL, or a candidate
    provenance. This local evidence readback neither publishes labels nor
    grants execution. All rows are verified in one SQLite read transaction.
    """
    if not isinstance(asset_ids,(list,tuple)) or not asset_ids:
        fail("LEARNING_STORE_BATCH_IDS_INVALID")
    ids=tuple(asset_ids)
    for aid in ids:_id(aid)
    if len(set(ids))!=len(ids):fail("LEARNING_STORE_BATCH_DUPLICATE_ID")
    from learning_asset_original_intake import excluded_digests
    db=_connect(root)
    try:
        db.execute("BEGIN")
        exclusion=excluded_digests();requested=set(ids)
        lines={};records={};sources={}
        def capture(record,line):
            aid=record["learning_asset_id"]
            if aid in requested:lines[aid]=line
        def collect(manifest,rows,digest):
            records.update((r["learning_asset_id"],r) for r in rows if r["learning_asset_id"] in requested)
        def collect_source(evidence):
            url=evidence["claims"].get("url")
            if isinstance(url,str) and url.strip():
                sources.setdefault((evidence["dataset_version"],url),[]).append(evidence)
        _audit_all(db,collect,active_only=True,on_train_row=capture,on_source_evidence=collect_source)
        if excluded_digests()!=exclusion:fail("LEARNING_STORE_EXCLUSION_POLICY_CHANGED")
        entries=[]
        for aid in ids:
            stored=_candidate_from_snapshot(db,aid,True,lines,records)
            record=stored["metadata"];row=stored["local_review_only"]
            if record["provenance"]["origin"]!="owner_original_upload" or record["provenance"]["kind"] not in ("sft","recovery"):
                fail("LEARNING_RIGHTS_ORIGINAL_KIND_INVALID")
            binding=rights_readback_binding(record,purpose=purpose,target_model=target_model,provider=provider)
            raw_urls=row.get("source_urls")
            urls=raw_urls if isinstance(raw_urls,list) and all(isinstance(u,str) and u.strip() for u in raw_urls) else None
            matched=[];unmatched=[]
            for url in dict.fromkeys(urls or []):
                refs=sources.get((record["dataset_version"],url),[])
                if refs:matched.extend(refs)
                else:unmatched.append(url)
            matched.sort(key=lambda r:(r["member"],r["line"],r["source_line_sha256"]))
            body={"binding":binding,
                  "original_claims":{key:row[key] for key in ("license","provenance","source_urls","verification_status") if key in row},
                  "source_references":matched,"unmatched_source_urls":unmatched,
                  "source_urls_valid":urls is not None,
                  "source_claims_complete":all(key in row and row[key] not in (None,"") for key in ("license","provenance")) and urls is not None and not unmatched,
                  "owner_authenticated":False,"rights_verified":False,
                  "execution_authorized":False}
            entries.append({**body,"evidence_sha256":sha(_dump(body).encode())})
        body={"schema":"gace.kb.original-rights-evidence.v1","purpose":purpose,
              "target_model":target_model,"provider":provider,"entries":entries,
              "exclusion_policy_sha256":sha(_dump(sorted(exclusion)).encode()),
              "owner_readback_connected":False,"execution_authorized":False}
        return {**body,"evidence_batch_sha256":sha(_dump(body).encode())}
    finally:
        db.close()


def _formal_consumption_table(db):
    db.execute("CREATE TABLE IF NOT EXISTS formal_training_consumptions("
               "version TEXT PRIMARY KEY REFERENCES formal_training_snapshots(version), "
               "model TEXT NOT NULL, run_id TEXT NOT NULL, dispatch_request_id TEXT UNIQUE NOT NULL, "
               "consumption_digest TEXT UNIQUE NOT NULL, metadata TEXT NOT NULL, UNIQUE(model,run_id))")


def _validate_formal_consumption(snapshot, value):
    """Validate owner readback against the immutable KB snapshot, never issue it."""
    hex64=lambda v:isinstance(v,str) and re.fullmatch(r"[a-f0-9]{64}",v) is not None
    fields={"schema","stage","binding","owner_binding","trained_receipt_digest",
            "trained_receipt_sha256","rights_receipt_sha256","consumption_digest"}
    if not isinstance(value,dict) or set(value)!=fields or value["schema"]!="gace.ai-core.training-consumption/v1" or value["stage"]!="TRAINED":
        fail("LEARNING_FORMAL_CONSUMPTION_INVALID")
    if not all(hex64(value[k]) for k in ("trained_receipt_digest","trained_receipt_sha256","rights_receipt_sha256","consumption_digest")):
        fail("LEARNING_FORMAL_CONSUMPTION_INVALID")
    if sha(_dump({k:v for k,v in value.items() if k!="consumption_digest"}).encode())!=value["consumption_digest"]:
        fail("LEARNING_FORMAL_CONSUMPTION_HASH")
    binding=value["binding"];owner=value["owner_binding"]
    if not isinstance(binding,dict) or set(binding)!={"run_id","model","checkpoint_revision","dataset_version","manifest_sha256","artifact_sha256"}:
        fail("LEARNING_FORMAL_CONSUMPTION_BINDING")
    if not isinstance(owner,dict) or set(owner)!={"run_id","writer_id","generation","binding_sha256","dispatch_request_id","dispatch_packet_digest","dataset_digest","holdout_digest","checkpoint_manifest_sha256"}:
        fail("LEARNING_FORMAL_CONSUMPTION_BINDING")
    for k in ("run_id","writer_id","dispatch_request_id"):_id(owner[k])
    if (binding["run_id"]!=owner["run_id"] or binding["model"]!=snapshot["target_model"]
            or binding["dataset_version"]!=snapshot["dataset_version"]
            or owner["dataset_digest"]!=snapshot["dataset_digest"]
            or ("dev_holdout_digest" in snapshot and owner["holdout_digest"]!=snapshot["dev_holdout_digest"])
            or value["rights_receipt_sha256"]!=snapshot["rights_receipt_sha256"]
            or not isinstance(binding["checkpoint_revision"],str) or not binding["checkpoint_revision"]
            or type(owner["generation"]) is not int or owner["generation"]<=0
            or not all(hex64(binding[k]) for k in ("manifest_sha256","artifact_sha256"))
            or not all(hex64(owner[k]) for k in ("binding_sha256","dispatch_packet_digest","dataset_digest","holdout_digest","checkpoint_manifest_sha256"))):
        fail("LEARNING_FORMAL_CONSUMPTION_BINDING")


def _formal_snapshot(db, version):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='formal_training_snapshots'").fetchone():
        fail("LEARNING_FORMAL_SNAPSHOT_MISSING")
    row=db.execute("SELECT snapshot_sha,metadata FROM formal_training_snapshots WHERE version=?",(version,)).fetchone()
    if row is None:fail("LEARNING_FORMAL_SNAPSHOT_MISSING")
    if sha(row[1].encode())!=row[0]:fail("LEARNING_FORMAL_SNAPSHOT_HASH")
    value=_json(row[1].encode())
    if not isinstance(value,dict) or value.get("dataset_version")!=version:
        fail("LEARNING_FORMAL_SNAPSHOT_CONFLICT")
    return value


def _assert_batch_not_previously_consumed(db, snapshot, *, exclude_same_version=False, verified_records=None):
    """Reject replay under another dataset version using stable batch identity.

    Legacy snapshots lack the logical digest; identical selected assets then
    require owner reconciliation rather than assuming a renamed batch is new.
    Distinct batches and model targets remain independent.
    """
    replay=snapshot.get("full_replay")
    permitted=set()
    current_ids=set(snapshot.get("asset_ids",[]))
    if replay is not None:
        if (not isinstance(replay,dict) or set(replay)!={"dataset_version","consumption_digest"}
            or not isinstance(replay["consumption_digest"],str)
            or not re.fullmatch(r"[a-f0-9]{64}",replay["consumption_digest"])
            or replay["dataset_version"]==snapshot["dataset_version"]):
            fail("LEARNING_FORMAL_REPLAY_BINDING")
        _id(replay["dataset_version"])
        parent=_formal_snapshot(db,replay["dataset_version"])
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='formal_training_consumptions'").fetchone():
            fail("LEARNING_FORMAL_REPLAY_PARENT_NOT_CONSUMED")
        prior=db.execute("SELECT consumption_digest,metadata FROM formal_training_consumptions WHERE version=?",
                         (replay["dataset_version"],)).fetchone()
        if prior is None or prior[0]!=replay["consumption_digest"]:
            fail("LEARNING_FORMAL_REPLAY_PARENT_NOT_CONSUMED")
        receipt=_json(prior[1].encode())
        _validate_formal_consumption(parent,receipt)
        permitted=set(parent.get("asset_ids",[]))
        if (receipt["consumption_digest"]!=prior[0] or parent["target_model"]!=snapshot["target_model"]
            or parent.get("dev_holdout_digest")!=snapshot.get("dev_holdout_digest")
            or not permitted or not permitted<current_ids):
            fail("LEARNING_FORMAL_REPLAY_BINDING")
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='formal_training_consumptions'").fetchone():
        return permitted
    logical=snapshot.get("logical_batch_digest")
    for (version,) in db.execute("SELECT version FROM formal_training_consumptions WHERE model=?",(snapshot["target_model"],)):
        if version==snapshot["dataset_version"]:
            if exclude_same_version:continue
            fail("LEARNING_FORMAL_BATCH_ALREADY_CONSUMED")
        previous=_formal_snapshot(db,version)
        prior_logical=previous.get("logical_batch_digest")
        if logical is not None and prior_logical is not None:
            if logical==prior_logical:
                fail("LEARNING_FORMAL_BATCH_ALREADY_CONSUMED")
        elif previous.get("asset_ids") and snapshot.get("asset_ids") and sorted(previous["asset_ids"])==sorted(snapshot["asset_ids"]):
            fail("LEARNING_FORMAL_LEGACY_BATCH_RECONCILIATION_REQUIRED")
        # A different batch digest must not allow an already consumed asset
        # to be silently mixed into the next incremental batch. Repeated
        # epochs and same-run recovery belong to the original Core job.
        previous_ids=previous.get("asset_ids",[])
        current_ids=snapshot.get("asset_ids",[])
        if (set(previous_ids)&set(current_ids))-permitted:
            fail("LEARNING_FORMAL_CONSUMED_ASSET_OVERLAP")
        previous_stable=previous.get("stable_asset_identities",[])
        current_stable=snapshot.get("stable_asset_identities",[])
        # The only deliberately repeated examples are exact IDs from the
        # verified parent. Any extra alias is still a duplicate.
        allowed_stable=set()
        if permitted:
            if verified_records is not None:
                allowed_stable={stable_asset_identity(verified_records[aid])
                                for aid in permitted if aid in verified_records}
            else:
                allowed_stable=set(snapshot.get("full_replay_stable_identities",[]))
        if (set(previous_stable)&set(current_stable))-allowed_stable:
            fail("LEARNING_FORMAL_CONSUMED_ASSET_OVERLAP")
        # Old snapshots never gain new metadata retrospectively. Resolve
        # their original IDs from the same already-audited active record
        # set when preparing a new batch. Historical exclusions remain out
        # of the normal candidate set.
        if verified_records is not None and current_stable and not previous_stable:
            prior_stable={stable_asset_identity(verified_records[aid])
                          for aid in previous_ids if aid in verified_records}
            if (prior_stable&set(current_stable))-allowed_stable:
                fail("LEARNING_FORMAL_CONSUMED_ASSET_OVERLAP")
    return permitted


def _teacher_replay_retained(rows,permitted):
    # The parent IDs are obtained only by the existing consumed-snapshot
    # validator, not by a caller or a row's own provenance label.
    def taught(row):
        return ((row.get("teacher_model")=="deepseek/deepseek-v4.1-flash-1017"
                and row.get("provenance")!="local_independently_verified")
                or (row.get("provenance")=="public_teacher_original_verified"
                    and row.get("record_kind")=="NATIVE_TEACHER_PAIR"
                    and isinstance(row.get("teacher_model"),str)
                    and re.search(r"(?:^|[/._-])deepseek(?:$|[/._-])",row["teacher_model"],re.I) is not None))
    new=[row for row in rows if row["source_asset_id"] not in permitted]
    if not new or not all(taught(row) for row in new):
        fail("LEARNING_FORMAL_TEACHER_ONLY_REQUIRED")
    return sorted(permitted)


def record_formal_training_consumption(root: Path, *, dataset_version, read_core_consumption):
    """Record the actual Core TRAINED result once; no training or adoption effect.

    The installed, authenticated Core owner readback must supply the receipt;
    there is no caller JSON/CLI receipt ingestion or self-issued PASS.
    """
    _id(dataset_version)
    if not callable(read_core_consumption):fail("LEARNING_FORMAL_CONSUMPTION_OWNER_REQUIRED")
    _db_path(root,False)
    with closing(_connect(root)) as db:
        snapshot=_formal_snapshot(db,dataset_version)
    value=read_core_consumption(dataset_version,snapshot["dataset_digest"])
    _validate_formal_consumption(snapshot,value)
    raw=_dump(value)
    db=_connect(root,create=True)
    try:
        db.execute("BEGIN IMMEDIATE")
        if _formal_snapshot(db,dataset_version)!=snapshot:fail("LEARNING_FORMAL_SNAPSHOT_CONFLICT")
        _formal_consumption_table(db)
        old=db.execute("SELECT consumption_digest,metadata FROM formal_training_consumptions WHERE version=?",(dataset_version,)).fetchone()
        expected=(value["consumption_digest"],raw)
        if old is not None:
            if old!=expected:fail("LEARNING_FORMAL_CONSUMPTION_CONFLICT")
        else:
            _assert_batch_not_previously_consumed(db,snapshot,exclude_same_version=True)
            try:
                db.execute("INSERT INTO formal_training_consumptions(version,model,run_id,dispatch_request_id,consumption_digest,metadata) VALUES(?,?,?,?,?,?)",
                           (dataset_version,value["binding"]["model"],value["binding"]["run_id"],
                            value["owner_binding"]["dispatch_request_id"],*expected))
            except sqlite3.IntegrityError as exc:
                raise LearningAssetContractError("LEARNING_FORMAL_CONSUMPTION_REPLAY") from exc
        db.commit()
        return _json(raw.encode())
    finally:
        db.close()



def record_bound_core_consumption(root: Path, *, binding, read_owner_consumption):
    """Bind the private Core OwnerClient.read_consumption contract to KB storage.

    The caller composes the authenticated owner client. The binding identifies
    the requested result; it is not a receipt or an authorization to train.
    No connection to an untrusted URL or caller-supplied receipt is accepted.
    """
    fields={"run_id","model","checkpoint_revision","dataset_version","manifest_sha256","artifact_sha256"}
    if not isinstance(binding,dict) or set(binding)!=fields:
        fail("LEARNING_FORMAL_CONSUMPTION_BINDING")
    if not callable(read_owner_consumption):
        fail("LEARNING_FORMAL_CONSUMPTION_OWNER_REQUIRED")
    expected=_json(_dump(binding).encode())
    _id(expected["run_id"]);_id(expected["dataset_version"])
    for key in ("manifest_sha256","artifact_sha256"):
        if not isinstance(expected[key],str) or not re.fullmatch(r"[a-f0-9]{64}",expected[key]):
            fail("LEARNING_FORMAL_CONSUMPTION_BINDING")
    if expected["model"] not in ("Qwen/Qwen3.5-4B","Qwen/Qwen2.5-Coder-7B-Instruct") or not isinstance(expected["checkpoint_revision"],str) or not expected["checkpoint_revision"]:
        fail("LEARNING_FORMAL_CONSUMPTION_BINDING")
    def read_bound(version,digest):
        if version!=expected["dataset_version"]:
            fail("LEARNING_FORMAL_CONSUMPTION_BINDING")
        value=read_owner_consumption(_json(_dump(expected).encode()))
        if not isinstance(value,dict) or value.get("binding")!=expected or not isinstance(value.get("owner_binding"),dict) or value["owner_binding"].get("dataset_digest")!=digest:
            fail("LEARNING_FORMAL_CONSUMPTION_BINDING")
        return value
    return record_formal_training_consumption(root,dataset_version=expected["dataset_version"],read_core_consumption=read_bound)


def read_formal_training_consumption(root: Path, dataset_version):
    _id(dataset_version)
    db=_connect(root)
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='formal_training_consumptions'").fetchone():return None
        row=db.execute("SELECT consumption_digest,metadata FROM formal_training_consumptions WHERE version=?",(dataset_version,)).fetchone()
        if row is None:return None
        value=_json(row[1].encode())
        _validate_formal_consumption(_formal_snapshot(db,dataset_version),value)
        if value["consumption_digest"]!=row[0]:fail("LEARNING_FORMAL_CONSUMPTION_HASH")
        return value
    finally:
        db.close()


def read_bound_core_consumption_ack(root: Path, *, binding):
    """Owner-only acknowledgement derived from the existing committed DB row."""
    if not isinstance(binding,dict) or set(binding)!={"run_id","model","checkpoint_revision","dataset_version","manifest_sha256","artifact_sha256"}:
        fail("LEARNING_FORMAL_CONSUMPTION_BINDING")
    value=read_formal_training_consumption(root,binding["dataset_version"])
    if value is None:return None
    if value["binding"]!=binding:fail("LEARNING_FORMAL_CONSUMPTION_BINDING")
    return {"schema":"gace.kb.training-consumption-ack/v1",
            "binding":value["binding"],"consumption_digest":value["consumption_digest"]}


def read_next_formal_replay(root: Path, *, target_model, parent_version, parent_consumption_digest,
                            read_queue, read_selection):
    """Resolve one successor from the existing owner's pre-reviewed version queue.

    Read-only: no grant, verification proof, dataset snapshot or dispatch is
    issued here. The normal prepare/batch path revalidates each approved row.
    A queue is provisioned once by the owner, not rewritten by every run.
    """
    _id(parent_version)
    if target_model not in ("Qwen/Qwen3.5-4B","Qwen/Qwen2.5-Coder-7B-Instruct"):
        fail("LEARNING_FORMAL_TARGET_MODEL_INVALID")
    if not isinstance(parent_consumption_digest,str) or not re.fullmatch(r"[a-f0-9]{64}",parent_consumption_digest):
        fail("LEARNING_FORMAL_REPLAY_BINDING")
    if not callable(read_queue) or not callable(read_selection):
        fail("LEARNING_FORMAL_OWNER_NOT_CONNECTED")
    queue=_json(_dump(read_queue(target_model)).encode())
    if not isinstance(queue,list) or not queue or len(queue)>128:
        fail("LEARNING_FORMAL_REPLAY_QUEUE_INVALID")
    versions=[]
    for entry in queue:
        if (not isinstance(entry,dict) or set(entry)!={"dataset_version","dev_holdout_digest"}
                or not isinstance(entry["dev_holdout_digest"],str)
                or not re.fullmatch(r"[a-f0-9]{64}",entry["dev_holdout_digest"])):
            fail("LEARNING_FORMAL_REPLAY_QUEUE_INVALID")
        versions.append(_id(entry["dataset_version"]))
    if len(versions)!=len(set(versions)) or parent_version not in versions:
        fail("LEARNING_FORMAL_REPLAY_QUEUE_INVALID")
    with closing(_connect(root)) as db:
        db.execute("BEGIN")
        parent=_formal_snapshot(db,parent_version)
        if parent["target_model"]!=target_model or parent.get("dev_holdout_digest")!=queue[versions.index(parent_version)]["dev_holdout_digest"]:
            fail("LEARNING_FORMAL_REPLAY_BINDING")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='formal_training_consumptions'").fetchone():
            fail("LEARNING_FORMAL_REPLAY_PARENT_NOT_CONSUMED")
        row=db.execute("SELECT consumption_digest,metadata FROM formal_training_consumptions WHERE version=?",(parent_version,)).fetchone()
        if row is None or row[0]!=parent_consumption_digest:
            fail("LEARNING_FORMAL_REPLAY_PARENT_NOT_CONSUMED")
        receipt=_json(row[1].encode())
        _validate_formal_consumption(parent,receipt)
        if receipt["consumption_digest"]!=row[0]:
            fail("LEARNING_FORMAL_CONSUMPTION_HASH")
        # A later consumed or unrelated outstanding batch is not a reason to
        # silently rewind the queue or create another concurrent successor.
        for (version,) in db.execute("SELECT version FROM formal_training_consumptions WHERE model=?",(target_model,)):
            if version in versions[versions.index(parent_version)+1:]:
                fail("LEARNING_FORMAL_REPLAY_PARENT_STALE")
        index=versions.index(parent_version)+1
        if index==len(queue):
            if _json(_dump(read_queue(target_model)).encode())!=queue:
                fail("LEARNING_FORMAL_REPLAY_QUEUE_CHANGED")
            return None
        entry=queue[index]
        version=entry["dataset_version"]
        request={"dataset_version":version,"target_model":target_model,"dev_holdout_digest":entry["dev_holdout_digest"]}
        selection=_json(_dump(read_selection(request)).encode())
        fields={"dataset_version","asset_ids","target_model","evaluation_snapshot_sha256","policy_revision","full_replay"}
        if (not isinstance(selection,dict) or set(selection)!=fields
                or selection["dataset_version"]!=version or selection["target_model"]!=target_model
                or selection["full_replay"]!={"dataset_version":parent_version,"consumption_digest":parent_consumption_digest}
                or entry["dev_holdout_digest"]!=parent.get("dev_holdout_digest")
                or not isinstance(selection["asset_ids"],list)):
            fail("LEARNING_FORMAL_REPLAY_BINDING")
        for aid in selection["asset_ids"]:_id(aid)
        if len(set(selection["asset_ids"]))!=len(selection["asset_ids"]):
            fail("LEARNING_STORE_BATCH_DUPLICATE_ID")
        if not set(parent["asset_ids"])<set(selection["asset_ids"]):
            fail("LEARNING_FORMAL_REPLAY_BINDING")
        _id(selection["policy_revision"])
        if not isinstance(selection["evaluation_snapshot_sha256"],str) or not re.fullmatch(r"[a-f0-9]{64}",selection["evaluation_snapshot_sha256"]):
            fail("LEARNING_FORMAL_EVALUATION_SNAPSHOT_INVALID")
        # Existing prepared snapshot must agree, never replace it.
        for (other,) in db.execute("SELECT version FROM formal_training_snapshots WHERE version NOT IN (SELECT version FROM formal_training_consumptions)"):
            old=_formal_snapshot(db,other)
            if old["target_model"]!=target_model:continue
            if other!=version:
                fail("LEARNING_FORMAL_REPLAY_OUTSTANDING_BATCH")
            if any(old.get(k)!=value for k,value in selection.items()) or old.get("dev_holdout_digest")!=entry["dev_holdout_digest"]:
                fail("LEARNING_FORMAL_SNAPSHOT_CONFLICT")
        if (_json(_dump(read_queue(target_model)).encode())!=queue
                or _json(_dump(read_selection(request)).encode())!=selection):
            fail("LEARNING_FORMAL_REPLAY_QUEUE_CHANGED")
        return {**request,"parent_version":parent_version,"parent_consumption_digest":parent_consumption_digest}


def _read_rights_bound_practice(root,ids,target_model,read_rights,identities=None,*,allow_partial=False,original_exercises_only=False):
    import time
    from learning_asset_contract import validate_rights_readback_shape
    checked=[]
    observed=[]
    def project(stored,aid):
        record=stored["metadata"]
        identity=stable_asset_identity(record)
        if identities is not None and identity not in identities:
            fail("LEARNING_PRACTICE_SOURCE_CHANGED")
        observed.append(identity)
        if original_exercises_only:
            # A returned teacher trajectory is already a training candidate,
            # not another original exercise. Keep it in formal replay, but
            # do not turn it into a new paid teaching case.
            trajectory=stored.get("local_review_only",{}).get("teacher_output")
            if isinstance(trajectory,dict) and set(trajectory)=={"packet_json","verification_json"}:
                packet=_json(trajectory["packet_json"].encode())
                proof=_json(trajectory["verification_json"].encode())
                _validate_case_teacher_packet(packet)
                _validate_case_teacher_verification(packet,proof)
                return None
        review=_project_original_review(stored,aid)
        binding=rights_readback_binding(record,purpose="local_learning",target_model=target_model)
        try:
            decision=_json(_dump(read_rights(binding)).encode())
            validate_rights_readback_shape(record,decision,purpose="local_learning",target_model=target_model,now=int(time.time()))
        except KeyError as exc:
            if allow_partial and exc.args==(aid,):return None
            raise
        except LearningAssetContractError as exc:
            # Only an unavailable or denied individual permission may be
            # excluded. A malformed/binding-mismatched receipt, broken owner,
            # integrity or identity failure still fails the entire read.
            if allow_partial and str(exc) in ("LEARNING_RIGHTS_RECEIPT_DENIED",
                                             "LEARNING_RIGHTS_RECEIPT_EXPIRED_OR_INVALID"):
                return None
            raise
        checked.append((record,identity,decision,review))
        return review
    _read_candidate_batch(root,ids,projector=project)
    if len(set(observed))!=len(observed) or (identities is not None and sorted(observed)!=sorted(identities)):
        fail("LEARNING_PRACTICE_SOURCE_CHANGED")
    reviews=[]; confirmed=[]
    for record,_,decision,review in checked:
        try:
            current=_json(_dump(read_rights(decision["binding"])).encode())
            validate_rights_readback_shape(record,current,purpose="local_learning",target_model=target_model,now=int(time.time()))
        except KeyError as exc:
            if allow_partial and exc.args==(record["learning_asset_id"],):continue
            raise
        except LearningAssetContractError as exc:
            if allow_partial and str(exc) in ("LEARNING_RIGHTS_RECEIPT_DENIED",
                                             "LEARNING_RIGHTS_RECEIPT_EXPIRED_OR_INVALID"):
                continue
            raise
        if current!=decision:
            fail("LEARNING_PRACTICE_RIGHTS_CHANGED")
        reviews.append(review);confirmed.append(decision)
    if not reviews:fail("LEARNING_PRACTICE_NO_AUTHORIZED_CASES")
    return reviews,sha(_dump(confirmed).encode())


def read_consumed_student_practice(root: Path, *, target_model, dataset_version, consumption_digest, read_rights, allow_partial=False):
    """Label-free practice on already admitted KB material, not a trainer replay.

    The completed consumption and existing private rights owner bind the
    original assets. No labels, evaluation rows, new grants or writes leave
    this read-only operation. This cannot admit a new training version.
    """
    import time
    from learning_asset_contract import validate_rights_readback_shape
    _id(dataset_version)
    if target_model not in ("Qwen/Qwen3.5-4B","Qwen/Qwen2.5-Coder-7B-Instruct") or not callable(read_rights):
        fail("LEARNING_PRACTICE_OWNER_REQUIRED")
    receipt=read_formal_training_consumption(root,dataset_version)
    if receipt is None or receipt["consumption_digest"]!=consumption_digest or receipt["binding"]["model"]!=target_model:
        fail("LEARNING_PRACTICE_CONSUMPTION_MISMATCH")
    with closing(_connect(root)) as db:
        snapshot=_formal_snapshot(db,dataset_version)
    ids=snapshot.get("asset_ids")
    identities=snapshot.get("stable_asset_identities")
    if (snapshot.get("target_model")!=target_model or not isinstance(ids,list) or not ids
            or not isinstance(identities,list) or len(identities)!=len(ids)):
        fail("LEARNING_PRACTICE_SNAPSHOT_BINDING")
    reviews,rights_digest=_read_rights_bound_practice(root,ids,target_model,read_rights,identities,allow_partial=allow_partial)
    with closing(_connect(root)) as db:
        if _formal_snapshot(db,dataset_version)!=snapshot:
            fail("LEARNING_PRACTICE_SNAPSHOT_CHANGED")
    if read_formal_training_consumption(root,dataset_version)!=receipt:
        fail("LEARNING_PRACTICE_CONSUMPTION_MISMATCH")
    body={"schema":"gace.kb.student-practice/v1","dataset_version":dataset_version,
          "target_model":target_model,"consumption_digest":consumption_digest,
          "dataset_digest":snapshot["dataset_digest"],"data_class":"LOCAL_ONLY",
          "training_execution_authorized":False,"external_transmission_authorized":False,
          "exercises":reviews,"rights_receipt_sha256":rights_digest}
    return {**body,"practice_digest":sha(_dump(body).encode())}


def read_selected_student_practice(root: Path, *, target_model, dataset_version, dev_holdout_digest,
                                   read_selection, read_rights, allow_partial=False):
    """Teacher-free local practice before a selected version is consumed.

    Only the existing owner's selection and current rights can supply original
    label-free inputs. Never creates a snapshot, trains, or grants transmission.
    """
    _id(dataset_version)
    if (target_model not in ("Qwen/Qwen3.5-4B","Qwen/Qwen2.5-Coder-7B-Instruct")
            or not isinstance(dev_holdout_digest,str) or not re.fullmatch(r"[a-f0-9]{64}",dev_holdout_digest)
            or not callable(read_selection) or not callable(read_rights)):
        fail("LEARNING_PRACTICE_OWNER_REQUIRED")
    request={"dataset_version":dataset_version,"target_model":target_model,"dev_holdout_digest":dev_holdout_digest}
    selection=_json(_dump(read_selection(request)).encode())
    fields={"dataset_version","target_model","asset_ids","evaluation_snapshot_sha256","policy_revision"}
    if (not isinstance(selection,dict) or set(selection) not in (fields,fields|{"full_replay"})
            or selection["dataset_version"]!=dataset_version or selection["target_model"]!=target_model
            or not isinstance(selection["asset_ids"],list) or not selection["asset_ids"]
            or not isinstance(selection["evaluation_snapshot_sha256"],str)
            or not re.fullmatch(r"[a-f0-9]{64}",selection["evaluation_snapshot_sha256"])):
        fail("LEARNING_PRACTICE_SELECTION_MISMATCH")
    _id(selection["policy_revision"])
    ids=[_id(aid) for aid in selection["asset_ids"]]
    if len(ids)!=len(set(ids)):fail("LEARNING_STORE_BATCH_DUPLICATE_ID")
    def new_ids():
        if read_formal_training_consumption(root,dataset_version) is not None:
            fail("LEARNING_PRACTICE_ALREADY_CONSUMED")
        parent=selection.get("full_replay")
        if parent is None:return ids
        if (not isinstance(parent,dict) or set(parent)!={"dataset_version","consumption_digest"}
                or parent["dataset_version"]==dataset_version):
            fail("LEARNING_PRACTICE_SELECTION_MISMATCH")
        receipt=read_formal_training_consumption(root,parent["dataset_version"])
        if (receipt is None or receipt["consumption_digest"]!=parent["consumption_digest"]
                or receipt["binding"]["model"]!=target_model):
            fail("LEARNING_PRACTICE_CONSUMPTION_MISMATCH")
        with closing(_connect(root)) as db:
            old=_formal_snapshot(db,parent["dataset_version"])
        if old["target_model"]!=target_model or not set(old["asset_ids"])<set(ids):
            fail("LEARNING_PRACTICE_SELECTION_MISMATCH")
        return [aid for aid in ids if aid not in old["asset_ids"]]
    selected_ids=new_ids()
    reviews,rights_digest=_read_rights_bound_practice(root,selected_ids,target_model,read_rights,
        allow_partial=allow_partial,original_exercises_only=allow_partial)
    if _json(_dump(read_selection(request)).encode())!=selection or new_ids()!=selected_ids:
        fail("LEARNING_PRACTICE_SELECTION_CHANGED")
    body={"schema":"gace.kb.student-practice/v2","scope":"PRE_TRAINING_SELECTED","dataset_version":dataset_version,
          "target_model":target_model,"selection_digest":sha(_dump({"request":request,"selection":selection}).encode()),
          "data_class":"LOCAL_ONLY","training_execution_authorized":False,"external_transmission_authorized":False,
          "exercises":reviews,"rights_receipt_sha256":rights_digest}
    return {**body,"practice_digest":sha(_dump(body).encode())}


def read_teacher_case_input(root: Path, *, target_model, asset_id, review_sha256, read_rights):
    """Read the exact label-free task through the existing private rights owner.

    A local practice right is not an external transmission right. This reader
    cannot grant paid execution, classify data as synthetic, or authorize any
    student answer for disclosure. The paid owner must separately authorize
    the complete request; the KB supplies only the bound source input.
    """
    import time
    from learning_asset_contract import validate_rights_readback_shape
    _id(asset_id)
    if (target_model not in ("Qwen/Qwen3.5-4B","Qwen/Qwen2.5-Coder-7B-Instruct")
            or not isinstance(review_sha256,str) or not re.fullmatch(r"[a-f0-9]{64}",review_sha256)
            or not callable(read_rights)):
        fail("LEARNING_TEACHER_INPUT_BINDING_INVALID")
    provider="deepseek/deepseek-v4.1-flash-1017"
    def read_grant(binding):
        try:
            return _json(_dump(read_rights(binding)).encode())
        except KeyError as exc:
            if exc.args==(binding["asset_id"],):
                fail("LEARNING_TEACHER_TRANSMISSION_RIGHT_NOT_FOUND")
            fail("LEARNING_TEACHER_TRANSMISSION_OWNER_ERROR")
    def project(stored,aid):
        record=stored["metadata"]
        review=_project_original_review(stored,aid)
        if review["review_sha256"]!=review_sha256:
            fail("LEARNING_TEACHER_INPUT_SOURCE_CHANGED")
        binding=rights_readback_binding(record,purpose="external_teacher_transmission",
                                        target_model=target_model,provider=provider)
        grant=read_grant(binding)
        validate_rights_readback_shape(record,grant,purpose="external_teacher_transmission",
                                      target_model=target_model,provider=provider,now=int(time.time()))
        # Keep the learner's practice view label-free. The authenticated
        # teacher-side input alone may include the exact original answer.
        from learning_asset_public_intake import read_native_registered_pairs, NATIVE_PAIR_PROVENANCE
        reference=None
        pointer=stored["local_review_only"]
        if pointer.get("provenance")==NATIVE_PAIR_PROVENANCE:
            native=read_native_registered_pairs(root,{aid:pointer})[aid]
            reference={"source":native["source_locator"],
                       "teacher_model":native["payload"]["teacher_model"],
                       "answer":native["payload"]["messages"][1]["content"]}
            reference["reference_sha256"]=sha(_dump(reference).encode())
        return record,review,grant,reference
    record,review,grant,reference=_read_candidate_batch(root,[asset_id],projector=project)[0]
    current=read_grant(grant["binding"])
    if current!=grant:
        fail("LEARNING_TEACHER_INPUT_RIGHT_CHANGED")
    validate_rights_readback_shape(record,current,purpose="external_teacher_transmission",
                                  target_model=target_model,provider=provider,now=int(time.time()))
    body={"schema":"gace.kb.teacher-case-input/v1","source":review,"source_rights_receipt":grant,
          "provider":provider,"target_model":target_model,
          "paid_execution_authorized":False,"training_execution_authorized":False}
    if reference is not None:body["teacher_reference"]=reference
    return {**body,"input_digest":sha(_dump(body).encode())}


def pinned_local_jev_source(source,model):
    from learning_asset_public_intake import SARGEDEV_REPO,SARGEDEV_REVISION,SARGEDEV_TRAIN_SHA256
    return (isinstance(source,dict) and model=="Qwen/Qwen3.5-4B"
            and {k:source.get(k) for k in ("repo","revision","file","file_sha256")}==
                {"repo":SARGEDEV_REPO,"revision":SARGEDEV_REVISION,
                 "file":"train.jsonl","file_sha256":SARGEDEV_TRAIN_SHA256})


def direct_source_right(root,source,model,purpose,read_rights):
    import time
    binding={"schema":"gace.native-source-rights-binding/v1","source":
             {k:source[k] for k in ("repo","revision","file","file_sha256")},
             "target_model":model,"purpose":purpose}
    if purpose=="external_teacher_transmission":
        binding["provider"]="deepseek/deepseek-v4.1-flash-1017"
    elif purpose!="local_learning":fail("LEARNING_DIRECT_SOURCE_RIGHT_DENIED")
    # Master explicitly authorized local use of the already collected public
    # assets. For this exact publisher-pinned Apache-2.0 train source, the
    # verified license is the evidence: do not require a second internal grant.
    # This is not an owner receipt and does not authorize external transmission,
    # other files/revisions/models, or deployment. The reader verifies the
    # actual file digest before supplying any rows.
    if purpose=="local_learning" and pinned_local_jev_source(source,model):
        return {"schema":"gace.public-license-evidence/v1","binding":binding,
                "license":"Apache-2.0",
                "source_url":"https://huggingface.co/datasets/"+binding["source"]["repo"]+"/tree/"+binding["source"]["revision"],
                "evidence_ref":"https://github.com/G-ACE-inc/server-core/issues/380#issuecomment-7407251634"}
    try:
        raw_grant=read_rights(binding)
    except KeyError as exc:
        # A source absent from the existing owner's registry is not a grant.
        # Return the same fail-closed contract denial as an invalid receipt.
        raise LearningAssetContractError("LEARNING_DIRECT_SOURCE_RIGHT_DENIED") from exc
    grant=_json(_dump(raw_grant).encode())
    def validate(value):
        fields={"schema","binding","receipt_id","owner_id","evidence_sha256","issued_at","expires_at","revocation_state","decision"}
        if (not isinstance(value,dict) or set(value)!=fields or value["schema"]!="gace.rights-confirmation.v1"
                or value["binding"]!=binding or value["decision"]!="allowed" or value["revocation_state"]!="not_revoked"
                or type(value["issued_at"]) is not int or type(value["expires_at"]) is not int
                or not 0<value["issued_at"]<=int(time.time())<value["expires_at"]
                or not isinstance(value["evidence_sha256"],str) or not re.fullmatch(r"[a-f0-9]{64}",value["evidence_sha256"])):
            fail("LEARNING_DIRECT_SOURCE_RIGHT_DENIED")
        _id(value["receipt_id"]);_id(value["owner_id"])
        if value["owner_id"] in ("self","anonymous","teacher_model"):fail("LEARNING_DIRECT_SOURCE_RIGHT_DENIED")
    validate(grant)
    return grant


def direct_original_review(row):
    source=row["source_locator"];case="native-"+sha(_dump(source).encode())
    instruction=_dump(row["messages"][:row["completion_start"]]) if "completion_start" in row else row["messages"][0]["content"]
    body={"schema":"gace.direct-native-review/v1","asset_id":case,"case_id":case,
          "dataset_version":row["dataset_version"],"source_sha256":source["source_row_sha256"],
          "archive_sha256":source["file_sha256"],
          "example_group_id":"prompt:"+sha(_dump(instruction).encode()),
          "kind":"sft","review_input":{"instruction":instruction,"context":""},
          "authority":"DIRECT_ORIGINAL_READ_ONLY","execution_authorized":False}
    return {**body,"review_sha256":sha(_dump(body).encode())}


def read_direct_teacher_case_input(root,model,version,case_id,review_digest,dev_digest,*,read_selection,read_rights):
    from learning_asset_public_intake import read_direct_native_training_range
    if not version.startswith("direct-native-"):fail("LEARNING_DIRECT_SOURCE_BINDING_INVALID")
    request={"dataset_version":version,"target_model":model,"dev_holdout_digest":dev_digest}
    selection=_json(_dump(read_selection(request)).encode())
    if (selection.get("dataset_version")!=version or selection.get("target_model")!=model
            or not isinstance(selection.get("direct_source"),dict)):fail("LEARNING_DIRECT_SOURCE_BINDING_INVALID")
    source=selection["direct_source"]
    grant=direct_source_right(root,source,model,"external_teacher_transmission",read_rights)
    rows=read_direct_native_training_range(root,source,dataset_version=version,target_model=model)
    matches=[row for row in rows if direct_original_review(row)["case_id"]==case_id]
    if len(matches)!=1:fail("LEARNING_DIRECT_SOURCE_BINDING_INVALID")
    row=matches[0];review=direct_original_review(row)
    if review["review_sha256"]!=review_digest:fail("LEARNING_DIRECT_SOURCE_BINDING_INVALID")
    reference={"source":row["source_locator"],"teacher_model":row["teacher_model"],
               "answer":_dump(row["messages"][row["completion_start"]:]) if "completion_start" in row else row["messages"][1]["content"]}
    reference["reference_sha256"]=sha(_dump(reference).encode())
    if read_selection(request)!=selection or direct_source_right(root,source,model,"external_teacher_transmission",read_rights)!=grant:
        fail("LEARNING_FORMAL_RIGHTS_CHANGED")
    body={"schema":"gace.kb.teacher-case-input/v1","source":review,"source_rights_receipt":grant,
          "provider":"deepseek/deepseek-v4.1-flash-1017","target_model":model,
          "paid_execution_authorized":False,"training_execution_authorized":False,"teacher_reference":reference}
    return {**body,"input_digest":sha(_dump(body).encode())}


def read_direct_original_batch(root,selection,*,read_rights,normalize_rows):
    """Authorize one original source, not thousands of registered KB rows.
    Use the pinned public-license evidence for approved local use, otherwise the existing owner grant.
    """
    import time
    from learning_asset_public_intake import read_direct_native_training_range
    version=selection["dataset_version"];model=selection["target_model"];source=selection["direct_source"]
    grant=direct_source_right(root,source,model,"local_learning",read_rights)
    rows=read_direct_native_training_range(root,source,dataset_version=version,target_model=model)
    normalized=normalize_rows(_json(_dump(rows).encode()),model)
    if not isinstance(normalized,list) or len(normalized)!=len(rows):
        fail("LEARNING_FORMAL_NORMALIZER_INVALID")
    for item,row in zip(normalized,rows):
        if (not isinstance(item,(list,tuple)) or len(item)!=4
            or item[0]!="native-"+sha(_dump(row["source_locator"]).encode())
            or item[1]!=sha(_dump(row).encode()) or item[2]!=row["messages"]
            or not isinstance(item[3],dict) or item[3].get("direct_original") is not True):
            fail("LEARNING_FORMAL_NORMALIZER_BINDING")
    current=direct_source_right(root,source,model,"local_learning",read_rights)
    if current!=grant:fail("LEARNING_FORMAL_RIGHTS_CHANGED")
    return {"dataset_version":version,"dataset_digest":sha(_dump(normalized).encode()),
            "rights_receipt_sha256":sha(_dump([grant]).encode()),"rows":rows}


def create_formal_owner_readers(root: Path, *, read_selection, read_rights,
                               read_verified_row, normalize_rows, read_owner_consumption,
                               read_independent_dev, read_coverage_decision=None, read_replay_queue=None, teacher_only=False,
                               read_native_training_queue=None):
    """Compose the existing KB store with actual owner readers.

    This is an in-process adapter for the installed owner, not a network
    receiver, rights issuer, verifier, training scheduler or CLI grant.
    """
    if not all(callable(x) for x in (read_selection,read_rights,read_verified_row,
                                     normalize_rows,read_owner_consumption,read_independent_dev)):
        fail("LEARNING_FORMAL_OWNER_NOT_CONNECTED")
    def selected_batch(selection, dev_digest):
        if selection.get("dataset_version","").startswith("direct-native-"):
            fields={"dataset_version","target_model","evaluation_snapshot_sha256","policy_revision","direct_source"}
            if set(selection)!=fields:fail("LEARNING_FORMAL_JOB_SELECTION_MISMATCH")
            return read_direct_original_batch(root,selection,read_rights=read_rights,normalize_rows=normalize_rows)
        fields={"dataset_version","asset_ids","target_model","evaluation_snapshot_sha256","policy_revision"}
        if not isinstance(selection,dict) or set(selection) not in (fields,fields|{"full_replay"}):
            fail("LEARNING_FORMAL_JOB_SELECTION_MISMATCH")
        return read_authorized_verified_batch(root,dataset_version=selection["dataset_version"],
             asset_ids=selection["asset_ids"],target_model=selection["target_model"],
             evaluation_snapshot_sha256=selection["evaluation_snapshot_sha256"],policy_revision=selection["policy_revision"],
             read_rights=read_rights,read_verified_row=read_verified_row,normalize_rows=normalize_rows,
             dev_holdout_digest=dev_digest,teacher_only=teacher_only,**({"full_replay":selection["full_replay"]} if "full_replay" in selection else {}))
    def batch(job):
        fields={"packet_digest","binding_sha256","dataset_version","dataset_digest","dev_holdout_digest",
                "checkpoint_manifest_sha256","memory_reservation_bytes","params","rights_receipt_sha256"}
        decision=isinstance(job,dict) and isinstance(job.get("params"),dict) and job["params"].get("objective")=="decision-v1"
        version=job.get("dataset_version","") if isinstance(job,dict) else ""
        live_native=(isinstance(version,str) and
            ((decision and version.startswith("direct-native-decision-")) or
             (not decision and (version.startswith("native-education-") or
                (version.startswith("direct-native-") and not version.startswith("direct-native-decision-"))))))
        dynamic=isinstance(job,dict) and set(job)==fields-{"memory_reservation_bytes"}
        if not isinstance(job,dict) or (set(job)!=fields and not (dynamic and live_native)):
            fail("LEARNING_FORMAL_JOB_BINDING")
        selected=read_selection(_json(_dump(job).encode()))
        selection_fields={"packet_digest","dataset_version","asset_ids","target_model","evaluation_snapshot_sha256","policy_revision"}
        direct_fields=(selection_fields-{"asset_ids"})|{"direct_source"}
        allowed=(direct_fields,) if job["dataset_version"].startswith("direct-native-") else (selection_fields,selection_fields|{"full_replay"})
        if not isinstance(selected,dict) or set(selected) not in allowed or selected["packet_digest"]!=job["packet_digest"] or selected["dataset_version"]!=job["dataset_version"]:
            fail("LEARNING_FORMAL_JOB_SELECTION_MISMATCH")
        selection=_json(_dump(selected).encode())
        if dynamic and selection["target_model"]!="Qwen/Qwen3.5-4B":
            fail("LEARNING_FORMAL_JOB_BINDING")
        dev(job["dataset_version"],job["dev_holdout_digest"])
        value=selected_batch({k:v for k,v in selection.items() if k!="packet_digest"},job["dev_holdout_digest"])
        if (value["dataset_digest"]!=job["dataset_digest"] or
            value["rights_receipt_sha256"]!=job["rights_receipt_sha256"] or read_selection(job)!=selection):
            fail("LEARNING_FORMAL_JOB_SELECTION_MISMATCH")
        dev(job["dataset_version"],job["dev_holdout_digest"])
        return value
    def read_dev_rows(version,expected_digest,evaluation_snapshot):
        _id(version)
        if not isinstance(expected_digest,str) or not re.fullmatch(r"[a-f0-9]{64}",expected_digest):
            fail("LEARNING_FORMAL_DEV_BINDING")
        receipt=read_independent_dev(version,expected_digest)
        fields={"schema","purpose","dataset_version","evaluation_snapshot_sha256","rows_sha256","rows","owner_id"}
        if (not isinstance(receipt,dict) or set(receipt)!=fields or
            receipt["schema"]!="gace.kb.independent-dev/v1" or receipt["purpose"]!="DEV" or
            receipt["dataset_version"]!=version or
            receipt["evaluation_snapshot_sha256"]!=evaluation_snapshot or
            receipt["rows_sha256"]!=expected_digest):
            fail("LEARNING_FORMAL_DEV_BINDING")
        _id(receipt["owner_id"])
        receipt=_json(_dump(receipt).encode())
        rows=receipt["rows"]
        if not isinstance(rows,list) or not rows or sha(_dump(rows).encode())!=expected_digest:
            fail("LEARNING_FORMAL_DEV_BINDING")
        for row in rows:
            if not isinstance(row,list) or len(row)!=3 or not isinstance(row[0],str) or not isinstance(row[2],list) or sha(_dump(row[2]).encode())!=row[1]:
                fail("LEARNING_FORMAL_DEV_BINDING")
        if _json(_dump(read_independent_dev(version,expected_digest)).encode())!=receipt:
            fail("LEARNING_FORMAL_DEV_CHANGED")
        return rows
    def dev(version,expected_digest):
        _id(version)
        if version.startswith("direct-native-decision-") and expected_digest==sha(_dump([]).encode()):
            # Explicit train-only selection: no evaluation receipt is created.
            model="Qwen/Qwen3.5-4B"
            selection=read_selection({"dataset_version":version,"target_model":model,"dev_holdout_digest":expected_digest})
            if (not isinstance(selection,dict) or selection.get("dataset_version")!=version
                    or selection.get("target_model")!=model
                    or selection.get("evaluation_snapshot_sha256")!=expected_digest
                    or not pinned_local_jev_source(selection.get("direct_source"),model)):
                fail("LEARNING_FORMAL_DEV_BINDING")
            return []
        if version.startswith("direct-native-"):
            # The existing owner reads DEV by exact version; no KB snapshot.
            receipt=read_independent_dev(version,expected_digest)
            if not isinstance(receipt,dict):fail("LEARNING_FORMAL_DEV_BINDING")
            snapshot=receipt.get("evaluation_snapshot_sha256")
            if not isinstance(snapshot,str) or not re.fullmatch(r"[a-f0-9]{64}",snapshot):
                fail("LEARNING_FORMAL_DEV_BINDING")
            return read_dev_rows(version,expected_digest,snapshot)
        with closing(_connect(root)) as db:
            snapshot=_formal_snapshot(db,version)
        if snapshot.get("dev_holdout_digest")!=expected_digest or expected_digest is None:
            fail("LEARNING_FORMAL_DEV_BINDING")
        rows=read_dev_rows(version,expected_digest,snapshot["evaluation_snapshot_sha256"])
        with closing(_connect(root)) as db:
            if _formal_snapshot(db,version)!=snapshot:fail("LEARNING_FORMAL_DEV_CHANGED")
        return rows
    def prepare(version,target_model,dev_digest):
        # The existing owner selects IDs, policy and evaluation snapshot.
        # A request cannot supply rows, a grant, or its own digest of training.
        _id(version)
        if target_model not in ("Qwen/Qwen3.5-4B","Qwen/Qwen2.5-Coder-7B-Instruct"):
            fail("LEARNING_FORMAL_TARGET_MODEL_INVALID")
        if not isinstance(dev_digest,str) or not re.fullmatch(r"[a-f0-9]{64}",dev_digest):
            fail("LEARNING_FORMAL_DEV_BINDING")
        request={"dataset_version":version,"target_model":target_model,"dev_holdout_digest":dev_digest}
        raw=read_selection(_json(_dump(request).encode()))
        selection=_json(_dump(raw).encode())
        if (not isinstance(selection,dict) or selection.get("dataset_version")!=version
                or selection.get("target_model")!=target_model):
            fail("LEARNING_FORMAL_JOB_SELECTION_MISMATCH")
        # Direct source learning does not create a KB snapshot.
        fields={"dataset_version","asset_ids","target_model","evaluation_snapshot_sha256","policy_revision"}
        allowed=((fields-{"asset_ids"})|{"direct_source"},) if version.startswith("direct-native-") else (fields,fields|{"full_replay"})
        if set(selection) not in allowed:
            fail("LEARNING_FORMAL_JOB_SELECTION_MISMATCH")
        if version.startswith("direct-native-decision-") and dev_digest==sha(_dump([]).encode()):
            dev_rows=dev(version,dev_digest)
        else:
            dev_rows=read_dev_rows(version,dev_digest,selection["evaluation_snapshot_sha256"])
        value=selected_batch(selection,dev_digest)
        if dev(version,dev_digest)!=dev_rows:
            fail("LEARNING_FORMAL_DEV_CHANGED")
        if read_selection(_json(_dump(request).encode()))!=selection:
            fail("LEARNING_FORMAL_JOB_SELECTION_MISMATCH")
        return {"batch":value,"dev_rows":dev_rows}
    def record(binding):
        record_bound_core_consumption(root,binding=binding,read_owner_consumption=read_owner_consumption)
        return read_bound_core_consumption_ack(root,binding=binding)
    def read_ack(binding):
        return read_bound_core_consumption_ack(root,binding=binding)
    def coverage(need_digest):
        import time
        if not callable(read_coverage_decision) or not isinstance(need_digest,str) or not re.fullmatch(r"[a-f0-9]{64}",need_digest):
            fail("LEARNING_AUTO_COVERAGE_OWNER_REQUIRED")
        value=_json(_dump(read_coverage_decision(need_digest)).encode())
        fields={"schema","need_digest","decision","topic","asset_refs","evidence_sha256","owner_id","expires_at"}
        if (not isinstance(value,dict) or set(value)!=fields or value["schema"]!="gace.kb.auto-coverage/v1"
            or value["need_digest"]!=need_digest or value["decision"] not in ("COVERED","TEACHER_REQUIRED")
            or value["topic"] not in ("requirements","architecture","orchestration","debugging","recovery","quality","kb","javascript")
            or type(value["expires_at"]) is not int or value["expires_at"]<=int(time.time())
            or not isinstance(value["evidence_sha256"],str) or not re.fullmatch(r"[a-f0-9]{64}",value["evidence_sha256"])
            or not isinstance(value["asset_refs"],list) or len(value["asset_refs"])>128
            or len(set(value["asset_refs"]))!=len(value["asset_refs"])
            or (value["decision"]=="COVERED" and not value["asset_refs"])):
            fail("LEARNING_AUTO_COVERAGE_INVALID")
        _id(value["owner_id"])
        for aid in value["asset_refs"]:_id(aid)
        # A negative search is not sufficient to declare TEACHER_REQUIRED.
        # The actual coverage owner supplies the assessment and evidence.
        if _json(_dump(read_coverage_decision(need_digest)).encode())!=value or value["expires_at"]<=int(time.time()):
            fail("LEARNING_AUTO_COVERAGE_CHANGED")
        return value
    readers={"prepare_formal_batch":prepare,"read_authorized_verified_batch":batch,"read_dev_holdout":dev,
             "record_kb_consumption":record,"read_kb_consumption":read_ack,
             "read_auto_coverage":coverage,
             "read_direct_teacher_case_input":lambda model,version,case,review,dev:read_direct_teacher_case_input(
                 root,model,version,case,review,dev,read_selection=read_selection,read_rights=read_rights),
             "read_teacher_case_input":lambda model,asset,review:read_teacher_case_input(
                 root,target_model=model,asset_id=asset,review_sha256=review,read_rights=read_rights),
             "read_consumed_student_practice":lambda model,version,digest:read_consumed_student_practice(
                 root,target_model=model,dataset_version=version,consumption_digest=digest,read_rights=read_rights,allow_partial=teacher_only),
             "read_selected_student_practice":lambda model,version,digest:read_selected_student_practice(
                 root,target_model=model,dataset_version=version,dev_holdout_digest=digest,
                 read_selection=read_selection,read_rights=read_rights,allow_partial=teacher_only)}
    if read_replay_queue is not None:
        if not callable(read_replay_queue):fail("LEARNING_FORMAL_OWNER_NOT_CONNECTED")
        readers["read_next_formal_replay"]=lambda model,parent,digest:read_next_formal_replay(
            root,target_model=model,parent_version=parent,parent_consumption_digest=digest,
            read_queue=read_replay_queue,read_selection=read_selection)
    if read_native_training_queue is not None:
        if not callable(read_native_training_queue):fail("LEARNING_FORMAL_OWNER_NOT_CONNECTED")
        readers["read_next_native_training"]=lambda completed:next_native_training(
            completed,read_native_training_queue)
        readers["read_next_native_training_interleaved"]=lambda completed:next_native_training(
            completed,read_native_training_queue,interleaved=True)
        readers["read_next_native_training_alternate"]=lambda completed,denied:next_native_training(
            completed,read_native_training_queue,interleaved=True,denied=denied)
    return readers


def read_native_training_catalog(root):
    """Enumerate all registered native pairs, without rewriting or selecting
    answers. The physical owner uses this catalog to provision the first pass.
    This is neither a grant nor a semantic quality verdict.
    """
    from learning_asset_public_intake import NATIVE_PAIR_PROVENANCE,NATIVE_PAIR_LICENSES
    from learning_asset_original_intake import excluded_digests
    items=[]
    seen=set()
    with closing(_connect(root)) as db:
        db.execute("BEGIN")
        before=excluded_digests()
        def capture(record,line):
            row=_json(line)
            if row.get("provenance")!=NATIVE_PAIR_PROVENANCE:return
            locator=row.get("native_source")
            if not isinstance(locator,dict) or locator.get("repo") not in NATIVE_PAIR_LICENSES:
                fail("LEARNING_PUBLIC_TEACHER_ORIGINAL_BINDING")
            key=(locator["repo"],locator["revision"],locator["file"],locator["file_sha256"],locator["row_index"])
            if key in seen:fail("LEARNING_PUBLIC_TEACHER_DUPLICATE_ORIGINAL")
            seen.add(key)
            items.append({"asset_id":record["learning_asset_id"],"source":locator,
                          "teacher_model":row["teacher_model"]})
        _audit_all(db,active_only=True,on_train_row=capture)
        if excluded_digests()!=before:fail("LEARNING_STORE_EXCLUSION_POLICY_CHANGED")
    return sorted(items,key=lambda x:(x["source"]["repo"],x["source"]["revision"],x["source"]["file"],x["source"]["row_index"]))


def native_education_queue_from_store(root,base,legacy,read_dev,*,batch_size):
    """Select the next genuinely admitted education batch from existing KB records.

    Reuse immutable formal snapshots for already prepared runs, the original
    model-specific DEV receipt, and the installed rights/verification readers.
    No new ledger, grant, candidate registration, or verifier result is issued.
    """
    import time
    from learning_asset_contract import validate_rights_readback_shape
    try:
        db=_connect(root)
    except LearningAssetContractError as exc:
        if str(exc) in ("LEARNING_STORE_NOT_INITIALIZED","LEARNING_STORE_DIRECTORY_MISSING"):
            return [],{}
        raise
    plans={e["target_model"]:e for e in base}
    # A campaign can contain tens of thousands of pinned original ranges.
    # Membership uses the same exact version/model pair, without rescanning
    # every range for each verified education candidate.
    original_versions={(e["dataset_version"],e["target_model"]) for e in base}
    entries=[];selections={};used=set();pending=set()
    previous={model:e["dataset_version"] for model,e in plans.items()}
    with closing(db):
        db.execute("BEGIN")
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='formal_training_snapshots'").fetchone():
            has_consumption=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='formal_training_consumptions'").fetchone()
            consumed={v for (v,) in db.execute("SELECT version FROM formal_training_consumptions")} if has_consumption else set()
            for (version,) in db.execute("SELECT version FROM formal_training_snapshots WHERE version LIKE 'native-education-%' ORDER BY rowid"):
                snapshot=_formal_snapshot(db,version)
                model=snapshot["target_model"]
                if model not in plans or snapshot.get("policy_revision")!="native-education-v1" or snapshot.get("dev_holdout_digest")!=plans[model]["dev_holdout_digest"]:
                    fail("LEARNING_NATIVE_EDUCATION_SNAPSHOT_INVALID")
                ids=snapshot.get("asset_ids")
                if not isinstance(ids,list) or not ids or len(set(ids))!=len(ids) or used.intersection(ids):
                    fail("LEARNING_NATIVE_EDUCATION_SNAPSHOT_INVALID")
                if model in pending:fail("LEARNING_NATIVE_EDUCATION_SNAPSHOT_INVALID")
                if version not in consumed:pending.add(model)
                used.update(ids)
                selections[version]={k:snapshot[k] for k in ("dataset_version","asset_ids","target_model","evaluation_snapshot_sha256","policy_revision")}
                entries.append({"dataset_version":version,"target_model":model,"previous_version":previous[model],
                    "dev_holdout_digest":plans[model]["dev_holdout_digest"],"memory_reservation_bytes":plans[model]["memory_reservation_bytes"]})
                previous[model]=version
        from learning_asset_original_intake import excluded_digests
        excluded=excluded_digests()
        ids=[aid for aid,archive in db.execute("SELECT a.asset_id,d.archive_sha FROM assets a JOIN datasets d ON d.version=a.version WHERE a.split='train' AND a.case_id LIKE 'dq-case-%' AND a.version LIKE '3.%' ORDER BY a.rowid") if aid not in used and archive not in excluded]
    if not ids or pending==set(plans):return entries,selections
    if not all(callable(legacy.get(k)) for k in ("read_rights","read_verified_row")):return entries,selections
    candidates={model:[] for model in plans if model not in pending}
    for stored in get_candidate_batch(root,ids,include_local_review_payload=True):
        raw=stored["local_review_only"].get("teacher_output")
        if not isinstance(raw,dict) or set(raw)!={"packet_json","verification_json"}:continue
        packet=_json(raw["packet_json"].encode())
        if packet.get("schema") not in ("gace.dq.teacher-candidate-return/v2","gace.dq.teacher-candidate-return/v3") or packet.get("source",{}).get("schema")!="gace.direct-native-review/v1":continue
        source,model=_validate_case_teacher_packet(packet)
        proof=_json(raw["verification_json"].encode())
        _validate_case_teacher_verification(packet,proof)
        if model not in candidates or len(candidates[model])>=batch_size:continue
        if (source["dataset_version"],model) not in original_versions:continue
        record=stored["metadata"]
        binding=rights_readback_binding(record,purpose="local_learning",target_model=model)
        try:
            right=legacy["read_rights"](binding)
            validate_rights_readback_shape(record,right,purpose="local_learning",target_model=model,now=int(time.time()))
        except (KeyError,PermissionError):
            continue
        except LearningAssetContractError as exc:
            if str(exc) in ("LEARNING_RIGHTS_RECEIPT_DENIED","LEARNING_RIGHTS_RECEIPT_EXPIRED_OR_INVALID","LEARNING_RIGHTS_RECEIPT_INVALID"):continue
            raise
        candidates[model].append((stored,right))
    for model,items in candidates.items():
        if not items:continue
        template=plans[model];dev=read_dev(template["dataset_version"],template["dev_holdout_digest"])
        ids=[stored["metadata"]["learning_asset_id"] for stored,_ in items]
        version="native-education-"+sha(_dump([model,previous[model],ids]).encode())[:40]
        selection={"dataset_version":version,"asset_ids":ids,"target_model":model,
                   "evaluation_snapshot_sha256":dev["evaluation_snapshot_sha256"],"policy_revision":"native-education-v1"}
        # Do not publish a queue entry if the existing independent reader
        # cannot bind the exact selected version and verified example.
        ready=True
        for stored,right in items:
            review=_project_original_review(stored,stored["metadata"]["learning_asset_id"])
            context={"source_binding":right["binding"],"review_sha256":review["review_sha256"],"dataset_version":version,
                     "policy_revision":selection["policy_revision"],"evaluation_snapshot_sha256":selection["evaluation_snapshot_sha256"],
                     "rights_decision_ref":right["receipt_id"]}
            try:
                result=legacy["read_verified_row"](context,review)
            except (KeyError,PermissionError):
                ready=False;break
            except LearningAssetContractError as exc:
                if str(exc) not in ("LEARNING_FORMAL_VERIFICATION_NOT_CONNECTED","LEARNING_FORMAL_VERIFICATION_NOT_AVAILABLE"):raise
                ready=False;break
            if not isinstance(result,dict) or result.get("receipt",{}).get("decision")!="PASS" or result["receipt"].get("binding")!=context:
                ready=False;break
        if not ready:continue
        entries.append({"dataset_version":version,"target_model":model,"previous_version":previous[model],
                        "dev_holdout_digest":template["dev_holdout_digest"],"memory_reservation_bytes":template["memory_reservation_bytes"]})
        selections[version]=selection
    return entries,selections


def compose_direct_native_owner(root,legacy,*,sources,model_plans,batch_size,dev_versions,checkpoint_manifests,decision=None,sequence_profile=None):
    """Extend the existing pinned physical owner, without candidate registration.
    The source authorization callback is the owner's existing read_rights;
    DEV is an unchanged, genuinely independent owner's existing receipt.
    """
    if sequence_profile is not None:
        if (not isinstance(sequence_profile,dict) or sequence_profile.get("checkpoint_manifest_sha256")
                !=checkpoint_manifests.get("Qwen/Qwen3.5-4B")):
            fail("LEARNING_NATIVE_SEQUENCE_PROFILE_BINDING")
    # A decision-only campaign is an explicit owner configuration, not a
    # fallback from a denied generation lane. No ordinary corpus/DEV has to
    # be provisioned before the existing Jev decision owner can start.
    decision_only=sources==[] and model_plans==[] and decision is not None
    if decision_only:
        if sequence_profile is not None or dev_versions!={} or type(batch_size) is not int or not 1<=batch_size<=128:
            fail("LEARNING_NATIVE_PLAN_INVALID")
        plan={"queue":[],"direct_sources_by_version":{}}
    else:
        plan=build_direct_native_training_plan(sources,model_plans,batch_size,sequence_profile=sequence_profile)
    if decision is not None:
        extra=build_direct_decision_training_plan(decision["sources"],decision["model_plan"],decision["batch_size"])
        plan={"queue":plan["queue"]+extra["queue"],"direct_sources_by_version":{**plan["direct_sources_by_version"],**extra["direct_sources_by_version"]}}
        next_native_training([],lambda:plan["queue"])
    versions={item["dataset_version"]:item for item in plan["queue"]}
    base=[e for e in plan["queue"] if e.get("objective")!="decision-v1"]
    optional=[e for e in plan["queue"] if e.get("objective")=="decision-v1"]
    base_versions=frozenset(e["dataset_version"] for e in base)
    # Both lists are private to this composition; all descriptors contain
    # only scalar values. Return new dicts, not aliases to the pinned plan.
    first_pass=tuple(base+optional)
    def read_original_dev(version,expected_digest):
        if version not in versions:return legacy["read_independent_dev"](version,expected_digest)
        entry=versions[version];model=entry["target_model"]
        if expected_digest!=entry["dev_holdout_digest"]:fail("LEARNING_FORMAL_DEV_BINDING")
        original=decision["dev_version"] if entry.get("objective")=="decision-v1" else dev_versions[model]
        receipt=_json(_dump(legacy["read_independent_dev"](original,expected_digest)).encode())
        if (receipt.get("dataset_version")!=original or receipt.get("rows_sha256")!=expected_digest
                or receipt.get("purpose")!="DEV" or sha(_dump(receipt.get("rows")).encode())!=expected_digest):
            fail("LEARNING_FORMAL_DEV_BINDING")
        # Rebind only the training run identifier, not the DEV rows or owner.
        return {**receipt,"dataset_version":version}
    def education_plan():
        if not base:return [],{}
        read_existing=legacy.get("read_native_training_queue")
        explicit=read_existing() if read_existing is not None else []
        if not isinstance(explicit,list) or any(not isinstance(e,dict) or not isinstance(e.get("dataset_version"),str) for e in explicit):
            fail("LEARNING_NATIVE_QUEUE_INVALID")
        # Older original/replay queues are not part of this directed first pass.
        # An existing education queue may retain other models outside this campaign.
        # Select only models explicitly present in the current direct-source plan.
        active_models={e["target_model"] for e in base}
        education=[e for e in explicit if e["dataset_version"].startswith("native-education-")
                   and e.get("target_model") in active_models]
        if education:return education,{}
        return native_education_queue_from_store(root,base,legacy,read_original_dev,batch_size=batch_size)
    def read_dev(version,expected_digest):
        if version.startswith("native-education-"):
            entries,selections=education_plan()
            if version in selections:
                entry=next(e for e in entries if e["dataset_version"]==version)
                if expected_digest!=entry["dev_holdout_digest"]:fail("LEARNING_FORMAL_DEV_BINDING")
                original=next(e for e in reversed(base) if e["target_model"]==entry["target_model"])
                return {**read_original_dev(original["dataset_version"],expected_digest),"dataset_version":version}
        return read_original_dev(version,expected_digest)
    def read_selection(request):
        version=request.get("dataset_version")
        if version not in versions:
            if isinstance(version,str) and version.startswith("native-education-"):
                entries,selections=education_plan()
                if version in selections:
                    selection=selections[version];model=selection["target_model"]
                    entry=next(e for e in entries if e["dataset_version"]==version)
                    if request.get("dev_holdout_digest")!=entry["dev_holdout_digest"]:fail("LEARNING_FORMAL_DEV_BINDING")
                    if "packet_digest" not in request:
                        if request.get("target_model")!=model:fail("LEARNING_FORMAL_TARGET_MODEL_INVALID")
                        return selection
                    if request["packet_digest"]!=sha(_dump({k:v for k,v in request.items() if k!="packet_digest"}).encode()) or request.get("checkpoint_manifest_sha256")!=checkpoint_manifests[model] or request.get("params",{}).get("objective")=="decision-v1":
                        fail("LEARNING_FORMAL_JOB_SELECTION_MISMATCH")
                    return {**selection,"packet_digest":request["packet_digest"]}
            return legacy["read_selection"](request)
        item=versions[version];model=item["target_model"]
        expected=item["dev_holdout_digest"]
        if request.get("dev_holdout_digest")!=expected:fail("LEARNING_FORMAL_DEV_BINDING")
        if item.get("objective")=="decision-v1" and expected==sha(_dump([]).encode()):
            if not pinned_local_jev_source(plan["direct_sources_by_version"][version],model):
                fail("LEARNING_FORMAL_DEV_BINDING")
            snapshot=expected
        else:
            snapshot=read_dev(version,expected)["evaluation_snapshot_sha256"]
        selection={"dataset_version":version,"target_model":model,
                   "evaluation_snapshot_sha256":snapshot,
                   "policy_revision":"direct-original-v1",
                   "direct_source":plan["direct_sources_by_version"][version]}
        if "packet_digest" not in request:
            if request.get("target_model")!=model:fail("LEARNING_FORMAL_TARGET_MODEL_INVALID")
            return selection
        if (request["packet_digest"]!=sha(_dump({k:v for k,v in request.items() if k!="packet_digest"}).encode())
                or request.get("checkpoint_manifest_sha256")!=checkpoint_manifests[model]
                or (item.get("objective")=="decision-v1")!=(request.get("params",{}).get("objective")=="decision-v1")):
            fail("LEARNING_FORMAL_JOB_SELECTION_MISMATCH")
        return {**selection,"packet_digest":request["packet_digest"]}
    def queue(completed=None):
        # Never scan the candidate store, ask for derived rights or prepare
        # education while a first-pass original remains. The ordinary
        # direct-source path is independent of the old KB candidate store.
        done=None if completed is None else set(completed)
        if done is not None and not base_versions.issubset(done):
            return [dict(e) for e in first_pass]
        education,_=education_plan()
        if not education:
            return [dict(e) for e in first_pass]
        # Education entries are owner readbacks, not static plan descriptors.
        # Retain the existing deep copy and canonical validation for them.
        return _json(_dump(base+education+optional).encode())
    return {**legacy,"read_selection":read_selection,"read_independent_dev":read_dev,
            "read_native_training_queue":queue}


def build_direct_decision_training_plan(sources,model_plan,batch_size,*,completed_legacy_prefix=None):
    """Original Decider file ranges, one decision-head lineage, no registration.
    DEV digest and source rights must be supplied by the existing owners.
    """
    from learning_asset_public_intake import DECIDER_REVISION,DECIDER_BLOBS,SARGEDEV_REPO,SARGEDEV_REVISION,SARGEDEV_TRAIN_SHA256,SARGEDEV_ROWS
    if (not isinstance(sources,list) or not sources or type(batch_size) is not int or not 1<=batch_size<=128
            or not isinstance(model_plan,dict) or set(model_plan) not in
                ({"target_model","dev_holdout_digest"},{"target_model","dev_holdout_digest","memory_reservation_bytes"})
            or model_plan["target_model"]!="Qwen/Qwen3.5-4B"
            or not isinstance(model_plan["dev_holdout_digest"],str)
            or not re.fullmatch(r"[a-f0-9]{64}",model_plan["dev_holdout_digest"])
            or ("memory_reservation_bytes" in model_plan and
                (type(model_plan["memory_reservation_bytes"]) is not int or not 0<model_plan["memory_reservation_bytes"]<34*1024**3))):
        fail("LEARNING_NATIVE_PLAN_INVALID")
    if completed_legacy_prefix is not None:
        # Explicit migration of the existing committed prefix, never a
        # dynamic regrouping of a queue whose job IDs are already issued.
        if (len(sources)!=1 or not isinstance(completed_legacy_prefix,(list,tuple))
                or len(set(completed_legacy_prefix))!=len(completed_legacy_prefix)
                or not all(isinstance(v,str) and v.startswith("decision-") for v in completed_legacy_prefix)
                or not pinned_local_jev_source(sources[0],model_plan["target_model"])):
            fail("LEARNING_NATIVE_CONTINUOUS_PREFIX_INVALID")
    queue=[];selection={};seen=set();previous=None
    for source in sources:
        if (not isinstance(source,dict) or set(source)!={"repo","revision","file","file_sha256","row_count"}
                or not ((source["repo"]=="Mapika/decider" and source["revision"]==DECIDER_REVISION and source["file"] in DECIDER_BLOBS)
                        or (source["repo"]==SARGEDEV_REPO and source["revision"]==SARGEDEV_REVISION
                            and source["file"]=="train.jsonl" and source["file_sha256"]==SARGEDEV_TRAIN_SHA256
                            and type(source["row_count"]) is int and source["row_count"]<=SARGEDEV_ROWS))
                or (source["repo"],source["file"]) in seen
                or not isinstance(source["file_sha256"],str) or not re.fullmatch(r"[a-f0-9]{64}",source["file_sha256"])
                or type(source["row_count"]) is not int or source["row_count"]<=0):
            fail("LEARNING_NATIVE_PLAN_INVALID")
        if model_plan["dev_holdout_digest"]==sha(_dump([]).encode()) and not pinned_local_jev_source(source,model_plan["target_model"]):
            fail("LEARNING_FORMAL_DEV_BINDING")
        seen.add((source["repo"],source["file"]))
        if completed_legacy_prefix is None:
            spans=((start,min(batch_size,source["row_count"]-start))
                   for start in range(0,source["row_count"],batch_size))
        else:
            consumed=min(len(completed_legacy_prefix)*batch_size,source["row_count"])
            if len(completed_legacy_prefix)>(source["row_count"]+batch_size-1)//batch_size:
                fail("LEARNING_NATIVE_CONTINUOUS_PREFIX_INVALID")
            spans=[(start,min(batch_size,source["row_count"]-start))
                   for start in range(0,consumed,batch_size)]
            if consumed<source["row_count"]:
                spans.append((consumed,source["row_count"]-consumed))
        for start,count in spans:
            span={**source,"row_start":start,"row_count":count}
            key=sha(_dump([model_plan,previous,span]).encode())[:40]
            version="direct-native-decision-"+key;run="decision-"+key
            queue.append({**model_plan,"dataset_version":version,"previous_version":previous,
                          "objective":"decision-v1","run_id":run})
            selection[version]=span;previous=run
    if completed_legacy_prefix is not None and [e["run_id"] for e in queue[:len(completed_legacy_prefix)]]!=list(completed_legacy_prefix):
        fail("LEARNING_NATIVE_CONTINUOUS_PREFIX_INVALID")
    next_native_training([],lambda:queue)
    return {"queue":queue,"direct_sources_by_version":selection}


def _native_budget_ranges(sources,batch_size,profile):
    """Order measured compatible ranges first, unknown next, measured long last.

    This is scheduling only. Every original row occurs exactly once; no
    rejection, truncation, completion, grant or new snapshot is inferred.
    The installed Core independently checks every actual sequence.
    """
    if profile is None:
        return [(source,start,min(batch_size,source["row_count"]-start))
                for source in sources for start in range(0,source["row_count"],batch_size)]
    fields={"schema","target_model","checkpoint_revision","checkpoint_manifest_sha256",
            "tokenizer_sha256","max_length","sources"}
    if (not isinstance(profile,dict) or set(profile)!=fields
            or profile["schema"]!="gace.native-sequence-profile/v1"
            or profile["target_model"]!="Qwen/Qwen3.5-4B"
            or not isinstance(profile["checkpoint_revision"],str)
            or not re.fullmatch("[a-f0-9]{40}",profile["checkpoint_revision"])
            or any(not isinstance(profile[k],str) or not re.fullmatch("[a-f0-9]{64}",profile[k])
                   for k in ("checkpoint_manifest_sha256","tokenizer_sha256"))
            or type(profile["max_length"]) is not int or profile["max_length"]!=8192
            or not isinstance(profile["sources"],list)
            or len(profile["sources"])!=len(sources)):
        fail("LEARNING_NATIVE_SEQUENCE_PROFILE_INVALID")
    entries={}
    for entry in profile["sources"]:
        if not isinstance(entry,dict) or set(entry)!={"repo","revision","file","file_sha256","row_count","measured"} or not isinstance(entry["repo"],str) or entry["repo"] in entries:
            fail("LEARNING_NATIVE_SEQUENCE_PROFILE_INVALID")
        entries[entry["repo"]]=entry
    groups={0:[],1:[],2:[]}
    for source in sources:
        entry=entries.get(source["repo"])
        if (entry is None or {k:entry[k] for k in source}!=source
                or not isinstance(entry["measured"],list)):
            fail("LEARNING_NATIVE_SEQUENCE_PROFILE_BINDING")
        measured={}
        for item in entry["measured"]:
            if (not isinstance(item,dict) or set(item)!={"row_index","sequence_tokens"}
                    or type(item["row_index"]) is not int or not 0<=item["row_index"]<source["row_count"]
                    or item["row_index"] in measured
                    or (item["sequence_tokens"] is not None and
                        (type(item["sequence_tokens"]) is not int or item["sequence_tokens"]<1))):
                fail("LEARNING_NATIVE_SEQUENCE_PROFILE_INVALID")
            measured[item["row_index"]]=item["sequence_tokens"]
        # Build contiguous same-class ranges, including gaps, without
        # materializing the original rows or changing the source locator.
        runs=[]
        def add(kind,start,end):
            if start==end:return
            if runs and runs[-1][0]==kind and runs[-1][2]==start:
                runs[-1]=(kind,runs[-1][1],end)
            else:runs.append((kind,start,end))
        cursor=0
        for index,tokens in sorted(measured.items()):
            add(1,cursor,index)
            add(0 if tokens is not None and tokens<=profile["max_length"] else 2,index,index+1)
            cursor=index+1
        add(1,cursor,source["row_count"])
        for kind,start,end in runs:
            for offset in range(start,end,batch_size):
                groups[kind].append((source,offset,min(batch_size,end-offset)))
    return groups[0]+groups[1]+groups[2]


def build_direct_native_training_plan(sources,model_plans,batch_size,*,sequence_profile=None):
    """Partition original file ranges for training, without asset IDs or DB."""
    from learning_asset_public_intake import DIRECT_NATIVE_LICENSES,NATIVE_TEACHER_SOURCES
    if not isinstance(sources,list) or not sources or type(batch_size) is not int or not 1<=batch_size<=128:
        fail("LEARNING_NATIVE_PLAN_INVALID")
    if not isinstance(model_plans,list) or not model_plans:
        fail("LEARNING_NATIVE_PLAN_INVALID")
    models=set()
    for plan in model_plans:
        if (not isinstance(plan,dict) or set(plan)!={"target_model","dev_holdout_digest","memory_reservation_bytes"}
                or plan["target_model"] not in ("Qwen/Qwen3.5-4B","Qwen/Qwen2.5-Coder-7B-Instruct")
                or plan["target_model"] in models
                or not isinstance(plan["dev_holdout_digest"],str)
                or not re.fullmatch(r"[a-f0-9]{64}",plan["dev_holdout_digest"])
                or type(plan["memory_reservation_bytes"]) is not int
                or not 0<plan["memory_reservation_bytes"]<34*1024**3):
            fail("LEARNING_NATIVE_PLAN_INVALID")
        models.add(plan["target_model"])
    queue=[];selection={};seen=set()
    for source in sources:
        if (not isinstance(source,dict) or set(source)!={"repo","revision","file","file_sha256","row_count"}
                or source["repo"] not in DIRECT_NATIVE_LICENSES or source["repo"] in seen
                or NATIVE_TEACHER_SOURCES.get(source["repo"])!=(source["revision"],source["file"])
                or not isinstance(source["file_sha256"],str) or not re.fullmatch(r"[a-f0-9]{64}",source["file_sha256"])
                or type(source["row_count"]) is not int or source["row_count"]<=0):
            fail("LEARNING_NATIVE_PLAN_INVALID")
        seen.add(source["repo"])
    if sequence_profile is not None and models!={"Qwen/Qwen3.5-4B"}:
        fail("LEARNING_NATIVE_SEQUENCE_PROFILE_BINDING")
    ranges=_native_budget_ranges(sources,batch_size,sequence_profile)
    for model in model_plans:
        previous=None
        for source,start,count in ranges:
            span={**source,"row_start":start,"row_count":count}
            version="direct-native-"+sha(_dump([model,previous,span]).encode())[:48]
            queue.append({**model,"dataset_version":version,"previous_version":previous})
            selection[version]=span
            previous=version
    next_native_training([],lambda:queue)
    return {"queue":queue,"direct_sources_by_version":selection}


def build_native_training_plan(catalog,model_plans,batch_size):
    """Deterministic full-coverage selection, not a rights grant or verifier.
    The existing physical owner supplies per-model DEV and reservation bindings.
    Each later batch points to the immediately preceding same-model run.
    """
    if (not isinstance(catalog,list) or not catalog or
            type(batch_size) is not int or not 1<=batch_size<=128 or
            not isinstance(model_plans,list) or not model_plans):
        fail("LEARNING_NATIVE_PLAN_INVALID")
    ids=[item["asset_id"] for item in catalog]
    if len(ids)!=len(set(ids)):fail("LEARNING_NATIVE_PLAN_DUPLICATE")
    for aid in ids:_id(aid)
    queue=[];selection={};models=set()
    for plan in model_plans:
        if (not isinstance(plan,dict) or set(plan)!={"target_model","dev_holdout_digest","memory_reservation_bytes"} or
                plan["target_model"] not in ("Qwen/Qwen3.5-4B","Qwen/Qwen2.5-Coder-7B-Instruct") or
                plan["target_model"] in models or
                not isinstance(plan["dev_holdout_digest"],str) or not re.fullmatch("[a-f0-9]{64}",plan["dev_holdout_digest"]) or
                type(plan["memory_reservation_bytes"]) is not int or not 0<plan["memory_reservation_bytes"]<34*1024**3):
            fail("LEARNING_NATIVE_PLAN_INVALID")
        models.add(plan["target_model"])
        previous=None
        for offset in range(0,len(ids),batch_size):
            batch=ids[offset:offset+batch_size]
            version="native-"+sha(_dump([plan,previous,batch]).encode())[:48]
            queue.append({**plan,"dataset_version":version,"previous_version":previous})
            selection[version]=batch
            previous=version
    return {"queue":queue,"asset_ids_by_version":selection}


def read_native_queue_for_progress(read_queue,completed):
    """Support existing zero-argument owners and progress-aware direct owners."""
    import inspect
    try:
        inspect.signature(read_queue).bind(completed)
    except (TypeError,ValueError):
        return read_queue()
    return read_queue(completed)


def next_native_training(completed,read_queue,*,interleaved=False,denied=None):
    """Return only a pinned owner's next original-teacher batch descriptor.
    The ordinary formal readers still independently admit every row and DEV.
    No source content, rights or verification is synthesized here.
    """
    if not isinstance(completed,list) or len(completed)!=len(set(completed)):
        fail("LEARNING_NATIVE_QUEUE_INVALID")
    for version in completed:_id(version)
    queue=_json(_dump(read_native_queue_for_progress(read_queue,completed)).encode())
    if not isinstance(queue,list):fail("LEARNING_NATIVE_QUEUE_INVALID")
    fields={"dataset_version","target_model","dev_holdout_digest","memory_reservation_bytes"}
    seen=set();seen_runs=set();previous_by_model={}
    decision_fields=fields|{"previous_version","objective","run_id"}
    decision_live_fields=decision_fields-{"memory_reservation_bytes"}
    decision_lane_started=False
    education_lane_started=False
    for entry in queue:
        if (not isinstance(entry,dict) or set(entry) not in
                (fields,fields|{"previous_version"},decision_fields,decision_live_fields) or
            entry["target_model"] not in ("Qwen/Qwen3.5-4B","Qwen/Qwen2.5-Coder-7B-Instruct") or
            not isinstance(entry["dev_holdout_digest"],str) or
            not re.fullmatch("[a-f0-9]{64}",entry["dev_holdout_digest"]) or
            ("memory_reservation_bytes" in entry and
             (type(entry["memory_reservation_bytes"]) is not int or not 0<entry["memory_reservation_bytes"]<34*1024**3))):
            fail("LEARNING_NATIVE_QUEUE_INVALID")
        _id(entry["dataset_version"])
        model=entry["target_model"]
        decision=set(entry) in (decision_fields,decision_live_fields)
        # The first-pass completion reader relies on SFT ranges preceding all optional decision ranges.
        if decision_lane_started and not decision:fail("LEARNING_NATIVE_QUEUE_PREDECESSOR_INVALID")
        decision_lane_started=decision_lane_started or decision
        education=entry["dataset_version"].startswith("native-education-")
        if education_lane_started and not (education or decision):fail("LEARNING_NATIVE_QUEUE_PREDECESSOR_INVALID")
        education_lane_started=education_lane_started or education
        if education and (decision or not isinstance(entry.get("previous_version"),str) or not entry["previous_version"].startswith(("direct-native-","native-education-")) or entry["previous_version"].startswith("direct-native-decision-")):fail("LEARNING_NATIVE_QUEUE_PREDECESSOR_INVALID")
        run=entry.get("run_id",entry["dataset_version"])
        _id(run)
        if decision and (entry["objective"]!="decision-v1" or model!="Qwen/Qwen3.5-4B" or
                not run.startswith("decision-") or not entry["dataset_version"].startswith("direct-native-decision-")):
            fail("LEARNING_NATIVE_QUEUE_INVALID")
        if not decision and entry["dataset_version"].startswith("direct-native-decision-"):fail("LEARNING_NATIVE_QUEUE_INVALID")
        lane=(model,"decision" if decision else "sft")
        if entry.get("previous_version")!=previous_by_model.get(lane):
            fail("LEARNING_NATIVE_QUEUE_PREDECESSOR_INVALID")
        previous_by_model[lane]=run
        if entry["dataset_version"] in seen or run in seen_runs:fail("LEARNING_NATIVE_QUEUE_INVALID")
        seen.add(entry["dataset_version"]);seen_runs.add(run)
    if _json(_dump(read_native_queue_for_progress(read_queue,completed)).encode())!=queue:fail("LEARNING_NATIVE_QUEUE_CHANGED")
    done=set(completed)
    ready=[entry for entry in queue if entry.get("run_id",entry["dataset_version"]) not in done and
           (entry.get("previous_version") is None or entry["previous_version"] in done)]
    if not interleaved:
        # Legacy first-pass observers must continue to see ordinary SFT first.
        return ready[0] if ready else None
    sft=[entry for entry in ready if entry.get("objective")!="decision-v1"]
    decision=[entry for entry in ready if entry.get("objective")=="decision-v1"]
    # Fast decision distillation starts first and owns the majority of
    # dispatches. A bounded generation complement prevents either lineage
    # waiting for the other corpus to finish. This is scheduling only, not
    # an optimizer, quality or resource admission decision.
    if decision and sft:
        decision_done=sum(e["run_id"] in done for e in queue if e.get("objective")=="decision-v1")
        sft_done=sum(e["dataset_version"] in done for e in queue if e.get("objective")!="decision-v1")
        preferred=decision[0] if decision_done<3*(sft_done+1) else sft[0]
    else:
        preferred=decision[0] if decision else (sft[0] if sft else None)
    if denied is None:return preferred
    # A rejected preparation is not completion. Only the other objective can
    # advance, under its own unchanged predecessor and independent admission.
    if not isinstance(denied,str) or preferred is None or preferred["dataset_version"]!=denied:
        fail("LEARNING_NATIVE_QUEUE_CHANGED")
    other=sft if preferred.get("objective")=="decision-v1" else decision
    return other[0] if other else None


def project_native_teacher_formal_row(stored,context,model_format,proof,native):
    """Bind native text without requiring the verifier to retype the answer."""
    if native is None or not isinstance(proof,dict):
        fail("LEARNING_PUBLIC_TEACHER_ORIGINAL_UNAVAILABLE")
    required={"purpose","base_revision","tokenizer_sha256","template_sha256"}
    if not isinstance(model_format,dict) or set(model_format)!=required:
        fail("LEARNING_PUBLIC_TEACHER_MODEL_FORMAT_INVALID")
    record=stored["metadata"]
    model=context["source_binding"]["target_model"]
    messages=native["payload"]["messages"]
    row={"schema":"debugai.teacher-training-candidate/v2","source_asset_id":record["learning_asset_id"],
         "source_sha256":record["source_sha256"],"case_id":record["case_id"],
         "scenario_group":record["example_group_id"],"dataset_version":context["dataset_version"],
         "dataset_split":record["provenance"]["kind"],"student_model":model,
         "teacher_model":native["payload"]["teacher_model"],"provenance":"public_teacher_original_verified",
         "record_kind":"NATIVE_TEACHER_PAIR","native_source":native["source_locator"],
         "rights_decision_ref":context["rights_decision_ref"],"verifier_digest":proof.get("evidence_sha256"),
         **model_format,"messages":messages,"assistant_targets":[1],
         "prompt_digest":sha(_dump(messages[:1]).encode()),"output_digest":sha(_dump(messages[1:]).encode())}
    row["example_digest"]=sha(_dump(row).encode())
    return row


def _bind_native_teacher_formal_row(stored,row,native):
    """Exact original binding; the independent owner still supplies PASS."""
    pointer=stored["local_review_only"]
    if native is None:
        fail("LEARNING_PUBLIC_TEACHER_ORIGINAL_UNAVAILABLE")
    if (row.get("provenance")!="public_teacher_original_verified"
            or row.get("record_kind")!="NATIVE_TEACHER_PAIR"
            or row.get("native_source")!=native["source_locator"]
            or row.get("native_source")!=pointer["native_source"]
            or row.get("teacher_model")!=native["payload"]["teacher_model"]
            or row.get("messages")!=native["payload"]["messages"]
            or row.get("assistant_targets")!=[1]
            or row.get("prompt_digest")!=sha(_dump(row["messages"][:1]).encode())
            or row.get("output_digest")!=sha(_dump(row["messages"][1:]).encode())):
        fail("LEARNING_PUBLIC_TEACHER_ORIGINAL_BINDING")


def read_authorized_verified_batch(root: Path, *, dataset_version, asset_ids, target_model,
                                   evaluation_snapshot_sha256, policy_revision,
                                   read_rights, read_verified_row, normalize_rows, dev_holdout_digest=None, full_replay=None, teacher_only=False):
    """Private owner-side reader for Core's existing formal worker contract.

    Callbacks must be composed by the existing authenticated rights and
    independent verification owners and the pinned Core trainer adapter.
    This function is not a public endpoint, rights issuer, or verifier.
    Caller dictionaries, registration flags and teacher assertions alone
    cannot supply a batch. No evaluation payload is returned.
    """
    import time
    from learning_asset_contract import validate_rights_readback_shape
    from learning_asset_original_intake import excluded_digests
    if not all(callable(x) for x in (read_rights, read_verified_row, normalize_rows)):
        fail("LEARNING_FORMAL_OWNER_NOT_CONNECTED")
    _id(dataset_version)
    _id(policy_revision)
    if dev_holdout_digest is not None and (not isinstance(dev_holdout_digest,str) or not re.fullmatch(r"[a-f0-9]{64}",dev_holdout_digest)):
        fail("LEARNING_FORMAL_DEV_BINDING")
    if target_model not in ("Qwen/Qwen3.5-4B","Qwen/Qwen2.5-Coder-7B-Instruct"):
        fail("LEARNING_FORMAL_TARGET_MODEL_INVALID")
    if not isinstance(evaluation_snapshot_sha256,str) or not re.fullmatch(r"[a-f0-9]{64}",evaluation_snapshot_sha256):
        fail("LEARNING_FORMAL_EVALUATION_SNAPSHOT_INVALID")
    if not isinstance(asset_ids,(list,tuple)) or not asset_ids:
        fail("LEARNING_STORE_BATCH_IDS_INVALID")
    ids=tuple(asset_ids)
    for aid in ids:_id(aid)
    if len(set(ids))!=len(ids):fail("LEARNING_STORE_BATCH_DUPLICATE_ID")
    # Existing database only. The snapshot and consumption metadata are
    # derived state; the original archives and asset rows are untouched.
    _db_path(root,False)
    db=_connect(root,create=True)
    try:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='formal_training_consumptions'").fetchone() and db.execute("SELECT 1 FROM formal_training_consumptions WHERE version=?",(dataset_version,)).fetchone():
            fail("LEARNING_FORMAL_BATCH_ALREADY_CONSUMED")
        exclusion=excluded_digests();wanted=set(ids)
        records={};lines={};all_records=[];fingerprints=set()
        def collect(manifest,rows,digest):
            all_records.extend(rows)
            records.update((r["learning_asset_id"],r) for r in rows if r["learning_asset_id"] in wanted)
        def capture(record,line):
            aid=record["learning_asset_id"]
            if aid in wanted:lines[aid]=line
        _audit_all(db,collect,active_only=True,on_train_row=capture,on_dev_fingerprints=fingerprints.update)
        _snapshot_candidate_groups(db,verified_records=all_records)
        from learning_asset_public_intake import read_native_registered_pairs, NATIVE_PAIR_PROVENANCE
        native=read_native_registered_pairs(root,{aid:_json(lines[aid]) for aid in ids if aid in lines})
        rows=[];rights=[];proofs=[];identities=set();families=set()
        for aid in ids:
            stored=_candidate_from_snapshot(db,aid,True,lines,records)
            record=stored["metadata"]
            review=_project_original_review(stored,aid)
            binding=rights_readback_binding(record,purpose="local_learning",target_model=target_model)
            identity=(record["case_id"],record["example_group_id"],record["source_sha256"])
            for key,value in zip(("case","group","source"),identity):
                if (key,value) in identities:fail("LEARNING_FORMAL_DUPLICATE_SELECTION")
                identities.add((key,value))
            decision=read_rights(binding)
            validate_rights_readback_shape(record,decision,purpose="local_learning",
                                           target_model=target_model,now=int(time.time()))
            decision=_json(_dump(decision).encode())
            # The independent owner supplies the complete verified trainer
            # row, not an expected-answer field copied from an original.
            context={"source_binding":binding,"review_sha256":review["review_sha256"],
                     "dataset_version":dataset_version,"policy_revision":policy_revision,
                     "evaluation_snapshot_sha256":evaluation_snapshot_sha256,
                     "rights_decision_ref":decision["receipt_id"]}
            result=read_verified_row(context,review)
            if not isinstance(result,dict) or set(result) not in ({"row","receipt"},{"model_format","receipt"}):
                fail("LEARNING_FORMAL_VERIFICATION_NOT_CONNECTED")
            # Existing owner may use the deterministic projection instead of
            # copying the answer and its evidence into a second manual row.
            proof=result["receipt"]
            if "row" in result:
                row=result["row"]
            elif aid in native:
                row=project_native_teacher_formal_row(stored,context,result["model_format"],proof,native[aid])
            else:
                row=project_case_teacher_formal_row(stored,context,result["model_format"])
            if not isinstance(row,dict) or not isinstance(proof,dict):
                fail("LEARNING_FORMAL_VERIFICATION_INVALID")
            required={"schema","binding","owner_id","family_id","example_digest","evidence_sha256","decision","receipt_sha256"}
            if set(proof)!=required or proof["schema"]!="gace.kb.independent-training-readback.v1" or proof["binding"]!=context or proof["decision"]!="PASS":
                fail("LEARNING_FORMAL_VERIFICATION_INVALID")
            for key in ("owner_id","family_id"):_id(proof[key])
            if proof["owner_id"] in ("self","anonymous","teacher_model",target_model, "deepseek"):
                fail("LEARNING_FORMAL_VERIFIER_NOT_INDEPENDENT")
            for key in ("example_digest","evidence_sha256","receipt_sha256"):
                if not isinstance(proof[key],str) or not re.fullmatch(r"[a-f0-9]{64}",proof[key]):
                    fail("LEARNING_FORMAL_VERIFICATION_INVALID")
            if sha(_dump({k:v for k,v in proof.items() if k!="receipt_sha256"}).encode())!=proof["receipt_sha256"]:
                fail("LEARNING_FORMAL_VERIFICATION_HASH")
            if proof["family_id"] in families:fail("LEARNING_FORMAL_DUPLICATE_FAMILY")
            families.add(proof["family_id"])
            expected={"schema":"debugai.teacher-training-candidate/v2","source_asset_id":aid,
                      "source_sha256":record["source_sha256"],"case_id":record["case_id"],
                      "scenario_group":record["example_group_id"],"dataset_version":dataset_version,
                      "student_model":target_model,"dataset_split":record["provenance"]["kind"],
                      "rights_decision_ref":decision["receipt_id"],"verifier_digest":proof["evidence_sha256"],
                      "example_digest":proof["example_digest"]}
            if any(row.get(k)!=v for k,v in expected.items()):
                fail("LEARNING_FORMAL_TRAINER_BINDING_MISMATCH")
            if sha(_dump({k:v for k,v in row.items() if k!="example_digest"}).encode())!=row["example_digest"]:
                fail("LEARNING_FORMAL_TRAINER_HASH")
            if row.get("teacher_model") is None and ("teacher_model" not in row or row.get("provenance")!="local_independently_verified"):
                fail("LEARNING_FORMAL_TRAINER_PROVENANCE")
            if stored["local_review_only"].get("provenance")==NATIVE_PAIR_PROVENANCE:
                _bind_native_teacher_formal_row(stored,row,native.get(aid))
            else:
                if row.get("provenance")=="public_teacher_original_verified" or (row.get("teacher_model") is not None and row.get("teacher_model")!="deepseek/deepseek-v4.1-flash-1017"):
                    fail("LEARNING_FORMAL_TRAINER_PROVENANCE")
                _bind_case_teacher_formal_row(stored,row)
            _check_dev_label_leak(row.get("messages",[]),fingerprints)
            rows.append(_json(_dump(row).encode()));rights.append(decision);proofs.append(_json(_dump(proof).encode()))
        # The pinned existing Core adapter computes its own canonical
        # normalized examples. Core also independently recomputes this digest
        # before allocation and immediately before running the optimizer.
        normalized=normalize_rows(_json(_dump(rows).encode()),target_model)
        if not isinstance(normalized,list) or len(normalized)!=len(rows):
            fail("LEARNING_FORMAL_NORMALIZER_INVALID")
        for item,row in zip(normalized,rows):
            if not isinstance(item,(list,tuple)) or len(item)!=4 or item[0]!=row["case_id"] or item[1]!=row["example_digest"] or item[2]!=row["messages"]:
                fail("LEARNING_FORMAL_NORMALIZER_BINDING")
        if excluded_digests()!=exclusion:fail("LEARNING_STORE_EXCLUSION_POLICY_CHANGED")
        # Re-read grants after verification; a revocation or changed receipt
        # is not masked by a previously successful snapshot.
        for decision in rights:
            current=read_rights(decision["binding"])
            if current!=decision:fail("LEARNING_FORMAL_RIGHTS_CHANGED")
            validate_rights_readback_shape(records[decision["binding"]["asset_id"]],current,
                purpose="local_learning",target_model=target_model,now=int(time.time()))
        body={"dataset_version":dataset_version,"dataset_digest":sha(_dump(normalized).encode()),
              "rights_receipt_sha256":sha(_dump(rights).encode()),"rows":rows}
        snapshot={"dataset_version":dataset_version,"asset_ids":list(ids),"target_model":target_model,
                  "evaluation_snapshot_sha256":evaluation_snapshot_sha256,"policy_revision":policy_revision,
                  "dataset_digest":body["dataset_digest"],"rights_receipt_sha256":body["rights_receipt_sha256"],
                  "verification_receipts":[p["receipt_sha256"] for p in proofs],
                  "row_digests":[r["example_digest"] for r in rows],
                  "exclusion_policy_sha256":sha(_dump(sorted(exclusion)).encode())}
        if dev_holdout_digest is not None:
            snapshot["dev_holdout_digest"]=dev_holdout_digest
        # Version-specific row digests include dataset_version; replay
        # identity instead uses the independently verified source and examples.
        logical_rows=sorted((_dump({"source_sha256":r["source_sha256"],"case_id":r["case_id"],
            "scenario_group":r["scenario_group"],"dataset_split":r["dataset_split"],
            "messages":r["messages"]}) for r in rows))
        snapshot["logical_batch_digest"]=sha(_dump({"target_model":target_model,"rows":logical_rows}).encode())
        snapshot["stable_asset_identities"]=sorted(stable_asset_identity(records[aid]) for aid in ids)
        if full_replay is not None:
            snapshot["full_replay"]=_json(_dump(full_replay).encode())
            if not isinstance(full_replay,dict) or "dataset_version" not in full_replay:
                fail("LEARNING_FORMAL_REPLAY_BINDING")
            parent=_formal_snapshot(db,full_replay["dataset_version"])
            snapshot["full_replay_stable_identities"]=sorted(stable_asset_identity(records[aid])
                for aid in parent.get("asset_ids",[]) if aid in records)
        retained=_assert_batch_not_previously_consumed(db,snapshot,verified_records={r["learning_asset_id"]:r for r in all_records})
        if teacher_only:
            replay_ids=_teacher_replay_retained(rows,retained)
            if replay_ids and any(row.get("teacher_model") is None for row in rows):
                # Only mixed replay needs this additional owner readback.
                # All-teacher and non-replay batches remain compatible with
                # the prior Core response shape.
                body["retained_replay_asset_ids"]=replay_ids
        db.execute("CREATE TABLE IF NOT EXISTS formal_training_snapshots(version TEXT PRIMARY KEY, snapshot_sha TEXT NOT NULL, metadata TEXT NOT NULL)")
        prior=db.execute("SELECT snapshot_sha,metadata FROM formal_training_snapshots WHERE version=?",(dataset_version,)).fetchone()
        # Read legacy versions without changing their immutable metadata.
        if prior is not None:
            old=_formal_snapshot(db,dataset_version)
            if "logical_batch_digest" not in old:snapshot.pop("logical_batch_digest")
            if "stable_asset_identities" not in old:snapshot.pop("stable_asset_identities")
        raw=_dump(snapshot)
        expected=(sha(raw.encode()),raw)
        if prior is None:
            db.execute("INSERT INTO formal_training_snapshots(version,snapshot_sha,metadata) VALUES(?,?,?)",(dataset_version,*expected))
        elif prior!=expected:
            fail("LEARNING_FORMAL_SNAPSHOT_CONFLICT")
        db.commit()
        return body
    finally:
        db.close()


def get_candidate(root: Path, asset_id: str, *, include_local_review_payload=False):
    """Local candidate readback. Evaluation records are never returned by this entrypoint."""
    return get_candidate_batch(root, [asset_id], include_local_review_payload=include_local_review_payload)[0]


def get_training_input(root: Path, asset_id: str):
    """Read the local-only, label-free candidate input for DebugAI trainingPacket.

    This is a data projection, never an execution or external-transmission grant.
    Preference labels and held-out answers are deliberately not accessible here.
    """
    return _read_candidate_batch(root,[asset_id],projector=_project_legacy_training_input)[0]


def _project_legacy_training_input(stored, asset_id):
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
    result = {k: row[k] for k in fields}
    _check_review_text(result, row)
    return result



_REVIEW_LABEL_KEYS = REVIEW_LABEL_FIELDS

# Explicit label markers and literal copied targets are conservative review
# holds, not a semantic or independent quality verdict.
_REVIEW_TEXT_MARKER = re.compile(
    r'(?im)(?:^|[\n\r;；{,])\s*["\x27]?\s*'
    r'(?:expected[\s_-]+(?:answer|decision|recovery|output)|'
    r'answer[\s_-]+key|ground[\s_-]+truth|gold[\s_-]+label|'
    r'reference[\s_-]+solution|scoring[\s_-]+rubric|'
    r'teacher[\s_-]+(?:answer|output)|正解|模範解答|採点基準|評価用正解)'
    r'\s*["\x27]?\s*[:：=]\s*\S'
)

_text_values = iter_review_text
_normalize_review_text = normalize_review_text


def _check_dev_label_leak(projected, fingerprints):
    if not fingerprints:
        return
    short={full for length,prefix,full in fingerprints if length<24}
    prefixes={}
    for length,prefix,full in fingerprints:
        if length>=24:
            prefixes.setdefault(prefix,set()).add((length,full))
    for value in _text_values(projected):
        text=_normalize_review_text(value)
        if len(text)<24 and sha(text.encode()) in short:
            fail("LEARNING_REVIEW_DEV_LABEL_COPY")
        if not prefixes:
            continue
        for offset in range(max(0,len(text)-23)):
            matches=prefixes.get(sha(text[offset:offset+24].encode()))
            if matches and any(offset+length<=len(text) and sha(text[offset:offset+length].encode())==full for length,full in matches):
                fail("LEARNING_REVIEW_DEV_LABEL_COPY")


def _check_review_text(projected, original):
    """Hold explicit answer markers and copied target spans in free text.

    Never return the target or matching fragment in a failure. Short/common
    targets and semantic paraphrases need independent review; this check alone
    cannot establish label-free quality or permission to execute.
    """
    target_keys = _REVIEW_LABEL_KEYS | {
        "expected_answer","eval_expected_answer","eval_rubric","scoring_rubric",
        "teacher_answer","reference_solution","gold_label","answer_key",
        "teacher_generated_answer","teacher_response","expected_output"
    }
    targets=set()
    for key,value in original.items():
        if key.casefold() in target_keys:
            for text in _text_values(value):
                normalized=_normalize_review_text(text)
                if len(normalized)>=24:
                    targets.add(normalized)
    for text in _text_values(projected):
        if _REVIEW_TEXT_MARKER.search(text):
            fail("LEARNING_REVIEW_FREE_TEXT_LABEL")
        normalized=_normalize_review_text(text)
        if any(target in normalized for target in targets):
            fail("LEARNING_REVIEW_COPIED_TARGET")

def _check_review_evidence(value):
    if isinstance(value,dict):
        for key,item in value.items():
            if key.casefold() in _REVIEW_LABEL_KEYS:
                fail("LEARNING_REVIEW_NESTED_LABEL")
            _check_review_evidence(item)
    elif isinstance(value,list):
        for item in value:
            _check_review_evidence(item)

def _project_original_review(stored, asset_id):
    """Candidate input, never a trusted right or independent acceptance."""
    from learning_asset_original_intake import excluded_digests
    m,row=stored["metadata"],stored["local_review_only"]
    p=m["provenance"]
    if (m["learning_asset_id"]!=asset_id or m["case_id"]!=row.get("id")
        or m["split"]!="train" or m["verification_state"]!="candidate"
        or p["origin"]!="owner_original_upload" or p["archive_sha256"] in excluded_digests()
        or p["kind"] not in ("sft","recovery") or m["example_group_id"]!="prompt:"+p["prompt_sha256"]
        or not all(re.fullmatch("[a-f0-9]{64}",x) for x in (m["source_sha256"],p["archive_sha256"],p["prompt_sha256"]))):
        fail("LEARNING_ORIGINAL_REVIEW_METADATA_INVALID")
    data={}
    for key in ("instruction","context"):
        value=row.get(key)
        if not isinstance(value,str) or (not value.strip() and not (key=="context" and value=="" and row.get("provenance")=="public_teacher_native_reference")):
            fail("LEARNING_ORIGINAL_REVIEW_FIELD_INVALID")
        data[key]=value
    if sha(_prompt(data["instruction"]).encode())!=p["prompt_sha256"]:
        fail("LEARNING_ORIGINAL_REVIEW_PROMPT_MISMATCH")
    if "evidence" in row:
        if not isinstance(row["evidence"],(str,list,dict)):
            fail("LEARNING_ORIGINAL_REVIEW_EVIDENCE_INVALID")
        _check_review_evidence(row["evidence"])
        data["evidence"]=row["evidence"]
    if p["kind"]=="recovery":
        for key in ("failure_mode","failed_action","failure_signal"):
            if key in row:
                if not isinstance(row[key],str):
                    fail("LEARNING_ORIGINAL_REVIEW_FIELD_INVALID")
                data[key]=row[key]
    _check_review_text(data,row)
    body={"schema":"gace.kb.original-candidate-review-input.v1","asset_id":asset_id,"case_id":m["case_id"],"dataset_version":m["dataset_version"],"source_sha256":m["source_sha256"],"archive_sha256":p["archive_sha256"],"example_group_id":m["example_group_id"],"kind":p["kind"],"review_input":data,"authority":"CANDIDATE_REVIEW_ONLY","execution_authorized":False}
    return {**body,"review_sha256":sha(json.dumps(body,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False).encode())}

def get_original_review_batch(root: Path, asset_ids):
    """One audited local snapshot; no trainer or teacher authorization."""
    return _read_candidate_batch(root,asset_ids,projector=_project_original_review)


def read_reusable_learning_candidates(root: Path, *, knowledge_ids=None, expected_snapshot_sha256=None):
    """Existing ACTIVE KB source references; no training or teacher grant."""
    from learning_asset_reusable_evidence import read_active_learning_candidates
    return read_active_learning_candidates(root,knowledge_ids=knowledge_ids,expected_snapshot_sha256=expected_snapshot_sha256)


def read_reusable_case_evidence(root: Path, *, case_ids=None, include_local_review_payload=False, expected_snapshot_sha256=None):
    """Existing ACTIVE KB case references; no training or teacher grant."""
    from learning_asset_reusable_evidence import read_active_case_evidence
    return read_active_case_evidence(root,case_ids=case_ids,include_local_review_payload=include_local_review_payload,expected_snapshot_sha256=expected_snapshot_sha256)


def review_initial_selection(root: Path, receipt):
    """Existing selection readback; candidate family and rights-binding triage only."""
    from learning_asset_family_review import review_initial_selection as review
    return review(root,receipt)


def review_candidate_families(root: Path, asset_ids):
    """General candidate-family review; no training grant or evaluation output."""
    from learning_asset_family_review import review_candidate_families as review
    return review(root,asset_ids)


def audit_excluded_history(root: Path):
    """Inspect excluded archives independently; never return original content.

    Whole-database structural damage is still fatal. A damaged excluded
    archive is reported as quarantined, not as a successful full verification.
    """
    from learning_asset_original_intake import excluded_digests
    db = _connect(root)
    try:
        db.execute("BEGIN")
        _check_store_structure(db)
        excluded=tuple(sorted(excluded_digests()))
        reports=[]
        for version,digest,raw in db.execute(
                "SELECT version,archive_sha,archive FROM datasets WHERE archive_sha IN ("+
                ",".join("?" for _ in excluded)+") ORDER BY version",excluded):
            body={"dataset_version":version,"expected_sha256":digest,
                  "actual_sha256":sha(raw),"records":db.execute(
                  "SELECT COUNT(*) FROM assets WHERE version=?",(version,)).fetchone()[0]}
            try:
                manifest,records=inspect_bundle(raw,digest)
                if manifest["version"]!=version:
                    fail("LEARNING_STORE_VERSION_MISMATCH")
                _validate_ledger(db,version,digest,raw,manifest,records)
            except LearningAssetContractError as exc:
                body.update(status="QUARANTINED_DAMAGED",error=str(exc))
            else:
                body.update(status="VERIFIED_EXCLUDED")
            reports.append(body)
        return {"status":"DAMAGED_HISTORY" if any(r["status"]=="QUARANTINED_DAMAGED" for r in reports) else "PASS",
                "datasets":reports,"execution_authorized":False}
    finally:
        db.close()


def _backup_for_history_repair(root,backup_path,version,digest,damaged,manifest,records):
    """Create an exclusive, independently checked SQLite backup of the live state.

    The caller holds BEGIN IMMEDIATE on the writer, preventing a different
    writer from changing the state between backup and repair.
    """
    live=_db_path(root,False)
    parent=_real_dir(backup_path.parent)
    # Keep the repair backup inside the existing learning data boundary.
    # No overwrite, symlinks, or new runtime store.
    if parent!=live.parent or not backup_path.name.endswith(".sqlite3") or backup_path.name==live.name:
        fail("LEARNING_HISTORY_BACKUP_PATH_INVALID")
    backup=parent/backup_path.name
    flags=os.O_CREAT|os.O_EXCL|os.O_WRONLY|getattr(os,"O_NOFOLLOW",0)|getattr(os,"O_BINARY",0)
    fd=os.open(backup,flags,0o600)
    os.close(fd)
    reader=_connect(root)
    destination=None
    try:
        destination=sqlite3.connect(backup)
        reader.backup(destination)
        _check_store_structure(destination)
        _validate_ledger(destination,version,digest,damaged,manifest,records)
    finally:
        if destination is not None:
            destination.close()
        reader.close()
    with backup.open("rb") as f:
        return hashlib.file_digest(f,"sha256").hexdigest()


def restore_excluded_archive(root: Path, source: Path, expected_sha: str, backup_path: Path):
    """Restore only the exact excluded original archive, preserving quarantine.

    A caller must use the existing local operator boundary and provide the
    original file plus a new backup filename. This cannot repair arbitrary
    metadata or database damage, admit candidates, or modify active archives.
    """
    from learning_asset_original_intake import excluded_digests
    if expected_sha not in excluded_digests():
        fail("LEARNING_HISTORY_RESTORE_NOT_EXCLUDED")
    raw=_read_regular_bytes(source,MAX_ORIGIN_BYTES)
    if sha(raw)!=expected_sha:
        fail("LEARNING_HISTORY_RESTORE_ORIGINAL_HASH_MISMATCH")
    manifest,records=inspect_bundle(raw,expected_sha)
    version=manifest["version"]
    _db_path(root,False)
    db=_connect(root,True)
    try:
        db.execute("BEGIN IMMEDIATE")
        # Do not mask structure damage or damage to active archives.
        _audit_all(db,active_only=True)
        row=db.execute("SELECT archive_sha,archive FROM datasets WHERE version=?",(version,)).fetchone()
        if row is None or row[0]!=expected_sha:
            fail("LEARNING_HISTORY_RESTORE_TARGET_MISMATCH")
        damaged=row[1]
        # Bind the preserved metadata/index to the verified original before
        # any repair; only the archive BLOB may differ.
        _validate_ledger(db,version,expected_sha,damaged,manifest,records)
        if damaged==raw:
            db.execute("COMMIT")
            return {"status":"ALREADY_HEALTHY","dataset_version":version,"archive_sha256":expected_sha,"excluded":True}
        damaged_sha=sha(damaged)
        backup_sha=_backup_for_history_repair(root,backup_path,version,expected_sha,damaged,manifest,records)
        changed=db.execute("UPDATE datasets SET archive=? WHERE version=? AND archive_sha=? AND archive=?",
                           (raw,version,expected_sha,damaged))
        if changed.rowcount!=1:
            fail("LEARNING_HISTORY_RESTORE_TARGET_CHANGED")
        _validate_ledger(db,version,expected_sha,raw,manifest,records)
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
    finally:
        db.close()
    check=_connect(root)
    try:
        check.execute("BEGIN")
        _check_store_structure(check)
        _validate_ledger(check,version,expected_sha,raw,manifest,records)
    finally:
        check.close()
    return {"status":"RESTORED_EXCLUDED","dataset_version":version,"archive_sha256":expected_sha,
            "damaged_sha256":damaged_sha,"backup_sha256":backup_sha,"excluded":True,
            "records":len(records),"execution_authorized":False}


def verify(root: Path):
    db = _connect(root)
    try:
        db.execute("BEGIN")
        result = []
        _audit_all(db, lambda manifest,records,digest: result.append(_summary(manifest,records,digest,"VERIFIED")))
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
    manifest = sub.add_parser("register-manifest")
    manifest.add_argument("--manifest",required=True,type=Path)
    manifest.add_argument("--sha256",required=True)
    get = sub.add_parser("get")
    get.add_argument("--id", required=True)
    get.add_argument("--view", choices=("metadata", "training-input"), default="metadata")
    sub.add_parser("verify")
    sub.add_parser("audit-excluded-history")
    restore = sub.add_parser("restore-excluded-archive")
    restore.add_argument("--archive", required=True, type=Path)
    restore.add_argument("--sha256", required=True)
    restore.add_argument("--backup", required=True, type=Path)
    sub.add_parser("list-reusable-case-evidence")
    reusable = sub.add_parser("list-reusable-learning-candidates")
    reusable.add_argument("--knowledge-id", action="append")
    reusable.add_argument("--snapshot-sha256")
    family = sub.add_parser("review-candidate-families")
    family.add_argument("--id", action="append", required=True)
    gate = sub.add_parser("audit-dataset-gate")
    gate.add_argument("--target-model", required=True)
    args = parser.parse_args()
    try:
        if args.action == "register":
            result = register(args.kb_root,args.archive,args.sha256)
        elif args.action == "register-manifest":
            result = register_original_manifest(args.kb_root,args.manifest,args.sha256)
        elif args.action == "get":
            result = (get_training_input(args.kb_root,args.id) if args.view == "training-input"
                      else get_candidate(args.kb_root,args.id))
        elif args.action == "audit-excluded-history":
            result = audit_excluded_history(args.kb_root)
        elif args.action == "restore-excluded-archive":
            result = restore_excluded_archive(args.kb_root,args.archive,args.sha256,args.backup)
        elif args.action == "list-reusable-case-evidence":
            result=read_reusable_case_evidence(args.kb_root)
        elif args.action == "list-reusable-learning-candidates":
            result=read_reusable_learning_candidates(args.kb_root,knowledge_ids=args.knowledge_id,expected_snapshot_sha256=args.snapshot_sha256)
        elif args.action == "review-candidate-families":
            result = review_candidate_families(args.kb_root,args.id)
        elif args.action == "audit-dataset-gate":
            result = audit_dataset_gate(args.kb_root,args.target_model)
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
