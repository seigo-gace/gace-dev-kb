"""ACTIVE source reuse regression without training grants."""
import json,pathlib,sys,tempfile,unittest
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
import learning_asset_store as store
from learning_asset_contract import LearningAssetContractError

class ReusableEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=pathlib.Path(self.temp.name)
        d=self.root/"data"
        self.current=d/"knowledge-sources"/"accepted"/"modulecatalog-reusable-current"
        self.current.mkdir(parents=True)
        self.marker=d/"knowledge-records"/"modulecatalog-reusable-active.json"
        self.marker.parent.mkdir()
        self.commit="a"*40
        self.receipt=d/"knowledge-intake"/"modulecatalog"/"receipts"/(self.commit+".json")
        self.receipt.parent.mkdir(parents=True)
        self.state=self.current/"runtime-state.json"
        self.case={"case_id":"case-1","parent_asset_id":"asset-1","scenario":None,"input":None,"expected":["assertion"],"actual":None,"result":"PASS","source_test":"tests/example.py","test_content":"assert value == expected"}
        self.meta={"knowledge_id":"unit-1","parent_asset_id":"asset-1","_gace":{"commit":self.commit},"verification":{"status":"verified"}}
        self.write_snapshot()
    def write_snapshot(self):
        blobs={"cases.jsonl":(json.dumps(self.case)+"\n").encode(),"knowledge-metadata.jsonl":(json.dumps(self.meta)+"\n").encode(),"delivery-manifest.json":b"{}"}
        authority={"status":"ACTIVE","catalogCommit":self.commit,"projectionSchemaVersion":2,"caseCount":1,"knowledgeUnitCount":1}
        for field,name in zip(("casesSha256","knowledgeMetadataSha256","deliveryManifestSha256"),blobs):
            (self.current/name).write_bytes(blobs[name]);authority[field]=store.sha(blobs[name]).upper()
        for p in (self.marker,self.state,self.receipt):p.write_text(json.dumps(authority),encoding="utf-8")
    def test_reference_and_exact_local_material(self):
        result=store.read_reusable_case_evidence(self.root)
        ref=result["references"][0]
        self.assertEqual(ref["missing_training_fields"],["scenario","input","actual"])
        self.assertFalse(ref["training_ready"])
        self.assertNotIn("test_content",ref)
        self.assertFalse(result["execution_authorized"])
        material=store.read_reusable_case_evidence(self.root,case_ids=["case-1"],include_local_review_payload=True,expected_snapshot_sha256=result["snapshot_sha256"])
        self.assertEqual(material["references"][0]["local_review_only"],self.case)
        with self.assertRaisesRegex(LearningAssetContractError,"SNAPSHOT_REQUIRED"):
            store.read_reusable_case_evidence(self.root,case_ids=["case-1"],include_local_review_payload=True)
        with self.assertRaisesRegex(LearningAssetContractError,"SNAPSHOT_MISMATCH"):
            store.read_reusable_case_evidence(self.root,expected_snapshot_sha256="0"*64)
    def test_tamper_and_unverified_parent_denied(self):
        (self.current/"cases.jsonl").write_bytes(b"tampered")
        with self.assertRaisesRegex(LearningAssetContractError,"SIDECAR_HASH_MISMATCH"):
            store.read_reusable_case_evidence(self.root)
        self.meta["verification"]["status"]="candidate"
        self.write_snapshot()
        with self.assertRaisesRegex(LearningAssetContractError,"PARENT_PROVENANCE_INVALID"):
            store.read_reusable_case_evidence(self.root)
    def test_complete_source_case_not_auto_admitted(self):
        self.case.update(scenario="existing scenario",input={"x":1},actual={"x":1})
        self.write_snapshot()
        result=store.read_reusable_case_evidence(self.root)
        self.assertEqual(result["references"][0]["missing_training_fields"],[])
        self.assertEqual(result["training_ready_count"],0)
        self.assertFalse(result["references"][0]["execution_authorized"])
