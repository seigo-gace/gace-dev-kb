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

    def test_decision_queue_allows_new_plan_without_memory_reservation(self):
        from learning_asset_contract import LearningAssetContractError
        model={"target_model":"Qwen/Qwen3.5-4B","dev_holdout_digest":"b"*64}
        source={"repo":"Mapika/decider","revision":DECIDER_REVISION,"file":next(iter(DECIDER_BLOBS)),
                "file_sha256":"a"*64,"row_count":3}
        new=build_direct_decision_training_plan([source],model,2)
        queue=new["queue"]
        self.assertTrue(all("memory_reservation_bytes" not in e for e in queue))
        self.assertEqual(next_native_training([],lambda:queue,interleaved=True),queue[0])
        self.assertEqual(next_native_training([queue[0]["run_id"]],lambda:queue),queue[1])
        # Historical plan identity and IDs stay exactly as before.
        legacy_model={**model,"memory_reservation_bytes":14*1024**3}
        legacy=build_direct_decision_training_plan([source],legacy_model,2)
        from learning_asset_store import _dump,sha
        span={**source,"row_start":0,"row_count":2}
        expected="decision-"+sha(_dump([legacy_model,None,span]).encode())[:40]
        self.assertEqual(legacy["queue"][0]["run_id"],expected)
        self.assertEqual(next_native_training([],lambda:legacy["queue"]),legacy["queue"][0])
        with self.assertRaises(LearningAssetContractError):
            next_native_training([],lambda:[{**model,"dataset_version":"direct-native-sft"}])

    def test_independent_lineages_keep_legacy_first_pass_observation(self):
        model={"target_model":"Qwen/Qwen3.5-4B","dev_holdout_digest":"b"*64,
               "memory_reservation_bytes":24*1024**3}
        ordinary=[{**model,"dataset_version":"direct-native-sft"+str(i),
                   "previous_version":None if i==0 else "direct-native-sft"+str(i-1)}
                  for i in range(3)]
        source={"repo":"Mapika/decider","revision":DECIDER_REVISION,"file":next(iter(DECIDER_BLOBS)),
                "file_sha256":"a"*64,"row_count":5}
        decision=build_direct_decision_training_plan([source],model,1)["queue"]
        q=ordinary+decision
        completed=[]
        for expected in (decision[0],decision[1],decision[2],ordinary[0],decision[3],decision[4],ordinary[1],ordinary[2]):
            self.assertEqual(next_native_training(completed,lambda:q,interleaved=True),expected)
            completed.append(expected.get("run_id",expected["dataset_version"]))
        self.assertIsNone(next_native_training(completed,lambda:q,interleaved=True))
        self.assertEqual(next_native_training([ordinary[0]["dataset_version"]],lambda:q),ordinary[1])
        self.assertEqual(next_native_training([ordinary[0]["dataset_version"]],lambda:q,interleaved=True),decision[0])

    def test_alternate_preserves_denied_predecessor_and_independent_lane(self):
        from learning_asset_contract import LearningAssetContractError
        model={"target_model":"Qwen/Qwen3.5-4B","dev_holdout_digest":"b"*64,
               "memory_reservation_bytes":24*1024**3}
        sft=[{**model,"dataset_version":"direct-native-sft"+str(i),
              "previous_version":None if i==0 else "direct-native-sft"+str(i-1)} for i in range(2)]
        source={"repo":"Mapika/decider","revision":DECIDER_REVISION,"file":next(iter(DECIDER_BLOBS)),
                "file_sha256":"a"*64,"row_count":2}
        decision=build_direct_decision_training_plan([source],model,1)["queue"]
        q=sft+decision
        self.assertEqual(next_native_training([],lambda:q,interleaved=True),decision[0])
        self.assertEqual(next_native_training([],lambda:q,interleaved=True,denied=decision[0]["dataset_version"]),sft[0])
        done=[decision[0]["run_id"]]
        self.assertEqual(next_native_training(done,lambda:q,interleaved=True,denied=decision[1]["dataset_version"]),sft[0])
        self.assertEqual(next_native_training(done,lambda:q,interleaved=True),decision[1])
        with self.assertRaises(LearningAssetContractError):
            next_native_training(done,lambda:q,interleaved=True,denied=sft[0]["dataset_version"])
        self.assertIsNone(next_native_training([],lambda:sft,interleaved=True,denied=sft[0]["dataset_version"]))

    def test_continuous_migration_preserves_exact_prefix_and_all_remaining_rows(self):
        import learning_asset_public_intake as intake
        from learning_asset_contract import LearningAssetContractError
        model={"target_model":"Qwen/Qwen3.5-4B","dev_holdout_digest":"b"*64}
        source={"repo":intake.SARGEDEV_REPO,"revision":intake.SARGEDEV_REVISION,"file":"train.jsonl",
                "file_sha256":intake.SARGEDEV_TRAIN_SHA256,"row_count":655806}
        legacy=build_direct_decision_training_plan([source],model,16)
        prefix=[e["run_id"] for e in legacy["queue"][:98]]
        continuous=build_direct_decision_training_plan([source],model,16,completed_legacy_prefix=prefix)
        self.assertEqual(continuous["queue"][:98],legacy["queue"][:98])
        self.assertEqual(len(continuous["queue"]),99)
        tail=continuous["queue"][-1]
        self.assertEqual(tail["previous_version"],prefix[-1])
        span=continuous["direct_sources_by_version"][tail["dataset_version"]]
        self.assertEqual((span["row_start"],span["row_count"]),(1568,654238))
        self.assertEqual(next_native_training(prefix,lambda:continuous["queue"]),tail)
        self.assertEqual(sum(s["row_count"] for s in continuous["direct_sources_by_version"].values()),source["row_count"])
        self.assertEqual(len(build_direct_decision_training_plan([source],model,16,completed_legacy_prefix=[])["queue"]),1)
        with self.assertRaisesRegex(LearningAssetContractError,"CONTINUOUS_PREFIX"):
            build_direct_decision_training_plan([source],model,16,completed_legacy_prefix=prefix[1:])

    def test_sargedev_train_only_and_existing_lineage(self):
        import learning_asset_public_intake as intake
        from learning_asset_contract import LearningAssetContractError
        model={"target_model":"Qwen/Qwen3.5-4B","dev_holdout_digest":"b"*64,"memory_reservation_bytes":24*1024**3}
        source={"repo":intake.SARGEDEV_REPO,"revision":intake.SARGEDEV_REVISION,"file":"train.jsonl",
                "file_sha256":intake.SARGEDEV_TRAIN_SHA256,"row_count":3}
        plan=build_direct_decision_training_plan([source],model,2)
        self.assertEqual(len(plan["queue"]),2)
        self.assertEqual(sum(s["row_count"] for s in plan["direct_sources_by_version"].values()),3)
        with self.assertRaises(LearningAssetContractError):
            build_direct_decision_training_plan([{**source,"file":"test_set_30k.jsonl"}],model,2)
