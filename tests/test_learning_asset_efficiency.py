"""Regression: single archive inspection and original candidate projection."""
import pathlib,sys,tempfile,unittest,json
from unittest.mock import patch
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
import learning_asset_store as store
import learning_asset_original_intake as intake
from learning_asset_contract import LearningAssetContractError
from test_learning_asset_store import bundle

class EfficiencyTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=pathlib.Path(self.temp.name)
        (self.root/"data").mkdir()
    def put(self,raw):
        path=self.root/"input.zip"
        path.write_bytes(raw)
        return store.register(self.root,path,store.sha(raw))
    def test_verify_and_gate_inspect_each_archive_once(self):
        self.put(bundle())
        self.put(bundle("0.4"))
        with patch.object(store,"inspect_bundle",wraps=store.inspect_bundle) as p:
            result=store.verify(self.root)
            self.assertEqual(p.call_count,2)
        self.assertEqual([x["dataset_version"] for x in result["datasets"]],["0.3","0.4"])
        with patch.object(store,"inspect_bundle",wraps=store.inspect_bundle) as p:
            gate=store.audit_dataset_gate(self.root,"Qwen/Qwen3.5-4B")
            self.assertEqual(p.call_count,2)
        self.assertEqual(gate["admitted_count"],0)
    def original(self,nested=False):
        roles={1:"training_sft",2:"training_preference",3:"training_recovery",4:"evaluation",5:"sources"}
        originals={}
        for i in roles:
            row={"id":f"orig-{i}","instruction":f"original fixture {i}","context":"fixture context","expected_decision":"not in review"}
            if i==1 and nested:row["evidence"]={"answer":"not allowed"}
            originals[i]=(json.dumps(row)+"\n").encode()
        with patch.object(intake,"EXPECTED",{i:(r,1,intake.sha(originals[i])) for i,r in roles.items()}):
            raw=intake.build(originals)
        self.addCleanup(patch.stopall)
        patch.object(intake,"EXPECTED",{i:(r,1,intake.sha(originals[i])) for i,r in roles.items()}).start()
        self.put(raw)
    def test_projection_scope_and_one_audit(self):
        self.original()
        ids=["original-v2026.11.29.1:orig-1","original-v2026.11.29.1:orig-3"]
        with patch.object(store,"_audit_all",wraps=store._audit_all) as p:
            rows=store.get_original_review_batch(self.root,ids)
            self.assertEqual(p.call_count,1)
        self.assertEqual([r["kind"] for r in rows],["sft","recovery"])
        self.assertTrue(all(not r["execution_authorized"] and "expected_decision" not in r["review_input"] for r in rows))
        self.assertEqual(rows,store.get_original_review_batch(self.root,ids))
        for i in (2,4):
            with self.assertRaises(LearningAssetContractError):
                store.get_original_review_batch(self.root,[ids[0],f"original-v2026.11.29.1:orig-{i}"])
    def test_nested_label_rejected(self):
        self.original(nested=True)
        with self.assertRaisesRegex(LearningAssetContractError,"NESTED_LABEL"):
            store.get_original_review_batch(self.root,["original-v2026.11.29.1:orig-1"])

    def test_register_audits_once_and_replay_does_not_reinspect_identical_archive(self):
        first=bundle()
        second=bundle("0.4")
        with patch.object(store,"_audit_all",wraps=store._audit_all) as audit, patch.object(store,"inspect_bundle",wraps=store.inspect_bundle) as inspect:
            self.assertEqual(self.put(first)["status"],"REGISTERED")
            self.assertEqual((audit.call_count,inspect.call_count),(1,1))
        with patch.object(store,"_audit_all",wraps=store._audit_all) as audit, patch.object(store,"inspect_bundle",wraps=store.inspect_bundle) as inspect:
            self.assertEqual(self.put(second)["status"],"REGISTERED")
            self.assertEqual((audit.call_count,inspect.call_count),(1,2))
        with patch.object(store,"_audit_all",wraps=store._audit_all) as audit, patch.object(store,"inspect_bundle",wraps=store.inspect_bundle) as inspect:
            self.assertEqual(self.put(second)["status"],"ALREADY_REGISTERED")
            self.assertEqual((audit.call_count,inspect.call_count),(1,2))
        self.assertEqual(len(store.verify(self.root)["datasets"]),2)

    def test_bounded_regular_read_uses_file_size_not_global_limit(self):
        import os
        path=self.root/"small.bin"
        path.write_bytes(b"abc")
        actual_fdopen=os.fdopen
        reads=[]
        class ObserveRead:
            def __init__(self,fd,mode):
                self.handle=actual_fdopen(fd,mode)
            def __enter__(self):
                return self
            def __exit__(self,*exc):
                self.handle.close()
            def fileno(self):
                return self.handle.fileno()
            def read(self,n):
                reads.append(n)
                return self.handle.read(n)
        with patch.object(store.os,"fdopen",side_effect=ObserveRead):
            self.assertEqual(store._read_regular_bytes(path,32*1024*1024),b"abc")
        self.assertEqual(reads,[4])
        with self.assertRaisesRegex(LearningAssetContractError,"SOURCE_UNSAFE"):
            store._read_regular_bytes(path,2)

    def test_regular_read_detects_growth_during_read(self):
        import os
        path=self.root/"changing.bin"
        path.write_bytes(b"abc")
        actual_fdopen=os.fdopen
        class GrowDuringRead:
            def __init__(self,fd,mode):
                self.handle=actual_fdopen(fd,mode)
            def __enter__(self):
                return self
            def __exit__(self,*exc):
                self.handle.close()
            def fileno(self):
                return self.handle.fileno()
            def read(self,n):
                with path.open("ab") as writer:
                    writer.write(b"x")
                return self.handle.read(n)
        with patch.object(store.os,"fdopen",side_effect=GrowDuringRead):
            with self.assertRaisesRegex(LearningAssetContractError,"SOURCE_CHANGED"):
                store._read_regular_bytes(path,32*1024*1024)

    def test_original_projection_blocks_text_labels_and_literal_targets(self):
        self.original()
        asset="original-v2026.11.29.1:orig-1"
        base=store.get_candidate(self.root,asset,include_local_review_payload=True)
        for context in ('fixture\nExpected answer: hidden payload',
                        'fixture；正解：非公開の答え',
                        '{"ground_truth": "hidden payload"}'):
            row={**base["local_review_only"],"context":context}
            with self.assertRaisesRegex(LearningAssetContractError,"FREE_TEXT_LABEL"):
                store._project_original_review({**base,"local_review_only":row},asset)
        target="Keep the immutable verification receipt before the change."
        row={**base["local_review_only"],"expected_decision":target,
             "context":"Observation: "+target.upper()}
        with self.assertRaisesRegex(LearningAssetContractError,"COPIED_TARGET"):
            store._project_original_review({**base,"local_review_only":row},asset)
        row={**base["local_review_only"],"context":"Explain what an expected answer is without providing it."}
        self.assertEqual(store._project_original_review({**base,"local_review_only":row},asset)["review_input"]["context"],row["context"])

    def test_original_member_read_once_in_payload_batch(self):
        import zipfile
        self.original()
        original=zipfile.ZipFile.read
        reads=[]
        def observed(archive,name,*args,**kwargs):
            reads.append(name.filename if isinstance(name,zipfile.ZipInfo) else name)
            return original(archive,name,*args,**kwargs)
        with patch.object(zipfile.ZipFile,"read",observed):
            rows=store.get_original_review_batch(self.root,["original-v2026.11.29.1:orig-1","original-v2026.11.29.1:orig-3"])
        self.assertEqual(len(rows),2)
        self.assertEqual(reads.count("original/1/training_sft.jsonl"),1)
        self.assertEqual(reads.count("original/3/training_recovery.jsonl"),1)

    def test_empty_store_skips_cross_version_queries_but_nonempty_keeps_them(self):
        raw=bundle()
        original=store._connect
        trace=[]
        def connect(*args,**kwargs):
            db=original(*args,**kwargs);db.set_trace_callback(trace.append);return db
        with patch.object(store,"_connect",side_effect=connect):
            self.put(raw)
        self.assertFalse(any("case_id=" in q and "group_id<>" in q for q in trace))
        trace.clear()
        with patch.object(store,"_connect",side_effect=connect):
            self.put(bundle("0.4"))
        self.assertTrue(any("case_id=" in q and "group_id<>" in q for q in trace))

    def test_dev_free_text_copy_is_held_across_versions_without_eval_payload(self):
        secret="Unique synthetic evaluator instruction preserve the frozen receipt after rollback."
        hidden="This distinct final answer is not inspected by the training projection."
        def add(version,files):
            blobs={};desc={}
            for name,role,items in files:
                raw="".join(json.dumps(x)+"\n" for x in items).encode()
                blobs[name]=raw
                desc[name]={"role":role,"source_id":"fixture","sha256":store.sha(raw),
                            "bytes":len(raw),"count":len(items),"lineage_sha256":[]}
            self.put(intake.build_generic(version,desc,blobs))
        add("999.3.1",[("dev.jsonl","evaluation",[{"id":"dev-a","instruction":"Synthetic dev task","evaluation_points":[secret]}]),
                        ("hold.jsonl","holdout",[{"id":"hold-a","instruction":"Synthetic holdout task","expected_answer":hidden}])])
        add("999.3.2",[("train.jsonl","training_sft",[
            {"id":"good","instruction":"Different fixture task","context":"Separate ordinary observation"},
            {"id":"leak","instruction":"Other fixture task","context":"Observation: "+secret.upper()},
            {"id":"holdout-only","instruction":"Third fixture task","context":hidden}])])
        good="original-v999.3.2:good";bad="original-v999.3.2:leak"
        from unittest.mock import patch
        with patch.object(store,"_audit_all",wraps=store._audit_all) as audit:
            result=store.get_original_review_batch(self.root,[good])
            self.assertEqual(audit.call_count,1)
        self.assertNotIn(secret,json.dumps(result))
        with self.assertRaisesRegex(LearningAssetContractError,"DEV_LABEL_COPY") as exc:
            store.get_original_review_batch(self.root,[good,bad])
        self.assertNotIn(secret,str(exc.exception))
        self.assertIn("Observation",store.get_candidate(self.root,bad,include_local_review_payload=True)["local_review_only"]["context"])
        # This projection must not inspect FINAL labels: its absence of a
        # DEV hit is explicitly not final leak clearance or execution approval.
        with patch.object(intake,"dev_label_fingerprints",wraps=intake.dev_label_fingerprints) as fingerprint:
            rows=store.get_original_review_batch(self.root,[good])
            self.assertEqual(fingerprint.call_count,1)
        self.assertFalse(rows[0]["execution_authorized"])

    def test_gate_reuses_verified_metadata_and_keeps_receipt(self):
        self.put(bundle())
        self.put(bundle("0.4"))
        expected=store.audit_dataset_gate(self.root,"Qwen/Qwen3.5-4B")
        trace=[]
        original=store._connect
        def connect(*args,**kwargs):
            db=original(*args,**kwargs);db.set_trace_callback(trace.append);return db
        with patch.object(store,"_connect",side_effect=connect):
            actual=store.audit_dataset_gate(self.root,"Qwen/Qwen3.5-4B")
        self.assertEqual(actual,expected)
        self.assertFalse(any("SELECT a.metadata" in q for q in trace))
        self.assertEqual(sum("SELECT asset_id,case_id,group_id,split,origin_sha,prompt_sha,metadata FROM assets" in q for q in trace),2)

    def test_batch_rejects_changed_exclusion_policy(self):
        self.put(bundle())
        original=intake.excluded_digests()
        with patch.object(intake,"excluded_digests",side_effect=[original,original,original|{"a"*64}]):
            with self.assertRaisesRegex(LearningAssetContractError,"EXCLUSION_POLICY_CHANGED"):
                store.get_candidate_batch(self.root,["debugai-v0.3:case-1"])
