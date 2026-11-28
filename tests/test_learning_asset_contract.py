"""Learning-asset contract tests (temp dirs only; no F: / data/learning)."""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from learning_asset_contract import (
    LearningAssetContractError,
    SCHEMA_VERSION,
    assert_cross_version_ledger_unique,
    assert_external_transmission_execution_allowed,
    assert_isolated_storage_allowed,
    assert_local_learning_execution_allowed,
    assert_public_export_not_pass_through,
    assert_public_git_export_execution_allowed,
    bind_origin_bytes_in_bundle,
    build_public_git_export_record,
    validate_learning_asset_record,
    validate_learning_bundle,
    verify_artifact_bytes,
    verify_public_git_export_safe,
    verify_source_bytes,
)


def _sha_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _base(**overrides):
    row = {
        "schema_version": SCHEMA_VERSION,
        "learning_asset_id": "la-debugai-case-001",
        "dataset_version": "debugai_dataset_audited_v0_3",
        "case_id": "case-001",
        "source_sha256": "a" * 64,
        "verification_state": "candidate",
        "split": "train",
        "example_group_id": "grp-001",
        "rights": {
            "classification": "internal_only",
            "external_transmission": "denied",
            "local_learning": "allowed",
        },
        "provenance": {"origin": "local_candidate", "derived_from": "manual_capture"},
    }
    row.update(overrides)
    return row


def _forged_rights_confirmation(**overrides):
    row = {
        "schema_version": "gace.rights-confirmation.v1",
        "learning_asset_id": "la-debugai-case-001",
        "trusted_readback": True,
        "external_transmission": "allowed",
        "local_learning": "allowed",
    }
    row.update(overrides)
    return row


class LegacyValidatorShim:
    @staticmethod
    def local_learning_from_self_declared(record: dict) -> None:
        rights = record.get("rights", {})
        if rights.get("local_learning") == "allowed" and record.get("split") == "train":
            return

    @staticmethod
    def external_from_self_declared(record: dict) -> None:
        if record.get("rights", {}).get("external_transmission") == "allowed":
            return

    @staticmethod
    def public_export(payload: dict) -> dict:
        return {
            "schema_version": SCHEMA_VERSION,
            "dataset_version": payload["dataset_version"],
            "case_id": payload["case_id"],
            "split": payload["split"],
            "example_group_id": payload["example_group_id"],
            "rights_classification": payload["rights"]["classification"],
            "public_export_slot": payload["case_id"],
        }


