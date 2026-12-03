import sys,pathlib,unittest
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
from learning_asset_store import build_direct_decision_training_plan,next_native_training
from learning_asset_public_intake import DECIDER_REVISION,DECIDER_BLOBS
class PublicDecisionQueueTests(unittest.TestCase):
    def test_multiple_original_files_and_continuity(self):
        sources=[{"repo":"Mapika/decider","revision":DECIDER_REVISION,"file":file,
                  "file_sha256":"a"*64,"row_count":3} for file in list(DECIDER_BLOBS)[:2]]
        model={"target_model":"Qwen/Qwen3.5-4B","dev_holdout_digest":"b"*64,
               "memory_reservation_bytes":24*1024**3}
        plan=build_direct_decision_training_plan(sources,model,2);q=plan["queue"]
        self.assertEqual(len(q),4)
        self.assertEqual(sum(x["row_count"] for x in plan["direct_sources_by_version"].values()),6)
        self.assertIsNone(q[0]["previous_version"])
        self.assertEqual(q[1]["previous_version"],q[0]["run_id"])
        self.assertEqual(next_native_training([q[0]["run_id"]],lambda:q),q[1])
        self.assertEqual(next_native_training([x["run_id"] for x in q],lambda:q),None)
        legacy={"dataset_version":"direct-native-sft","previous_version":None,**model}
        self.assertEqual(next_native_training([],lambda:[legacy]+q),legacy)
        self.assertEqual(next_native_training(["direct-native-sft"],lambda:[legacy]+q),q[0])
