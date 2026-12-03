import sys,unittest,pathlib
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
from learning_asset_store import compose_direct_native_owner,build_direct_native_training_plan,sha,_dump
from learning_asset_public_intake import NATIVE_TEACHER_SOURCES
class DirectNativeOwnerTests(unittest.TestCase):
    def test_existing_owner_selection_from_file_ranges(self):
        model="Qwen/Qwen3.5-4B";repo,(rev,file)=next(iter(NATIVE_TEACHER_SOURCES.items()))
        rows=[["dev","a"*64,[{"role":"user","content":"dev"}]]]
        dd=sha(_dump(rows).encode())
        legacy={"read_selection":lambda r:{"legacy":True},"read_rights":lambda b:None,
                "read_independent_dev":lambda version,digest:{"dataset_version":version,"purpose":"DEV",
                    "rows_sha256":dd,"rows":rows,"evaluation_snapshot_sha256":"b"*64}}
        owner=compose_direct_native_owner(None,legacy,sources=[{"repo":repo,"revision":rev,"file":file,"file_sha256":"c"*64,"row_count":3}],
          model_plans=[{"target_model":model,"dev_holdout_digest":dd,"memory_reservation_bytes":24*1024**3}],
          batch_size=2,dev_versions={model:"old-dev"},checkpoint_manifests={model:"d"*64})
        queue=owner["read_native_training_queue"]()
        self.assertEqual(len(queue),2)
        for item in queue:
            v=item["dataset_version"];req={"dataset_version":v,"target_model":model,"dev_holdout_digest":dd}
            self.assertIn("direct_source",owner["read_selection"](req))
            self.assertEqual(owner["read_independent_dev"](v,dd)["rows"],rows)
        self.assertIs(owner["read_rights"],legacy["read_rights"])
        self.assertEqual(owner["read_selection"]({"dataset_version":"legacy"}),{"legacy":True})

    def test_invalid_model_plans_do_not_report_an_empty_or_partial_queue(self):
        from learning_asset_contract import LearningAssetContractError
        repo,(rev,file)=next(iter(NATIVE_TEACHER_SOURCES.items()))
        sources=[{"repo":repo,"revision":rev,"file":file,"file_sha256":"c"*64,"row_count":3}]
        plan={"target_model":"Qwen/Qwen3.5-4B","dev_holdout_digest":"d"*64,
              "memory_reservation_bytes":24*1024**3}
        for plans in ([],None,[plan,plan],[{**plan,"dev_holdout_digest":"bad"}],
                      [{**plan,"memory_reservation_bytes":34*1024**3}]):
            with self.subTest(plans=plans),self.assertRaises(LearningAssetContractError):
                build_direct_native_training_plan(sources,plans,2)
        valid=build_direct_native_training_plan(sources,[plan],2)
        self.assertEqual(len(valid["queue"]),2)

    def test_native_queue_keeps_ordinary_sft_before_decision(self):
        from learning_asset_store import next_native_training
        from learning_asset_contract import LearningAssetContractError
        ordinary={"dataset_version":"direct-native-fixture","target_model":"Qwen/Qwen3.5-4B",
                  "dev_holdout_digest":"a"*64,"memory_reservation_bytes":24*1024**3,"previous_version":None}
        decision={**ordinary,"dataset_version":"direct-native-decision-fixture","objective":"decision-v1","run_id":"decision-fixture"}
        self.assertEqual(next_native_training([],lambda:[ordinary,decision]),ordinary)
        self.assertEqual(next_native_training([ordinary["dataset_version"]],lambda:[ordinary,decision]),decision)
        with self.assertRaises(LearningAssetContractError):
            next_native_training([],lambda:[decision,ordinary])

    def test_qwen_only_campaign_excludes_legacy_coder_education(self):
        model="Qwen/Qwen3.5-4B";coder="Qwen/Qwen2.5-Coder-7B-Instruct"
        repo,(rev,file)=next(iter(NATIVE_TEACHER_SOURCES.items()))
        plan={"target_model":model,"dev_holdout_digest":"a"*64,"memory_reservation_bytes":24*1024**3}
        sources=[{"repo":repo,"revision":rev,"file":file,"file_sha256":"b"*64,"row_count":1}]
        first=build_direct_native_training_plan(sources,[plan],1)["queue"][0]
        education={**plan,"dataset_version":"native-education-qwen","previous_version":first["dataset_version"]}
        unrelated={**education,"target_model":coder,"dataset_version":"native-education-coder",
                   "previous_version":"direct-native-coder"}
        legacy={"read_native_training_queue":lambda:[unrelated,education]}
        owner=compose_direct_native_owner(None,legacy,sources=sources,model_plans=[plan],batch_size=1,
            dev_versions={model:"dev"},checkpoint_manifests={model:"c"*64})
        read=owner["read_native_training_queue"]
        self.assertEqual(read([]),[first])
        self.assertEqual(read([first["dataset_version"]]),[first,education])
        from learning_asset_store import next_native_training
        self.assertEqual(next_native_training([first["dataset_version"]],read),education)
        self.assertIsNone(next_native_training([first["dataset_version"],education["dataset_version"]],read))
        self.assertEqual(legacy["read_native_training_queue"](),[unrelated,education])

    def test_direct_decision_is_visible_before_full_sft_without_education_scan(self):
        from unittest.mock import patch
        from learning_asset_store import next_native_training
        from learning_asset_public_intake import DECIDER_REVISION,DECIDER_BLOBS
        model="Qwen/Qwen3.5-4B"
        repo,(rev,file)=next(iter(NATIVE_TEACHER_SOURCES.items()))
        plan={"target_model":model,"dev_holdout_digest":"a"*64,"memory_reservation_bytes":24*1024**3}
        sources=[{"repo":repo,"revision":rev,"file":file,"file_sha256":"b"*64,"row_count":3}]
        decision={"sources":[{"repo":"Mapika/decider","revision":DECIDER_REVISION,
            "file":next(iter(DECIDER_BLOBS)),"file_sha256":"c"*64,"row_count":2}],
            "model_plan":plan,"batch_size":1,"dev_version":"decision-dev"}
        owner=compose_direct_native_owner(None,{},sources=sources,model_plans=[plan],batch_size=1,
            dev_versions={model:"dev"},checkpoint_manifests={model:"d"*64},decision=decision)
        read=owner["read_native_training_queue"]
        with patch("learning_asset_store.native_education_queue_from_store",side_effect=AssertionError("premature education")):
            first=next_native_training([],read,interleaved=True)
            done=[first["dataset_version"]]
            self.assertEqual(next_native_training(done,read,interleaved=True)["objective"],"decision-v1")
            self.assertNotIn("objective",next_native_training(done,read))
