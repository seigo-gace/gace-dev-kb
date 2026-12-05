"""Public source schema projections and existing candidate-store integration."""
import json
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))
import learning_asset_public_intake as public
import learning_asset_store as store
from learning_asset_contract import LearningAssetContractError

class PublicIntakeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        (self.root / "data").mkdir()
        self.src = self.root / "data.json"
        self.out = self.root / "inbox"
        self.rev = "a" * 40

    def prepare(self, dataset, rows, **kw):
        self.src = self.root / ("data.json" if dataset == "toolace" else "train-00000-of-00001.parquet")
        self.src.write_text(json.dumps(rows), encoding="utf-8")
        if dataset != "toolace":
            # Projection fixture, not a claim of real Parquet execution.
            with patch.object(public, "read_rows", return_value=iter(rows)):
                return public.prepare(self.src, self.out, dataset=dataset, revision=self.rev,
                                      expected_sha=public.file_sha(self.src), **kw)
        return public.prepare(self.src, self.out, dataset=dataset, revision=self.rev,
                              expected_sha=public.file_sha(self.src), **kw)

    def test_toolace_preserves_reference_but_does_not_project_it(self):
        raw = [{"system": "Available tools: get_status",
                "conversations": [{"from": "user", "value": "Check service status."},
                                  {"from": "assistant", "value": "get_status(service='fixture')"},
                                  {"from": "tool", "value": "fixture result"},
                                  {"from": "assistant", "value": "Fixture service is operational."}]}]
        a = self.prepare("toolace", raw)
        self.assertEqual(a, self.prepare("toolace", raw))
        receipt = store.register_original_manifest(self.root, pathlib.Path(a["manifest"]), a["manifest_sha256"])
        self.assertEqual(receipt["status"], "REGISTERED")
        p = pathlib.Path(a["manifest"]).parent / "train.jsonl"
        row = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(row["reference_solution"], raw[0]["conversations"][1:])
        self.assertEqual(row["source_locator"]["file_sha256"], public.file_sha(self.src))
        aid = "original-v" + a["version"] + ":" + row["id"]
        review = store.get_original_review_batch(self.root, [aid])[0]
        self.assertEqual(review["review_input"]["instruction"], "Check service status.")
        self.assertEqual(review["review_input"]["context"], raw[0]["system"])
        self.assertNotIn("fixture result", json.dumps(review))
        self.assertFalse(review["execution_authorized"])
        evidence = store.read_original_rights_evidence_batch(
            self.root, [aid], purpose="local_learning", target_model="Qwen/Qwen3.5-4B")
        self.assertTrue(evidence["entries"][0]["source_claims_complete"])
        self.assertFalse(evidence["execution_authorized"])

    def test_owl_schema_and_context_compaction(self):
        owl = [{"task_id": "fixture-1", "question": "Find the source.",
                "conversations": [{"role": "system", "content": "Planner"},
                                  {"role": "user", "content": "Make a plan"},
                                  {"role": "assistant", "content": "Use worker one"}]}]
        a = self.prepare("owl-sft", owl)
        row = json.loads((pathlib.Path(a["manifest"]).parent / "train.jsonl").read_text())
        self.assertEqual(row["source_locator"]["family_hint"], "fixture-1")
        self.assertNotIn("Use worker one", row["context"])
        compaction = [{"query": "Fix the service", "code_context": "line one\nline two",
                       "line_labels": ["KEEP", "DROP"], "compacted_context": "line one"}]
        b = self.prepare("context-compaction", compaction)
        row = json.loads((pathlib.Path(b["manifest"]).parent / "train.jsonl").read_text())
        self.assertEqual(row["context"], compaction[0]["code_context"])
        self.assertEqual(row["reference_solution"]["line_labels"], ["KEEP", "DROP"])

    def test_actual_parquet_intake_and_resume(self):
        import pyarrow as pa
        import pyarrow.parquet as parquet
        fixtures = {
            "owl-sft": [
                {"task_id": f"fixture-{i}", "question": "Find the source.",
                 "conversations": [{"role": "system", "content": "Planner"},
                                   {"role": "user", "content": f"Plan {i}"},
                                   {"role": "assistant", "content": "Reference answer"}]}
                for i in range(3)
            ],
            "context-compaction": [
                {"query": f"Find line {i}", "code_context": "one\ntwo",
                 "line_labels": ["KEEP", "DROP"], "compacted_context": "one"}
                for i in range(3)
            ],
        }
        for dataset, rows in fixtures.items():
            with self.subTest(dataset=dataset):
                source = self.root / dataset / "train-00000-of-00001.parquet"
                source.parent.mkdir()
                parquet.write_table(pa.Table.from_pylist(rows), source, row_group_size=1)
                digest = public.file_sha(source)
                kwargs = dict(dataset=dataset, revision=self.rev, expected_sha=digest)
                first = public.prepare(source, self.out, limit=2, **kwargs)
                second = public.prepare(source, self.out, start=first["next_index"], limit=2, **kwargs)
                self.assertEqual((first["rows"], second["rows"], second["next_index"]), (2, 1, 3))
                self.assertEqual(first, public.prepare(source, self.out, limit=2, **kwargs))
                for batch, indices in ((first, [0, 1]), (second, [2])):
                    manifest = pathlib.Path(batch["manifest"])
                    projected = [json.loads(line) for line in
                                 (manifest.parent / "train.jsonl").read_text(encoding="utf-8").splitlines()]
                    self.assertEqual([row["source_locator"]["row_index"] for row in projected], indices)
                    for row, idx in zip(projected, indices):
                        self.assertEqual(row["source_locator"]["source_row_sha256"],
                                         public.sha(public.encoded(rows[idx])))
                        self.assertEqual(row["source_locator"]["file_sha256"], digest)
                        self.assertEqual(row["source_locator"]["split"], "train")
                        self.assertEqual(row["verification_status"], "candidate_original_unverified")
                    receipt = store.register_original_manifest(self.root, manifest, batch["manifest_sha256"])
                    self.assertEqual(receipt["status"], "REGISTERED")
                self.assertEqual(public.file_sha(source), digest)

    def test_parquet_resume_skips_complete_row_groups(self):
        import pyarrow as pa
        import pyarrow.parquet as parquet
        source = self.root / "resume.parquet"
        rows = [{"number": i} for i in range(9)]
        parquet.write_table(pa.Table.from_pylist(rows), source, row_group_size=2)
        reader = parquet.ParquetFile(source)
        with patch.object(parquet, "ParquetFile", return_value=reader), \
             patch.object(reader, "iter_batches", wraps=reader.iter_batches) as batches:
            self.assertEqual(list(public.read_rows(source, start=5)), rows[5:])
            self.assertEqual(batches.call_args.kwargs["row_groups"], [2, 3, 4])
        reader = parquet.ParquetFile(source)
        with patch.object(parquet, "ParquetFile", return_value=reader), \
             patch.object(reader, "iter_batches", wraps=reader.iter_batches) as batches:
            self.assertEqual(list(public.read_rows(source, start=9)), [])
            batches.assert_not_called()

    def test_opencoder_educational_candidates_preserve_reference_and_train_scope(self):
        import pyarrow as pa
        import pyarrow.parquet as parquet
        source=self.root/"educational_instruct"/"train-00000-of-00001.parquet"
        source.parent.mkdir()
        fixture={"seq_id":1,"instruction":"Implement a bounded sum","output":"Reference explanation",
                 "code":"def bounded_sum(a,b): return a+b","entry_point":"bounded_sum",
                 "testcase":["assert bounded_sum(1,2)==3",""," \n"]}
        parquet.write_table(pa.Table.from_pylist([fixture]),source)
        source_sha=public.file_sha(source)
        args=dict(dataset="opencoder-stage2",revision=self.rev,expected_sha=source_sha,
                  source_file="educational_instruct/train-00000-of-00001.parquet")
        result=public.prepare(source,self.out,**args)
        manifest=pathlib.Path(result["manifest"])
        row=json.loads((manifest.parent/"train.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(row["instruction"],fixture["instruction"])
        self.assertEqual(row["reference_solution"],{k:fixture[k] for k in ("output","code","entry_point","testcase")})
        self.assertNotIn(fixture["code"],row["context"])
        self.assertNotIn(fixture["testcase"][0],row["context"])
        self.assertEqual(row["source_locator"]["source_row_sha256"],public.sha(public.encoded(fixture)))
        self.assertEqual(row["source_locator"]["split"],"train")
        self.assertEqual(public.prepare(source,self.out,**args),result)
        receipt=store.register_original_manifest(self.root,manifest,result["manifest_sha256"])
        self.assertEqual(receipt["status"],"REGISTERED")
        self.assertEqual(public.file_sha(source),source_sha)
        for name in ("educational_instruct/test-00000-of-00001.parquet",
                     "mceval_instruct/train-00000-of-00001.parquet",
                     "evol_instruct/train-00000-of-00001.parquet"):
            with self.assertRaisesRegex(LearningAssetContractError,"SOURCE_TRAIN_PATH_INVALID"):
                public.prepare(source,self.out,**{**args,"source_file":name})
        for invalid in ([], [""], [" ", "\n"], [1, "assert True"], "assert True", None):
            with self.subTest(testcase=invalid):
                with self.assertRaisesRegex(LearningAssetContractError,"ROW_INVALID"):
                    public.project("opencoder-stage2",{**fixture,"testcase":invalid},
                                   source_sha=source_sha,revision=self.rev,source_file=args["source_file"],row_index=0)

    def test_byte_bounded_batch_resumes_without_skipping_rows(self):
        rows = [{"system": "Fixture system", "conversations": [
            {"from": "user", "value": f"Task {i}"},
            {"from": "assistant", "value": "reference " + "x" * 2048}]}
            for i in range(3)]
        initial = self.prepare("toolace", rows)
        initial_rows = (pathlib.Path(initial["manifest"]).parent / "train.jsonl").read_bytes().splitlines(keepends=True)
        cap = max(map(len, initial_rows))
        with patch.object(public, "MAX_BATCH_BYTES", cap):
            batches = [self.prepare("toolace", rows, start=i) for i in range(3)]
            self.assertEqual([b["next_index"] for b in batches], [1, 2, 3])
            self.assertEqual([b["rows"] for b in batches], [1, 1, 1])
            self.assertEqual(batches[0], self.prepare("toolace", rows))
            for i, batch in enumerate(batches):
                manifest = pathlib.Path(batch["manifest"])
                self.assertEqual((manifest.parent / "train.jsonl").read_bytes(), initial_rows[i])
                receipt = store.register_original_manifest(self.root, manifest, batch["manifest_sha256"])
                self.assertEqual(receipt["status"], "REGISTERED")
        with patch.object(public, "MAX_BATCH_BYTES", len(initial_rows[0]) - 1):
            with self.assertRaisesRegex(LearningAssetContractError, "PUBLIC_INTAKE_BATCH_LIMIT"):
                self.prepare("toolace", rows)

    def test_failed_publish_leaves_version_free_for_exact_retry(self):
        rows = [{"system": "Fixture system", "conversations": [
            {"from": "user", "value": "Task"},
            {"from": "assistant", "value": "Reference"}]}]
        original_open = pathlib.Path.open
        def fail_manifest(path, mode="r", *args, **kwargs):
            if path.name == "manifest.json" and mode == "xb":
                raise OSError("fixture interrupted write")
            return original_open(path, mode, *args, **kwargs)
        with patch.object(pathlib.Path, "open", new=fail_manifest):
            with self.assertRaisesRegex(OSError, "interrupted write"):
                self.prepare("toolace", rows)
        self.assertEqual(list(self.out.iterdir()), [])
        before = public.file_sha(self.src)
        result = self.prepare("toolace", rows)
        self.assertEqual(result, self.prepare("toolace", rows))
        self.assertEqual(public.file_sha(self.src), before)
        receipt = store.register_original_manifest(self.root, pathlib.Path(result["manifest"]),
                                                   result["manifest_sha256"])
        self.assertEqual(receipt["status"], "REGISTERED")

    def test_existing_partial_output_is_never_overwritten(self):
        rows = [{"system": "Fixture system", "conversations": [
            {"from": "user", "value": "Task"},
            {"from": "assistant", "value": "Reference"}]}]
        result = self.prepare("toolace", rows)
        target = pathlib.Path(result["manifest"]).parent
        (target / "manifest.json").unlink()
        before = {p.name: p.read_bytes() for p in target.iterdir()}
        with self.assertRaisesRegex(LearningAssetContractError, "PUBLIC_INTAKE_OUTPUT_CONFLICT"):
            self.prepare("toolace", rows)
        self.assertEqual({p.name: p.read_bytes() for p in target.iterdir()}, before)

    def test_source_path_never_relabels_eval_as_train(self):
        self.src.write_text("[]")
        with self.assertRaisesRegex(LearningAssetContractError, "SOURCE_TRAIN_PATH_INVALID"):
            public.prepare(self.src, self.out, dataset="owl-sft", revision=self.rev,
                           expected_sha=public.file_sha(self.src), source_file="data/test-00000-of-00001.parquet")
        self.assertEqual(public.original_train_file("toolace", "data.json"), "data.json")
        self.assertEqual(public.original_train_file("owl-sft", "data/train-00000-of-00001.parquet"), "data/train-00000-of-00001.parquet")

    def test_bad_hash_and_unsupported_schema(self):
        self.src.write_text("[]")
        with self.assertRaisesRegex(LearningAssetContractError, "SOURCE_HASH_MISMATCH"):
            public.prepare(self.src, self.out, dataset="toolace", revision=self.rev, expected_sha="0"*64)
        with self.assertRaisesRegex(LearningAssetContractError, "ROW_INVALID"):
            self.prepare("toolace", [{"system": "fixture"}])
        self.assertFalse(self.out.exists())

    def test_exact_range_registration_and_repeat(self):
        rows = [{"system": "Fixture", "conversations": [
            {"from": "user", "value": f"Task {i}"},
            {"from": "assistant", "value": "Reference"}]} for i in range(5)]
        self.src.write_text(json.dumps(rows), encoding="utf-8")
        digest = public.file_sha(self.src)
        args = dict(dataset="toolace", revision=self.rev, expected_sha=digest,
                    start=0, stop=5, batch_limit=2)
        first = public.register_range(self.src, self.out, self.root, **args)
        self.assertEqual((first["rows"], first["next_index"], first["range_complete"]), (5, 5, True))
        self.assertEqual([b["rows"] for b in first["batches"]], [2, 2, 1])
        self.assertTrue(all(b["status"] == "REGISTERED" for b in first["batches"]))
        again = public.register_range(self.src, self.out, self.root, **args)
        self.assertTrue(all(b["status"] == "ALREADY_REGISTERED" for b in again["batches"]))
        self.assertEqual([b["receipt_sha256"] for b in first["batches"]],
                         [b["receipt_sha256"] for b in again["batches"]])
        self.assertEqual(public.file_sha(self.src), digest)

    def test_range_registration_failure_cannot_report_complete(self):
        rows = [{"system": "Fixture", "conversations": [
            {"from": "user", "value": f"Task {i}"},
            {"from": "assistant", "value": "Reference"}]} for i in range(3)]
        self.src.write_text(json.dumps(rows), encoding="utf-8")
        args = dict(dataset="toolace", revision=self.rev, expected_sha=public.file_sha(self.src),
                    stop=3, batch_limit=1)
        real = store.register_original_manifest
        calls = []
        def register(*a):
            calls.append(a)
            if len(calls) == 2:
                raise RuntimeError("fixture storage error")
            return real(*a)
        with patch.object(store, "register_original_manifest", side_effect=register):
            with self.assertRaisesRegex(RuntimeError, "fixture storage error"):
                public.register_range(self.src, self.out, self.root, **args)
        self.assertEqual(len(calls), 2)
        with patch.object(store, "register_original_manifest", return_value={"status": "REGISTERED"}):
            with self.assertRaisesRegex(LearningAssetContractError, "REGISTRATION_READBACK_MISMATCH"):
                public.register_range(self.src, self.out, self.root, **args)
        complete = public.register_range(self.src, self.out, self.root, **args)
        self.assertEqual([b["status"] for b in complete["batches"]],
                         ["ALREADY_REGISTERED", "REGISTERED", "REGISTERED"])

if __name__ == "__main__":
    unittest.main()