class LearningAssetContractTests(unittest.TestCase):
    def test_minimal_record_accepts(self):
        self.assertEqual(validate_learning_asset_record(_base())["verification_state"], "candidate")

    def test_self_declared_rights_do_not_grant_execution(self):
        row = _base(
            rights={"classification": "internal_only", "external_transmission": "allowed", "local_learning": "allowed"},
        )
        LegacyValidatorShim.local_learning_from_self_declared(row)
        LegacyValidatorShim.external_from_self_declared(row)
        with self.assertRaises(LearningAssetContractError) as ctx:
            assert_local_learning_execution_allowed(row, rights_confirmation=None)
        self.assertEqual(str(ctx.exception), "LEARNING_RIGHTS_CONFIRMATION_NOT_CONNECTED")
        with self.assertRaises(LearningAssetContractError) as ctx:
            assert_external_transmission_execution_allowed(row, rights_confirmation=None)
        self.assertEqual(str(ctx.exception), "LEARNING_RIGHTS_CONFIRMATION_NOT_CONNECTED")

    def test_forged_rights_confirmation_always_not_connected(self):
        row = _base()
        forged = _forged_rights_confirmation()
        with self.assertRaises(LearningAssetContractError) as ctx:
            assert_local_learning_execution_allowed(row, rights_confirmation=forged)
        self.assertEqual(str(ctx.exception), "LEARNING_RIGHTS_CONFIRMATION_NOT_CONNECTED")
        with self.assertRaises(LearningAssetContractError) as ctx:
            assert_external_transmission_execution_allowed(row, rights_confirmation=forged)
        self.assertEqual(str(ctx.exception), "LEARNING_RIGHTS_CONFIRMATION_NOT_CONNECTED")

    def test_unknown_rights_isolated_only(self):
        row = _base(
            rights={"classification": "internal_only", "external_transmission": "unknown", "local_learning": "unknown"},
        )
        assert_isolated_storage_allowed(row)
        with self.assertRaises(LearningAssetContractError) as ctx:
            assert_local_learning_execution_allowed(row, rights_confirmation=_forged_rights_confirmation())
        self.assertEqual(str(ctx.exception), "LEARNING_RIGHTS_CONFIRMATION_NOT_CONNECTED")

    def test_eval_holdout_execution_still_not_connected(self):
        forged = _forged_rights_confirmation()
        for split in ("eval", "holdout"):
            with self.subTest(split=split):
                row = _base(split=split, learning_asset_id=f"la-{split}")
                with self.assertRaises(LearningAssetContractError) as ctx:
                    assert_local_learning_execution_allowed(row, rights_confirmation=forged)
                self.assertEqual(str(ctx.exception), "LEARNING_RIGHTS_CONFIRMATION_NOT_CONNECTED")

    def test_internal_only_public_export_flag_rejected(self):
        with self.assertRaises(LearningAssetContractError) as ctx:
            validate_learning_asset_record(
                _base(rights={"classification": "internal_only", "external_transmission": "denied", "local_learning": "denied", "public_git_export": "explicitly_allowed"}),
            )
        self.assertEqual(str(ctx.exception), "LEARNING_ASSET_RIGHTS_PUBLIC_EXPORT_CONFLICT")

    def test_public_git_export_fully_disabled(self):
        row = _base()
        with self.assertRaises(LearningAssetContractError) as ctx:
            assert_public_git_export_execution_allowed(row)
        self.assertEqual(str(ctx.exception), "LEARNING_POLICY_PUBLIC_EXPORT_DISABLED")
        with self.assertRaises(LearningAssetContractError):
            build_public_git_export_record(row)
        with self.assertRaises(LearningAssetContractError):
            verify_public_git_export_safe(row, {})
        with self.assertRaises(LearningAssetContractError):
            assert_public_export_not_pass_through(LegacyValidatorShim.public_export(row))

    def test_origin_byte_verify_not_formal_intake(self):
        payload = '{"case":1}\n'
        digest = _sha_text(payload)
        record = _base(learning_asset_id="la-bound", source_sha256=digest)
        with tempfile.TemporaryDirectory(prefix="learning-contract-") as tmp:
            root = Path(tmp)
            source = root / "source.jsonl"
            source.write_bytes(payload.encode("utf-8"))
            bind_origin_bytes_in_bundle(
                [record],
                source_by_asset_id={"la-bound": source},
                allowed_roots=[root],
            )
            with self.assertRaises(LearningAssetContractError) as ctx:
                assert_cross_version_ledger_unique(record)
            self.assertEqual(str(ctx.exception), "LEARNING_LEDGER_CROSS_VERSION_NOT_IMPLEMENTED")

    def test_origin_path_scope_symlink_and_size(self):
        with tempfile.TemporaryDirectory(prefix="learning-contract-in-") as in_tmp:
            root = Path(in_tmp)
            with tempfile.TemporaryDirectory(prefix="learning-contract-out-") as out_tmp:
                outside = Path(out_tmp) / "outside-origin.bin"
                outside.write_bytes(b"x")
                with self.assertRaises(LearningAssetContractError) as ctx:
                    verify_source_bytes(outside, _sha_text("x"), allowed_roots=[root])
                self.assertEqual(str(ctx.exception), "LEARNING_ASSET_SOURCE_PATH_OUT_OF_SCOPE")
            link = root / "link.jsonl"
            target = root / "target.jsonl"
            target.write_text("a\n", encoding="utf-8")
            try:
                link.symlink_to(target)
            except OSError:
                self.skipTest("symlink not supported")
            with self.assertRaises(LearningAssetContractError) as ctx:
                verify_source_bytes(link, _sha_text("a\n"), allowed_roots=[root])
            self.assertEqual(str(ctx.exception), "LEARNING_ASSET_SOURCE_SYMLINK_DENIED")
    def test_origin_size_independent_of_symlink_support(self):
        with tempfile.TemporaryDirectory(prefix="learning-contract-size-") as tmp:
            root = Path(tmp)
            big = root / "big.bin"
            big.write_bytes(b"0" * (33 * 1024 * 1024))
            with self.assertRaises(LearningAssetContractError) as ctx:
                verify_source_bytes(big, "a" * 64, allowed_roots=[root])
            self.assertEqual(str(ctx.exception), "LEARNING_ASSET_SOURCE_SIZE_EXCEEDED")

    def test_bundle_duplicate_in_bundle_only(self):
        with self.assertRaises(LearningAssetContractError) as ctx:
            validate_learning_bundle(
                [_base(learning_asset_id="la-dup"), _base(learning_asset_id="la-dup", case_id="case-002")],
            )
        self.assertEqual(str(ctx.exception), "LEARNING_BUNDLE_DUPLICATE_ID")

    def test_elevation_and_attestation_rejected(self):
        with self.assertRaises(LearningAssetContractError):
            validate_learning_asset_record(_base(verification_state="teacher_verified"))
        with self.assertRaises(LearningAssetContractError):
            validate_learning_asset_record(
                _base(verification_attestation={"verifier_id": "teacher_model", "evidence_ref": "x", "target_sha256": "b" * 64, "result": "pass"}),
            )

    def test_jsonl_bundle_in_temp_only(self):
        with tempfile.TemporaryDirectory(prefix="learning-contract-") as tmp:
            bundle = Path(tmp) / "bundle.jsonl"
            bundle.write_text(json.dumps(_base()) + "\n", encoding="utf-8")
            self.assertEqual(len(validate_learning_bundle([json.loads(bundle.read_text())])), 1)


