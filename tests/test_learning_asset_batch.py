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

if __name__=="__main__":
    unittest.main()
