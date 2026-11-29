"""Historical exclusions cannot block active reads or hide active corruption."""
import pathlib,sys,tempfile,unittest,sqlite3
from contextlib import closing
from unittest.mock import patch
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
import learning_asset_store as store
import learning_asset_original_intake as intake
from learning_asset_contract import LearningAssetContractError
from test_learning_asset_store import bundle

class HistoricalIsolationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=pathlib.Path(self.temp.name)
        (self.root/"data").mkdir()
        old=bundle()
        self.old=store.sha(old)
        p=self.root/"old.zip";p.write_bytes(old)
        store.register(self.root,p,self.old)
        raw=bundle("0.4")
        p=self.root/"active.zip";p.write_bytes(raw)
        store.register(self.root,p,store.sha(raw))
        self.dbpath=self.root/"data"/"learning"/"learning-assets.sqlite3"
        self.addCleanup(patch.stopall)
        patch.object(intake,"EXCLUDED_ARCHIVE_SHA",self.old).start()
    def corrupt(self,version):
        with closing(sqlite3.connect(self.dbpath)) as db:
            db.execute("UPDATE datasets SET archive=? WHERE version=?",(b"broken",version))
            db.commit()
    def test_old_archive_not_expanded_in_active_read_or_gate(self):
        expected=store.get_candidate(self.root,"debugai-v0.4:case-1",include_local_review_payload=True)
        self.corrupt("0.3")
        with patch.object(store,"inspect_bundle",wraps=store.inspect_bundle) as inspect:
            self.assertEqual(store.get_candidate_batch(self.root,["debugai-v0.4:case-1"],include_local_review_payload=True),[expected])
            self.assertEqual(inspect.call_count,1)
            self.assertNotEqual(inspect.call_args.args[1],self.old)
        with patch.object(store,"inspect_bundle",wraps=store.inspect_bundle) as inspect:
            gate=store.audit_dataset_gate(self.root,"Qwen/Qwen3.5-4B")
            self.assertEqual(inspect.call_count,1)
        self.assertEqual(gate["excluded_counts"]["MASTER_SOURCE_EXCLUDED"],4)
        self.assertEqual(gate["audit_scope"],"ACTIVE_ONLY_EXCLUDED_HISTORY_NOT_VERIFIED")
        self.assertEqual(gate["admitted_count"],0)
        with self.assertRaisesRegex(LearningAssetContractError,"SOURCE_EXCLUDED"):
            store.get_candidate(self.root,"debugai-v0.3:case-1",include_local_review_payload=True)
        with self.assertRaisesRegex(LearningAssetContractError,"ARCHIVE_SHA"):
            store.verify(self.root)
    def test_active_damage_not_ignored(self):
        self.corrupt("0.4")
        with self.assertRaisesRegex(LearningAssetContractError,"ARCHIVE_SHA"):
            store.get_candidate_batch(self.root,["debugai-v0.4:case-1"])
        with self.assertRaisesRegex(LearningAssetContractError,"ARCHIVE_SHA"):
            store.audit_dataset_gate(self.root,"Qwen/Qwen3.5-4B")
    def test_database_foreign_key_damage_not_ignored(self):
        with closing(sqlite3.connect(self.dbpath)) as db:
            db.execute("UPDATE assets SET version='missing' WHERE version='0.3'")
            db.commit()
        with self.assertRaisesRegex(LearningAssetContractError,"INTEGRITY_FAILED"):
            store.get_candidate_batch(self.root,["debugai-v0.4:case-1"])
