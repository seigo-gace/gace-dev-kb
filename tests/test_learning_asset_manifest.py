"""Manifest intake through the existing store, including exclusion and isolation."""
import pathlib,tempfile,unittest,sys,json
from unittest.mock import patch
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
import learning_asset_store as store
import learning_asset_original_intake as intake
from learning_asset_contract import LearningAssetContractError
from test_learning_asset_store import bundle

class ManifestIntakeTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=pathlib.Path(self.temp.name)
        (self.root/"data").mkdir()
        self.inbox=self.root/"inbox";self.inbox.mkdir()
    def write(self,version="2027.1.83",rows=None,lineage=None):
        rows=rows or {"new.jsonl":("training_sft",[{"id":"new-1","instruction":"brand new task","context":"fixture"},{"id":"new-2","instruction":"another new task","context":"fixture"}]),"eval.jsonl":("evaluation",[{"id":"eval-new","instruction":"independent fixture"}]),"hold.jsonl":("holdout",[{"id":"hold-new","instruction":"different held out task"}])}
        files={}
        for name,(role,records) in rows.items():
            raw=("".join(json.dumps(r)+"\n" for r in records)).encode()
            (self.inbox/name).write_bytes(raw)
            files[name]={"role":role,"source_id":"new-source-81","sha256":store.sha(raw),"bytes":len(raw),"count":len(records),"lineage_sha256":lineage or []}
        spec={"schema":intake.GENERIC_SCHEMA,"version":version,"files":files}
        path=self.inbox/"manifest.json";raw=json.dumps(spec).encode();path.write_bytes(raw)
        return path,store.sha(raw)
    def test_new_version_counts_repeat_and_review(self):
        p,h=self.write()
        a=store.register_original_manifest(self.root,p,h)
        self.assertEqual(a["status"],"REGISTERED")
        self.assertEqual(a["records"],4)
        self.assertEqual(store.register_original_manifest(self.root,p,h)["status"],"ALREADY_REGISTERED")
        self.assertEqual(store.get_original_review_batch(self.root,["original-v2027.1.83:new-1"])[0]["kind"],"sft")
        for case in ("eval-new","hold-new"):
            with self.assertRaisesRegex(LearningAssetContractError,"EVALUATION_ISOLATED"):
                store.get_candidate(self.root,"original-v2027.1.83:"+case)
        self.assertEqual(store.audit_dataset_gate(self.root,"Qwen/Qwen3.5-4B")["admitted_count"],0)
    def test_manifest_and_file_tamper(self):
        p,h=self.write()
        with self.assertRaisesRegex(LearningAssetContractError,"MANIFEST_HASH"):
            store.register_original_manifest(self.root,p,"0"*64)
        (self.inbox/"new.jsonl").write_text("bad")
        with self.assertRaisesRegex(LearningAssetContractError,"MEMBER_HASH"):
            store.register_original_manifest(self.root,p,h)
    def test_excluded_declared_lineage(self):
        p,h=self.write(lineage=[intake.EXCLUDED_ARCHIVE_SHA])
        with self.assertRaisesRegex(LearningAssetContractError,"SOURCE_EXCLUDED"):
            store.register_original_manifest(self.root,p,h)
    def test_repacked_old_candidate_rejected(self):
        raw=bundle();p=self.root/"old.zip";p.write_bytes(raw)
        old=store.sha(raw);store.register(self.root,p,old)
        p,h=self.write(rows={"new.jsonl":("training_sft",[{"id":"case-1","instruction":"new words","context":"fixture"}])})
        with patch.object(intake,"EXCLUDED_ARCHIVE_SHA",old):
            with self.assertRaisesRegex(LearningAssetContractError,"EXCLUDED_LINEAGE_REVIEW_REQUIRED"):
                store.register_original_manifest(self.root,p,h)
    def test_bad_path(self):
        p,h=self.write()
        d=json.loads(p.read_text());d["files"]["../bad.jsonl"]=d["files"].pop("new.jsonl")
        raw=json.dumps(d).encode();p.write_bytes(raw)
        with self.assertRaisesRegex(LearningAssetContractError,"MEMBER_NAME"):
            store.register_original_manifest(self.root,p,store.sha(raw))
