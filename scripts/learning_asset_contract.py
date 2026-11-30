#!/usr/bin/env python3
"""Isolated learning-asset contract for G-ACE Dev KB (scratch).

Shape validation (``validate_learning_asset_record``) is separate from execution
permission. While the rights ledger readback is not wired, every execution gate
raises ``LEARNING_RIGHTS_CONFIRMATION_NOT_CONNECTED`` (caller-supplied dicts are
not trusted — including ``trusted_readback: true``).

Public Git export is disabled. ``bind_origin_bytes_in_bundle`` is pre-intake origin
byte SHA hygiene only (not formal host intake).

See ``docs/SCRATCH_FORMAL_PATCH_PROPOSAL.md`` for future ``gace.rights-confirmation.v1``
( not connected in this module ).
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "gace.learning-asset-record.v1"
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,191}$")
ALLOWED_SPLITS = {"train", "eval", "holdout"}
ALLOWED_RECORD_VERIFICATION = {"candidate"}
ALLOWED_RIGHTS_CLASS = {"internal_only", "partner_restricted", "public_redistributable"}
ALLOWED_TRANSMISSION = {"allowed", "denied", "unknown"}
ALLOWED_LOCAL_LEARNING = {"allowed", "denied", "unknown"}
ARTIFACT_ROLES = {"origin_bytes", "teacher_output", "execution_result"}
RIGHTS_LEDGER_READBACK_CONNECTED = False

MAX_ORIGIN_BYTES = 32 * 1024 * 1024

SENSITIVE_FIELD_NAMES = frozenset(
    {
        "teacher_answer",
        "teacher_generated_answer",
        "teacher_text",
        "teacher_response",
        "eval_rubric",
        "eval_expected_answer",
        "expected_answer",
        "gold_label",
        "scoring_rubric",
        "answer_key",
        "reference_solution",
    },
)

# Target/rubric fields in the existing original and audited-bundle formats.
# These are projection holds, not an authority to inspect FINAL holdout.
REVIEW_LABEL_FIELDS = SENSITIVE_FIELD_NAMES | {
    "expected_decision","expected_recovery","expected_output","action_plan",
    "preferred_action","dispreferred_action","correction","verification",
    "completion_criteria","teacher_output","target","answer","messages",
    "assistant","chosen","rejected","ground_truth","evaluation_points",
    "evaluation_focus","incorrect_action","model_selection","tool_selection",
    "reference_answer","teacher_output"
}

def iter_review_text(value):
    if isinstance(value,str):
        yield value
    elif isinstance(value,dict):
        for child in value.values():
            yield from iter_review_text(child)
    elif isinstance(value,list):
        for child in value:
            yield from iter_review_text(child)

def normalize_review_text(value):
    import unicodedata
    return " ".join(unicodedata.normalize("NFKC",value).casefold().split())

def dev_label_fingerprints(row):
    """Local DEV only: no answer text or evaluation identity in the result.

    Match complete normalized target strings of >=24 characters in free
    text; short strings of >=8 characters only as a whole projected value.
    Very short labels, partial copies and semantic paraphrases require
    independent review. Fingerprints stay in one local audit transaction.
    """
    def targets(value):
        if isinstance(value,dict):
            for key,child in value.items():
                if key.casefold() in REVIEW_LABEL_FIELDS:
                    yield from iter_review_text(child)
                else:
                    yield from targets(child)
        elif isinstance(value,list):
            for child in value:
                yield from targets(child)
    def digest(s):
        return hashlib.sha256(s.encode()).hexdigest()
    out=set()
    for label in targets(row):
        text=normalize_review_text(label)
        if len(text)>=8:
            out.add((len(text),digest(text[:24]),digest(text)))
    return out


SEARCH_METADATA_FORBIDDEN = SENSITIVE_FIELD_NAMES | {
    "verification_attestation",
    "internal_path",
    "source_path",
}

UNTRUSTED_EVIDENCE_REF_PREFIXES = ("evidence://untrusted/", "fake://", "local://unverified/")


class LearningAssetContractError(Exception):
    """Fail closed; message codes are safe for logs (no paths)."""


def _require_dict(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise LearningAssetContractError(f"{label}_NOT_OBJECT")
    return value


def _assert_no_sensitive_payload(record: dict[str, Any]) -> None:
    _walk_for_sensitive_keys(record)


def _walk_for_sensitive_keys(value: Any) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if key in SENSITIVE_FIELD_NAMES and child not in (None, "", [], {}):
                raise LearningAssetContractError("LEARNING_ASSET_SENSITIVE_NESTED_FORBIDDEN")
            _walk_for_sensitive_keys(child)
    elif isinstance(value, list):
        for child in value:
            _walk_for_sensitive_keys(child)


def _reject_untrusted_attestation_fields(record: dict[str, Any]) -> None:
    if "verification_attestation" in record and record["verification_attestation"] not in (None, {}, []):
        att = record["verification_attestation"]
        if isinstance(att, dict):
            result = str(att.get("result") or "").strip().lower()
            if result == "fail":
                raise LearningAssetContractError("LEARNING_ASSET_ATTESTATION_RESULT_FAIL")
            target = str(att.get("target_sha256") or "").lower()
            source = str(record.get("source_sha256") or "").lower()
            if target and source and target == source:
                raise LearningAssetContractError("LEARNING_ASSET_ATTESTATION_REUSED_SOURCE_SHA")
            evidence_ref = str(att.get("evidence_ref") or "")
            verifier_id = str(att.get("verifier_id") or "")
            if any(evidence_ref.startswith(p) for p in UNTRUSTED_EVIDENCE_REF_PREFIXES):
                raise LearningAssetContractError("LEARNING_ASSET_ATTESTATION_EVIDENCE_UNTRUSTED")
            if verifier_id in ("", "anonymous", "self", "teacher_model"):
                raise LearningAssetContractError("LEARNING_ASSET_ATTESTATION_VERIFIER_UNTRUSTED")
        raise LearningAssetContractError("LEARNING_ASSET_ATTESTATION_UNTRUSTED_EXTERNAL")


def _validate_rights_shape(record: dict[str, Any]) -> dict[str, Any]:
    rights = _require_dict(record.get("rights"), "LEARNING_ASSET_RIGHTS")
    classification = str(rights.get("classification") or "")
    if classification not in ALLOWED_RIGHTS_CLASS:
        raise LearningAssetContractError("LEARNING_ASSET_RIGHTS_CLASS_UNKNOWN")
    transmission = str(rights.get("external_transmission") or "unknown")
    if transmission not in ALLOWED_TRANSMISSION:
        raise LearningAssetContractError("LEARNING_ASSET_TRANSMISSION_INVALID")
    local_learning = str(rights.get("local_learning") or "unknown")
    if local_learning not in ALLOWED_LOCAL_LEARNING:
        raise LearningAssetContractError("LEARNING_ASSET_LOCAL_LEARNING_INVALID")
    if classification == "internal_only" and rights.get("public_git_export") == "explicitly_allowed":
        raise LearningAssetContractError("LEARNING_ASSET_RIGHTS_PUBLIC_EXPORT_CONFLICT")
    if rights.get("public_git_export") not in (None, "denied", "explicitly_allowed"):
        raise LearningAssetContractError("LEARNING_ASSET_PUBLIC_EXPORT_FLAG_INVALID")
    return rights


def _validate_artifact_refs(record: dict[str, Any]) -> None:
    refs = record.get("artifact_refs")
    if refs is None:
        return
    if not isinstance(refs, list) or not refs:
        raise LearningAssetContractError("LEARNING_ASSET_ARTIFACT_REFS_INVALID")
    source_sha = str(record["source_sha256"]).lower()
    seen_ids: set[str] = set()
    for item in refs:
        if not isinstance(item, dict):
            raise LearningAssetContractError("LEARNING_ASSET_ARTIFACT_REF_ENTRY_INVALID")
        artifact_id = str(item.get("artifact_id") or "")
        role = str(item.get("role") or "")
        sha = str(item.get("sha256") or "")
        if not ID_RE.fullmatch(artifact_id):
            raise LearningAssetContractError("LEARNING_ASSET_ARTIFACT_ID_INVALID")
        if role not in ARTIFACT_ROLES:
            raise LearningAssetContractError("LEARNING_ASSET_ARTIFACT_ROLE_INVALID")
        if not SHA256_RE.fullmatch(sha):
            raise LearningAssetContractError("LEARNING_ASSET_ARTIFACT_SHA_INVALID")
        if artifact_id in seen_ids:
            raise LearningAssetContractError("LEARNING_BUNDLE_DUPLICATE_ARTIFACT_ID")
        seen_ids.add(artifact_id)
        if role != "origin_bytes" and sha.lower() == source_sha:
            raise LearningAssetContractError("LEARNING_ASSET_ARTIFACT_SHA_REUSED_SOURCE")
    origin = record.get("origin_ref")
    if origin is not None:
        od = _require_dict(origin, "LEARNING_ASSET_ORIGIN_REF")
        if str(od.get("sha256") or "").lower() != source_sha:
            raise LearningAssetContractError("LEARNING_ASSET_ORIGIN_SHA_MISMATCH")


def evaluation_purpose(record):
    """Classify evaluation candidates, never accept an independent owner.

    Existing eval rows may be reviewed as DEV candidates; historical holdout
    rows without a declaration are unassigned, never presumed FINAL.
    """
    provenance=record.get("provenance") or {}
    declared=provenance.get("evaluation_purpose")
    owner=provenance.get("evaluation_owner_ref")
    split=record.get("split")
    if "evaluation_purpose" in provenance or "evaluation_owner_ref" in provenance:
        allowed={"eval":("DEV",),"holdout":("ADOPTION","FINAL")}.get(split,())
        if declared not in allowed or not isinstance(owner,str) or not ID_RE.fullmatch(owner):
            raise LearningAssetContractError("LEARNING_EVALUATION_PURPOSE_INVALID")
        return declared
    return {"eval":"DEV","holdout":"UNASSIGNED"}.get(split)


def validate_learning_asset_record(record: object) -> dict[str, Any]:
    """Structural / policy-shape validation only (not execution permission)."""
    if not isinstance(record, dict):
        raise LearningAssetContractError("LEARNING_ASSET_NOT_OBJECT")
    if record.get("schema_version") != SCHEMA_VERSION:
        raise LearningAssetContractError("LEARNING_ASSET_SCHEMA_UNSUPPORTED")
    for key in (
        "learning_asset_id",
        "dataset_version",
        "case_id",
        "source_sha256",
        "verification_state",
        "split",
        "example_group_id",
    ):
        if key not in record:
            raise LearningAssetContractError(f"LEARNING_ASSET_FIELD_MISSING={key}")
    if not ID_RE.fullmatch(str(record["learning_asset_id"])):
        raise LearningAssetContractError("LEARNING_ASSET_ID_INVALID")
    if not str(record["dataset_version"]).strip():
        raise LearningAssetContractError("LEARNING_ASSET_DATASET_VERSION_EMPTY")
    if not ID_RE.fullmatch(str(record["case_id"])):
        raise LearningAssetContractError("LEARNING_ASSET_CASE_ID_INVALID")
    if not SHA256_RE.fullmatch(str(record["source_sha256"])):
        raise LearningAssetContractError("LEARNING_ASSET_SOURCE_SHA_INVALID")
    split = str(record["split"])
    if split not in ALLOWED_SPLITS:
        raise LearningAssetContractError("LEARNING_ASSET_SPLIT_INVALID")
    state = str(record["verification_state"])
    if state not in ALLOWED_RECORD_VERIFICATION:
        raise LearningAssetContractError("LEARNING_ASSET_ELEVATION_NOT_CONNECTED")
    _validate_rights_shape(record)
    _reject_untrusted_attestation_fields(record)
    _assert_no_sensitive_payload(record)
    _validate_artifact_refs(record)
    search_meta = record.get("search_metadata")
    if search_meta is not None:
        sm = _require_dict(search_meta, "LEARNING_ASSET_SEARCH_METADATA")
        for key in sm:
            if key in SEARCH_METADATA_FORBIDDEN:
                raise LearningAssetContractError("LEARNING_ASSET_SEARCH_METADATA_FORBIDDEN")
        _walk_for_sensitive_keys(sm)
    if record.get("kb_search_eligible") is True:
        raise LearningAssetContractError("LEARNING_ASSET_KB_SEARCH_FLAG_FORBIDDEN")
    provenance = record.get("provenance")
    if provenance is not None:
        prov = _require_dict(provenance, "LEARNING_ASSET_PROVENANCE")
        for field in ("origin", "derived_from"):
            if field in prov and prov[field] in ("", None):
                raise LearningAssetContractError(f"LEARNING_ASSET_PROVENANCE_{field.upper()}_EMPTY")
    evaluation_purpose(record)
    derived_from = record.get("derived_from")
    if derived_from is not None:
        if not isinstance(derived_from, list) or not derived_from:
            raise LearningAssetContractError("LEARNING_ASSET_DERIVED_FROM_INVALID")
        for item in derived_from:
            if not isinstance(item, dict):
                raise LearningAssetContractError("LEARNING_ASSET_DERIVED_FROM_ENTRY_INVALID")
            ref_sha = str(item.get("sha256") or "")
            if not SHA256_RE.fullmatch(ref_sha):
                raise LearningAssetContractError("LEARNING_ASSET_DERIVED_SHA_INVALID")
    return record


def _deny_execution_rights_not_connected() -> None:
    # A boolean, caller-provided receipt or syntactically valid proof cannot
    # authorize execution. The real rights-owner transport is not connected.
    raise LearningAssetContractError("LEARNING_RIGHTS_CONFIRMATION_NOT_CONNECTED")


def rights_readback_binding(record, *, purpose, target_model, provider=None):
    """Required binding for a future authenticated owner readback; NOT a grant."""
    validate_learning_asset_record(record)
    if purpose not in ("local_learning","external_teacher_transmission"):
        raise LearningAssetContractError("LEARNING_RIGHTS_PURPOSE_INVALID")
    if not isinstance(target_model,str) or not target_model.strip():
        raise LearningAssetContractError("LEARNING_RIGHTS_MODEL_REQUIRED")
    if record["split"]!="train":
        raise LearningAssetContractError("LEARNING_RIGHTS_SPLIT_DENIED")
    if ((purpose=="local_learning" and provider is not None) or
        (purpose=="external_teacher_transmission" and provider!="deepseek/deepseek-v4.1-flash-1017")):
        raise LearningAssetContractError("LEARNING_RIGHTS_PROVIDER_INVALID")
    provenance=record.get("provenance")
    if not isinstance(provenance,dict) or not provenance.get("origin"):
        raise LearningAssetContractError("LEARNING_RIGHTS_SOURCE_REQUIRED")
    source=json.dumps(provenance,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False)
    return {"asset_id":record["learning_asset_id"],"dataset_version":record["dataset_version"],
            "asset_sha256":record["source_sha256"].lower(),"source_binding_sha256":hashlib.sha256(source.encode()).hexdigest(),
            "scenario_group":record["example_group_id"],"split":record["split"],
            "purpose":purpose,"target_model":target_model,"provider":provider}


def validate_rights_readback_shape(record, receipt, *, purpose, target_model, now, provider=None):
    """Validate proposed owner receipt fields only. Never grants learning.
    Receipt issuer/authentication/revocation readback must be supplied by the
    existing physical rights owner, not this validator or the KB caller.
    """
    binding=rights_readback_binding(record,purpose=purpose,target_model=target_model,provider=provider)
    fields={"schema","binding","receipt_id","owner_id","evidence_sha256",
            "issued_at","expires_at","revocation_state","decision"}
    if not isinstance(receipt,dict) or set(receipt)!=fields or receipt.get("schema")!="gace.rights-confirmation.v1":
        raise LearningAssetContractError("LEARNING_RIGHTS_RECEIPT_INVALID")
    if receipt["binding"]!=binding:
        raise LearningAssetContractError("LEARNING_RIGHTS_BINDING_MISMATCH")
    if (not isinstance(receipt["receipt_id"],str) or not ID_RE.fullmatch(receipt["receipt_id"])
        or not isinstance(receipt["owner_id"],str) or not ID_RE.fullmatch(receipt["owner_id"])
        or receipt["owner_id"] in ("self","anonymous","teacher_model")
        or not isinstance(receipt["evidence_sha256"],str) or not SHA256_RE.fullmatch(receipt["evidence_sha256"])):
        raise LearningAssetContractError("LEARNING_RIGHTS_RECEIPT_INVALID")
    if (type(now) is not int or type(receipt["issued_at"]) is not int or type(receipt["expires_at"]) is not int
        or not 0<receipt["issued_at"]<=now<receipt["expires_at"]):
        raise LearningAssetContractError("LEARNING_RIGHTS_RECEIPT_EXPIRED_OR_INVALID")
    if receipt["decision"]!="allowed" or receipt["revocation_state"]!="not_revoked":
        raise LearningAssetContractError("LEARNING_RIGHTS_RECEIPT_DENIED")
    return {"status":"SHAPE_VALID_NOT_AUTHORIZED","binding":binding}



def validate_learning_bundle(
    records: list[object],
    *,
    expected_dataset_version: str | None = None,
) -> list[dict[str, Any]]:
    """In-bundle duplicate IDs only (not a persisted ledger)."""
    if not isinstance(records, list) or not records:
        raise LearningAssetContractError("LEARNING_BUNDLE_EMPTY")
    validated: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    group_splits: dict[str, set[str]] = {}
    for item in records:
        row = validate_learning_asset_record(item)
        laid = row["learning_asset_id"]
        if laid in seen_ids:
            raise LearningAssetContractError("LEARNING_BUNDLE_DUPLICATE_ID")
        seen_ids.add(laid)
        if expected_dataset_version is not None and row["dataset_version"] != expected_dataset_version:
            raise LearningAssetContractError("LEARNING_BUNDLE_DATASET_VERSION_MISMATCH")
        group = row["example_group_id"]
        group_splits.setdefault(group, set()).add(row["split"])
        if len(group_splits[group]) > 1:
            raise LearningAssetContractError("LEARNING_ASSET_GROUP_SPLIT_LEAK")
        validated.append(row)
    return validated


def assert_cross_version_ledger_unique(record: dict[str, Any]) -> None:
    validate_learning_asset_record(record)
    raise LearningAssetContractError("LEARNING_LEDGER_CROSS_VERSION_NOT_IMPLEMENTED")


def assert_isolated_storage_allowed(record: dict[str, Any]) -> None:
    validate_learning_asset_record(record)


def assert_external_transmission_execution_allowed(
    record: dict[str, Any],
    *,
    rights_confirmation: object | None = None,
) -> None:
    validate_learning_asset_record(record)
    _deny_execution_rights_not_connected()


def assert_local_learning_execution_allowed(
    record: dict[str, Any],
    *,
    rights_confirmation: object | None = None,
) -> None:
    validate_learning_asset_record(record)
    _deny_execution_rights_not_connected()


def assert_kb_registration_allowed(record: dict[str, Any]) -> None:
    validate_learning_asset_record(record)
    raise LearningAssetContractError("LEARNING_POLICY_KB_REGISTRATION_DENIED")


def assert_public_git_export_execution_allowed(
    record: dict[str, Any],
    *,
    rights_confirmation: object | None = None,
) -> None:
    validate_learning_asset_record(record)
    raise LearningAssetContractError("LEARNING_POLICY_PUBLIC_EXPORT_DISABLED")


def _assert_origin_path_in_scope(path: Path, allowed_roots: list[Path]) -> None:
    if path.is_symlink():
        raise LearningAssetContractError("LEARNING_ASSET_SOURCE_SYMLINK_DENIED")
    try:
        resolved = path.resolve()
    except OSError as exc:
        raise LearningAssetContractError("LEARNING_ASSET_SOURCE_PATH_UNRESOLVED") from exc
    if not allowed_roots:
        raise LearningAssetContractError("LEARNING_ASSET_SOURCE_ROOTS_NOT_CONFIGURED")
    for root in allowed_roots:
        root_resolved = root.resolve()
        if resolved == root_resolved or root_resolved in resolved.parents:
            break
    else:
        raise LearningAssetContractError("LEARNING_ASSET_SOURCE_PATH_OUT_OF_SCOPE")


def verify_source_bytes(
    path: Path,
    expected_sha256: str,
    *,
    allowed_roots: list[Path],
) -> None:
    """Origin byte SHA check only (not formal intake)."""
    if not path.is_file():
        raise LearningAssetContractError("LEARNING_ASSET_SOURCE_MISSING")
    _assert_origin_path_in_scope(path, allowed_roots)
    size = path.stat().st_size
    if size > MAX_ORIGIN_BYTES:
        raise LearningAssetContractError("LEARNING_ASSET_SOURCE_SIZE_EXCEEDED")
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest().lower() != expected_sha256.lower():
        raise LearningAssetContractError("LEARNING_ASSET_SOURCE_SHA_MISMATCH")


def bind_origin_bytes_in_bundle(
    records: list[object],
    *,
    source_by_asset_id: dict[str, Path],
    allowed_roots: list[Path],
    expected_dataset_version: str | None = None,
) -> list[dict[str, Any]]:
    """Schema validation plus per-record origin byte SHA (pre-intake hygiene only)."""
    validated = validate_learning_bundle(records, expected_dataset_version=expected_dataset_version)
    for row in validated:
        asset_id = row["learning_asset_id"]
        source_path = source_by_asset_id.get(asset_id)
        if source_path is None:
            raise LearningAssetContractError("LEARNING_ASSET_SOURCE_UNBOUND")
        verify_source_bytes(source_path, row["source_sha256"], allowed_roots=allowed_roots)
    return validated


def verify_artifact_bytes(path: Path, expected_sha256: str, *, role: str) -> None:
    if role not in ARTIFACT_ROLES or role == "origin_bytes":
        raise LearningAssetContractError("LEARNING_ARTIFACT_VERIFY_ROLE_INVALID")
    if not path.is_file():
        raise LearningAssetContractError("LEARNING_ASSET_ARTIFACT_MISSING")
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest().lower() != expected_sha256.lower():
        raise LearningAssetContractError("LEARNING_ASSET_ARTIFACT_SHA_MISMATCH")


def build_public_git_export_record(record: dict[str, Any]) -> dict[str, Any]:
    raise LearningAssetContractError("LEARNING_POLICY_PUBLIC_EXPORT_DISABLED")


def assert_public_export_not_pass_through(exported: object) -> None:
    raise LearningAssetContractError("LEARNING_ASSET_PUBLIC_EXPORT_PASS_THROUGH_DENIED")


def verify_public_git_export_safe(full_record: dict[str, Any], exported: object) -> None:
    raise LearningAssetContractError("LEARNING_POLICY_PUBLIC_EXPORT_DISABLED")


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise LearningAssetContractError(f"LEARNING_BUNDLE_JSONL_INVALID line={number}") from exc
        rows.append(value)
    return rows