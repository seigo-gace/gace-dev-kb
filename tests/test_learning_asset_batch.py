"""Regression coverage for the existing store single-snapshot batch reader."""
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
import learning_asset_store as store
from learning_asset_contract import LearningAssetContractError
from test_learning_asset_store import bundle

class CandidateBatchTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=pathlib.Path(self.temp.name)
        (self.root/"data").mkdir()
        raw=bundle()
        archive=self.root/"input.zip"
        archive.write_bytes(raw)
        store.register(self.root,archive,store.sha(raw))
        self.ids=["debugai-v0.3:case-1","debugai-v0.3:case-2"]

    def test_same_snapshot_one_audit_and_order(self):
        expected=[store.get_candidate(self.root,i,include_local_review_payload=True) for i in reversed(self.ids)]
        with patch.object(store,"_audit_all",wraps=store._audit_all) as audit:
            actual=store.get_candidate_batch(self.root,list(reversed(self.ids)),include_local_review_payload=True)
            self.assertEqual(audit.call_count,1)
        self.assertEqual(actual,expected)
        self.assertEqual(store.get_candidate_batch(self.root,self.ids),[x["metadata"] for x in reversed(expected)])

    def test_atomic_failure_and_validation(self):
        cases=[([self.ids[0],"debugai-v0.3:eval-1"],"EVALUATION_ISOLATED"),
               ([self.ids[0],"debugai-v0.3:missing"],"ASSET_NOT_FOUND"),
               ([self.ids[0],self.ids[0]],"BATCH_DUPLICATE_ID"),
               ([],"BATCH_IDS_INVALID")]
        for ids,code in cases:
            with self.subTest(code=code):
                with self.assertRaisesRegex(LearningAssetContractError,code):
                    store.get_candidate_batch(self.root,ids,include_local_review_payload=True)
        self.assertEqual(len(store.get_candidate_batch(self.root,self.ids)),2)

    def test_payload_read_reuses_validated_member_bytes(self):
        import zipfile
        original=zipfile.ZipFile.read
        reads=[]
        def observed(archive,name,*args,**kwargs):
            reads.append(name.filename if isinstance(name,zipfile.ZipInfo) else name)
            return original(archive,name,*args,**kwargs)
        with patch.object(zipfile.ZipFile,"read",observed):
            rows=store.get_candidate_batch(self.root,self.ids,include_local_review_payload=True)
        self.assertEqual([r["metadata"]["learning_asset_id"] for r in rows],self.ids)
        for name in store.MEMBERS:
            self.assertEqual(reads.count(name),1,name)

    def test_batch_uses_validated_metadata_without_per_asset_sql_or_archive_reread(self):
        original=store._connect
        trace=[]
        def connect(*args,**kwargs):
            db=original(*args,**kwargs);db.set_trace_callback(trace.append);return db
        with patch.object(store,"_connect",side_effect=connect):
            rows=store.get_candidate_batch(self.root,self.ids,include_local_review_payload=True)
        self.assertEqual(len(rows),2)
        self.assertFalse(any("WHERE a.asset_id=" in q for q in trace))
        self.assertFalse(any("SELECT archive_sha,archive,manifest FROM datasets WHERE version=" in q for q in trace))
        self.assertEqual(sum("SELECT asset_id,case_id,group_id,split,origin_sha,prompt_sha,metadata FROM assets" in q for q in trace),1)

    def test_tamper_rejected_before_return(self):
        path=self.root/"data"/"learning"/"learning-assets.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            db.execute("UPDATE assets SET origin_sha='bad' WHERE case_id='case-2'")
            db.commit()
        with self.assertRaisesRegex(LearningAssetContractError,"INDEX_MISMATCH"):
            store.get_candidate_batch(self.root,self.ids,include_local_review_payload=True)


    def test_formal_consumption_is_idempotent_and_blocks_reuse(self):
        # Synthetic immutable snapshot and owner readback: no actual rights or training grant.
        version="formal-test-v1"
        model="Qwen/Qwen3.5-4B"
        snapshot={"dataset_version":version,"target_model":model,"dataset_digest":"a"*64,
                  "rights_receipt_sha256":"b"*64,"asset_ids":[self.ids[0]],"logical_batch_digest":"1"*64,
                  "dev_holdout_digest":"1"*64}
        raw=store._dump(snapshot)
        with closing(store._connect(self.root,create=True)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS formal_training_snapshots(version TEXT PRIMARY KEY,snapshot_sha TEXT NOT NULL,metadata TEXT NOT NULL)")
            db.execute("INSERT INTO formal_training_snapshots VALUES(?,?,?)",(version,store.sha(raw.encode()),raw))
            db.commit()
        def read(ver,digest):
            self.assertEqual((ver,digest),(version,"a"*64))
            body={"schema":"gace.ai-core.training-consumption/v1","stage":"TRAINED",
                  "binding":{"run_id":"run-1","model":model,"checkpoint_revision":"base","dataset_version":version,
                             "manifest_sha256":"c"*64,"artifact_sha256":"d"*64},
                  "owner_binding":{"run_id":"run-1","writer_id":"writer-1","generation":1,
                                   "binding_sha256":"e"*64,"dispatch_request_id":"exec-1","dispatch_packet_digest":"f"*64,
                                   "dataset_digest":"a"*64,"holdout_digest":"1"*64,"checkpoint_manifest_sha256":"2"*64},
                  "trained_receipt_digest":"3"*64,"trained_receipt_sha256":"4"*64,"rights_receipt_sha256":"b"*64}
            return dict(body,consumption_digest=store.sha(store._dump(body).encode()))
        def record(reader):
            return store.record_formal_training_consumption(self.root,dataset_version=version,read_core_consumption=reader)
        self.assertEqual(record(read),record(read))
        self.assertEqual(store.read_formal_training_consumption(self.root,version),read(version,"a"*64))
        def changed(ver,digest):
            value=read(ver,digest)
            value["trained_receipt_digest"]="5"*64
            value["consumption_digest"]=store.sha(store._dump({k:v for k,v in value.items() if k!="consumption_digest"}).encode())
            return value
        with self.assertRaisesRegex(LearningAssetContractError,"CONSUMPTION_CONFLICT"):
            record(changed)
        # The existing owner queue automatically resolves the successor
        # using the actual committed consumption record, not caller rows.
        queue=[{"dataset_version":version,"dev_holdout_digest":"1"*64},
               {"dataset_version":"next-v2","dev_holdout_digest":"1"*64}]
        selection={"dataset_version":"next-v2","target_model":model,"asset_ids":self.ids,
                   "evaluation_snapshot_sha256":"a"*64,"policy_revision":"policy-v1",
                   "full_replay":{"dataset_version":version,"consumption_digest":read(version,"a"*64)["consumption_digest"]}}
        args={"target_model":model,"parent_version":version,"parent_consumption_digest":read(version,"a"*64)["consumption_digest"],
              "read_queue":lambda _:queue,"read_selection":lambda _:selection}
        expected={"dataset_version":"next-v2","target_model":model,"dev_holdout_digest":"1"*64,
                  "parent_version":version,"parent_consumption_digest":args["parent_consumption_digest"]}
        self.assertEqual(store.read_next_formal_replay(self.root,**args),expected)
        self.assertEqual(store.read_next_formal_replay(self.root,**args),expected)
        with self.assertRaisesRegex(LearningAssetContractError,"REPLAY_PARENT_NOT_CONSUMED"):
            store.read_next_formal_replay(self.root,**{**args,"parent_consumption_digest":"0"*64})
        with self.assertRaisesRegex(LearningAssetContractError,"REPLAY_BINDING"):
            store.read_next_formal_replay(self.root,**{**args,"read_selection":lambda _:{**selection,"asset_ids":[self.ids[0]]}})
        self.assertIsNone(store.read_next_formal_replay(self.root,**{**args,"read_queue":lambda _:queue[:1]}))
        # Explicit full replay must be a new strict superset, bound to an
        # actual consumed parent. Neither renamed duplicates nor invented
        # consumption digests authorize replay.
        with closing(store._connect(self.root)) as db:
            nxt={"dataset_version":"next-v2","target_model":model,"asset_ids":self.ids,"dev_holdout_digest":"1"*64,
                 "logical_batch_digest":"2"*64,
                 "full_replay":{"dataset_version":version,"consumption_digest":read(version,"a"*64)["consumption_digest"]}}
            retained=store._assert_batch_not_previously_consumed(db,nxt)
            self.assertEqual(retained,{self.ids[0]})
            old_row={"source_asset_id":self.ids[0],"teacher_model":None,"provenance":"local_independently_verified"}
            new_row={"source_asset_id":self.ids[1],"teacher_model":"deepseek/deepseek-v4.1-flash-1017",
                     "provenance":"case_teacher_verified"}
            self.assertEqual(store._teacher_replay_retained([old_row,new_row],retained),[self.ids[0]])
            for rows,allowed in (([old_row,new_row],set()),([old_row],retained),
                                  ([old_row,{**new_row,"teacher_model":None}],retained),
                                  ([old_row,{**new_row,"provenance":"local_independently_verified"}],retained)):
                with self.assertRaisesRegex(LearningAssetContractError,"TEACHER_ONLY_REQUIRED"):
                    store._teacher_replay_retained(rows,allowed)
            with self.assertRaisesRegex(LearningAssetContractError,"REPLAY_BINDING"):
                store._assert_batch_not_previously_consumed(db,{**nxt,"asset_ids":[self.ids[0]]})
            with self.assertRaisesRegex(LearningAssetContractError,"REPLAY_PARENT_NOT_CONSUMED"):
                store._assert_batch_not_previously_consumed(db,{**nxt,"full_replay":{**nxt["full_replay"],"consumption_digest":"0"*64}})
            with self.assertRaisesRegex(LearningAssetContractError,"CONSUMED_ASSET_OVERLAP"):
                store._assert_batch_not_previously_consumed(db,{k:v for k,v in nxt.items() if k!="full_replay"})
        with self.assertRaisesRegex(LearningAssetContractError,"BATCH_ALREADY_CONSUMED"):
            store.read_authorized_verified_batch(self.root,dataset_version=version,asset_ids=self.ids,target_model=model,
                evaluation_snapshot_sha256="1"*64,policy_revision="policy-v1",
                read_rights=lambda *_:None,read_verified_row=lambda *_:None,normalize_rows=lambda *_:None)



    def test_next_batch_rejects_partial_overlap_and_cross_version_identity(self):
        model="Qwen/Qwen3.5-4B"
        old={"dataset_version":"old-batch","target_model":model,
             "asset_ids":[self.ids[0]],"logical_batch_digest":"a"*64}
        raw=store._dump(old)
        with closing(store._connect(self.root,create=True)) as db:
            db.execute("CREATE TABLE formal_training_snapshots(version TEXT PRIMARY KEY,snapshot_sha TEXT NOT NULL,metadata TEXT NOT NULL)")
            db.execute("INSERT INTO formal_training_snapshots VALUES(?,?,?)",(old["dataset_version"],store.sha(raw.encode()),raw))
            store._formal_consumption_table(db)
            db.execute("INSERT INTO formal_training_consumptions VALUES(?,?,?,?,?,?)",
                       (old["dataset_version"],model,"run-old","dispatch-old","c"*64,"{}"))
            candidate={"dataset_version":"next-batch","target_model":model,
                       "asset_ids":self.ids,"logical_batch_digest":"b"*64}
            with self.assertRaisesRegex(LearningAssetContractError,"CONSUMED_ASSET_OVERLAP"):
                store._assert_batch_not_previously_consumed(db,candidate)
            candidate["asset_ids"]=[self.ids[1]]
            store._assert_batch_not_previously_consumed(db,candidate)
            record={"case_id":"case-1","example_group_id":"group-1","split":"train","source_sha256":"d"*64}
            candidate["asset_ids"]=["new-version:case-1"]
            candidate["stable_asset_identities"]=[store.stable_asset_identity(record)]
            with self.assertRaisesRegex(LearningAssetContractError,"CONSUMED_ASSET_OVERLAP"):
                store._assert_batch_not_previously_consumed(db,candidate,verified_records={self.ids[0]:record})
            # Model-specific learning remains independent.
            candidate["target_model"]="Qwen/Qwen2.5-Coder-7B-Instruct"
            store._assert_batch_not_previously_consumed(db,candidate,verified_records={self.ids[0]:record})
            # Reconciliation of the original completed version remains legal.
            store._assert_batch_not_previously_consumed(db,old,exclude_same_version=True)
            # Newly published snapshots carry stable identities directly.
            old["stable_asset_identities"]=[store.stable_asset_identity(record)]
            raw=store._dump(old)
            db.execute("UPDATE formal_training_snapshots SET snapshot_sha=?,metadata=? WHERE version=?",
                       (store.sha(raw.encode()),raw,old["dataset_version"]))
            candidate["target_model"]=model
            with self.assertRaisesRegex(LearningAssetContractError,"CONSUMED_ASSET_OVERLAP"):
                store._assert_batch_not_previously_consumed(db,candidate)

    def test_auto_coverage_rejects_mutated_owner_readback_and_expiry(self):
        need="a"*64
        value={"schema":"gace.kb.auto-coverage/v1","need_digest":need,
               "decision":"COVERED","topic":"debugging","asset_refs":[self.ids[0]],
               "evidence_sha256":"b"*64,"owner_id":"coverage-owner","expires_at":200}
        def reader(callback):
            return store.create_formal_owner_readers(self.root,
                read_selection=lambda *_:None,read_rights=lambda *_:None,
                read_verified_row=lambda *_:None,normalize_rows=lambda *_:None,
                read_owner_consumption=lambda *_:None,read_independent_dev=lambda *_:None,
                read_coverage_decision=callback)["read_auto_coverage"]
        with patch("time.time",return_value=100):
            result=reader(lambda _:value)(need)
            self.assertEqual(result,value)
            self.assertIsNot(result,value)
            calls=[]
            def changed(_):
                calls.append(1)
                if len(calls)==2:value["asset_refs"].append(self.ids[1])
                return value
            with self.assertRaisesRegex(LearningAssetContractError,"COVERAGE_CHANGED"):
                reader(changed)(need)
        with patch("time.time",side_effect=[100,200]):
            with self.assertRaisesRegex(LearningAssetContractError,"COVERAGE_CHANGED"):
                reader(lambda _:value)(need)


    def test_teacher_practice_excludes_only_individually_unavailable_rights(self):
        model="Qwen/Qwen3.5-4B"; version="selected-v1"
        selection={"dataset_version":version,"target_model":model,"asset_ids":self.ids,
                   "evaluation_snapshot_sha256":"a"*64,"policy_revision":"current"}
        def rights(binding):
            return {"schema":"gace.rights-confirmation.v1","binding":binding,
                    "receipt_id":"fixture","owner_id":"fixture-owner","evidence_sha256":"c"*64,
                    "issued_at":10,"expires_at":20,"revocation_state":"not_revoked","decision":"allowed"}
        def read_case(reader,partial=True):
            return store.read_selected_student_practice(self.root,target_model=model,dataset_version=version,
                dev_holdout_digest="b"*64,read_selection=lambda _:selection,read_rights=reader,allow_partial=partial)
        def selective(binding):
            result=rights(binding)
            if binding["asset_id"]==self.ids[1]:result["decision"]="denied"
            return result
        before=(self.root/"data"/"learning"/"learning-assets.sqlite3").read_bytes()
        with patch("time.time",return_value=15),patch.object(store,"_project_original_review",
                side_effect=lambda row,aid:{"asset_id":aid,"review_input":{"instruction":"fixture"}}):
            self.assertEqual([e["asset_id"] for e in read_case(selective)["exercises"]],[self.ids[0]])
            with self.assertRaisesRegex(LearningAssetContractError,"RECEIPT_DENIED"):
                read_case(selective,False)
            def absent(binding):
                if binding["asset_id"]==self.ids[1]:raise KeyError(binding["asset_id"])
                return rights(binding)
            self.assertEqual([e["asset_id"] for e in read_case(absent)["exercises"]],[self.ids[0]])
            counts={}; grants={}
            def revoked_during_readback(binding):
                aid=binding["asset_id"]
                counts[aid]=counts.get(aid,0)+1
                result=rights(binding)
                grants[aid]=dict(result)
                if aid==self.ids[1] and counts[aid]>1:result["decision"]="denied"
                return result
            result=read_case(revoked_during_readback)
            self.assertEqual([e["asset_id"] for e in result["exercises"]],[self.ids[0]])
            self.assertEqual(result["rights_receipt_sha256"],store.sha(store._dump([grants[self.ids[0]]]).encode()))
            counts.clear()
            with self.assertRaisesRegex(LearningAssetContractError,"RECEIPT_DENIED"):
                read_case(revoked_during_readback,False)
            with self.assertRaisesRegex(LearningAssetContractError,"NO_AUTHORIZED_CASES"):
                read_case(lambda b:{**rights(b),"decision":"denied"})
            with self.assertRaisesRegex(LearningAssetContractError,"BINDING_MISMATCH"):
                read_case(lambda b:{**rights(b),"binding":{}})
            with self.assertRaises(KeyError):
                read_case(lambda b:(_ for _ in ()).throw(KeyError("owner-error")))
        self.assertEqual((self.root/"data"/"learning"/"learning-assets.sqlite3").read_bytes(),before)

    def test_selected_practice_reads_only_owner_selected_originals_before_consumption(self):
        model="Qwen/Qwen3.5-4B"; version="selected-v1"
        selection={"dataset_version":version,"target_model":model,"asset_ids":self.ids,
                   "evaluation_snapshot_sha256":"a"*64,"policy_revision":"current"}
        req={"dataset_version":version,"target_model":model,"dev_holdout_digest":"b"*64}
        before=(self.root/"data"/"learning"/"learning-assets.sqlite3").read_bytes()
        def read_selection(value):
            self.assertEqual(value,req)
            return selection
        def rights(binding):
            return {"schema":"gace.rights-confirmation.v1","binding":binding,
                    "receipt_id":"fixture","owner_id":"fixture-owner","evidence_sha256":"c"*64,
                    "issued_at":10,"expires_at":20,"revocation_state":"not_revoked","decision":"allowed"}
        readers=store.create_formal_owner_readers(self.root,read_selection=read_selection,read_rights=rights,
            read_verified_row=lambda *_:self.fail("trainer must not run"),normalize_rows=lambda *_:self.fail("normalizer must not run"),
            read_owner_consumption=lambda *_:self.fail("consumption must not run"),read_independent_dev=lambda *_:self.fail("DEV must not be read"))
        # Existing legacy fixture is not an owner original; preserve the real projector's refusal.
        with patch("time.time",return_value=15):
            with self.assertRaisesRegex(LearningAssetContractError,"ORIGINAL_REVIEW_METADATA_INVALID"):
                readers["read_selected_student_practice"](model,version,"b"*64)
            with patch.object(store,"_project_original_review",side_effect=lambda row,aid:{"asset_id":aid,"review_input":{"instruction":"fixture"}}):
                result=readers["read_selected_student_practice"](model,version,"b"*64)
                self.assertEqual(result["scope"],"PRE_TRAINING_SELECTED")
                self.assertEqual([e["asset_id"] for e in result["exercises"]],self.ids)
                self.assertFalse(result["training_execution_authorized"])
                self.assertFalse(result["external_transmission_authorized"])
                self.assertNotIn("consumption_digest",result)
                self.assertEqual(result["practice_digest"],store.sha(store._dump({k:v for k,v in result.items() if k!="practice_digest"}).encode()))
            with patch.object(store,"read_formal_training_consumption",return_value={}):
                with self.assertRaisesRegex(LearningAssetContractError,"ALREADY_CONSUMED"):
                    readers["read_selected_student_practice"](model,version,"b"*64)
        self.assertEqual((self.root/"data"/"learning"/"learning-assets.sqlite3").read_bytes(),before)


if __name__=="__main__":
    unittest.main()