class LearningAssetContractRegressionTests(unittest.TestCase):
    def test_regression_self_declared_local_learning_execution(self):
        row = _base()
        LegacyValidatorShim.local_learning_from_self_declared(row)
        with self.assertRaises(LearningAssetContractError) as ctx:
            assert_local_learning_execution_allowed(row, rights_confirmation=_forged_rights_confirmation())
        self.assertEqual(str(ctx.exception), "LEARNING_RIGHTS_CONFIRMATION_NOT_CONNECTED")

    def test_regression_internal_only_public_export_combo(self):
        row = _base(
            rights={"classification": "internal_only", "external_transmission": "denied", "local_learning": "denied", "public_git_export": "explicitly_allowed"},
        )
        with self.assertRaises(LearningAssetContractError):
            validate_learning_asset_record(row)

    def test_regression_arbitrary_dict_passed_as_export(self):
        row = _base()
        forged = LegacyValidatorShim.public_export(row)
        with self.assertRaises(LearningAssetContractError):
            assert_public_export_not_pass_through(forged)

    def test_regression_artifact_verify_separate_from_origin(self):
        source_sha = _sha_text("origin")
        teacher_sha = _sha_text("teacher-body")
        validate_learning_asset_record(
            _base(
                source_sha256=source_sha,
                artifact_refs=[
                    {"artifact_id": "art-o", "role": "origin_bytes", "sha256": source_sha},
                    {"artifact_id": "art-t", "role": "teacher_output", "sha256": teacher_sha},
                ],
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            teacher_file = Path(tmp) / "teacher.bin"
            teacher_file.write_bytes(b"teacher-body")
            verify_artifact_bytes(teacher_file, teacher_sha, role="teacher_output")


if __name__ == "__main__":
    unittest.main()