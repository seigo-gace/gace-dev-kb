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
        excluded=intake.excluded_digests()|{self.old}
        patch.object(intake,"excluded_digests",return_value=excluded).start()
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

    def test_history_diagnosis_and_exact_restore_preserve_exclusion(self):
        self.corrupt("0.3")
        expected=store.get_candidate(self.root,"debugai-v0.4:case-1")
        audit=store.audit_excluded_history(self.root)
        self.assertEqual(audit["status"],"DAMAGED_HISTORY")
        self.assertEqual(audit["datasets"][0]["status"],"QUARANTINED_DAMAGED")
        self.assertEqual(audit["datasets"][0]["actual_sha256"],store.sha(b"broken"))
        backup=self.dbpath.parent/"repair-backup.sqlite3"
        result=store.restore_excluded_archive(self.root,self.root/"old.zip",self.old,backup)
        self.assertEqual(result["status"],"RESTORED_EXCLUDED")
        self.assertTrue(result["excluded"])
        self.assertFalse(result["execution_authorized"])
        self.assertEqual(store.sha(backup.read_bytes()),result["backup_sha256"])
        with closing(sqlite3.connect(backup)) as db:
            self.assertEqual(db.execute("SELECT archive FROM datasets WHERE version='0.3'").fetchone()[0],b"broken")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM assets").fetchone()[0],8)
        self.assertEqual(store.audit_excluded_history(self.root)["status"],"PASS")
        self.assertEqual(store.verify(self.root)["status"],"PASS")
        self.assertEqual(store.get_candidate(self.root,"debugai-v0.4:case-1"),expected)
        with self.assertRaisesRegex(LearningAssetContractError,"SOURCE_EXCLUDED"):
            store.get_candidate(self.root,"debugai-v0.3:case-1")
        self.assertEqual(store.restore_excluded_archive(self.root,self.root/"old.zip",self.old,backup)["status"],"ALREADY_HEALTHY")

    def test_restore_refuses_wrong_original_active_and_existing_backup(self):
        self.corrupt("0.3")
        backup=self.dbpath.parent/"repair-backup.sqlite3"
        before=store.sha(self.dbpath.read_bytes())
        with self.assertRaisesRegex(LearningAssetContractError,"ORIGINAL_HASH_MISMATCH"):
            store.restore_excluded_archive(self.root,self.root/"active.zip",self.old,backup)
        active=store.sha((self.root/"active.zip").read_bytes())
        with self.assertRaisesRegex(LearningAssetContractError,"NOT_EXCLUDED"):
            store.restore_excluded_archive(self.root,self.root/"active.zip",active,backup)
        self.assertFalse(backup.exists())
        backup.write_bytes(b"existing backup")
        with self.assertRaises(FileExistsError):
            store.restore_excluded_archive(self.root,self.root/"old.zip",self.old,backup)
        self.assertEqual(backup.read_bytes(),b"existing backup")
        self.assertEqual(store.sha(self.dbpath.read_bytes()),before)

    def test_restore_refuses_metadata_or_active_damage(self):
        self.corrupt("0.3")
        backup=self.dbpath.parent/"repair-backup.sqlite3"
        with closing(sqlite3.connect(self.dbpath)) as db:
            db.execute("UPDATE assets SET origin_sha='bad' WHERE version='0.3'")
            db.commit()
        with self.assertRaisesRegex(LearningAssetContractError,"INDEX_MISMATCH"):
            store.restore_excluded_archive(self.root,self.root/"old.zip",self.old,backup)
        self.assertFalse(backup.exists())
        self.corrupt("0.4")
        with self.assertRaisesRegex(LearningAssetContractError,"ARCHIVE_SHA"):
            store.restore_excluded_archive(self.root,self.root/"old.zip",self.old,backup)
        self.assertFalse(backup.exists())

    def test_history_structural_damage_is_fatal(self):
        with closing(sqlite3.connect(self.dbpath)) as db:
            db.execute("UPDATE assets SET version='missing' WHERE version='0.3'")
            db.commit()
        with self.assertRaisesRegex(LearningAssetContractError,"INTEGRITY_FAILED"):
            store.audit_excluded_history(self.root)
