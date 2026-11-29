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
