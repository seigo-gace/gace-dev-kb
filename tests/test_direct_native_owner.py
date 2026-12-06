import sys,unittest,pathlib
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
from learning_asset_store import compose_direct_native_owner,build_direct_native_training_plan,sha,_dump
from learning_asset_public_intake import NATIVE_TEACHER_SOURCES
class DirectNativeOwnerTests(unittest.TestCase):
    def test_sequence_profile_orders_known_fit_then_unknown_then_long_without_omission(self):
        from learning_asset_store import next_native_training
        model="Qwen/Qwen3.5-4B"
        source_specs=list(NATIVE_TEACHER_SOURCES.items())[:2]
        sources=[{"repo":repo,"revision":rev,"file":file,"file_sha256":c*64,"row_count":6}
                 for (repo,(rev,file)),c in zip(source_specs,("a","b"))]
        plan={"target_model":model,"dev_holdout_digest":"c"*64,"memory_reservation_bytes":24*1024**3}
        profile={"schema":"gace.native-sequence-profile/v1","target_model":model,
            "checkpoint_revision":"d"*40,"checkpoint_manifest_sha256":"e"*64,"tokenizer_sha256":"f"*64,
            "max_length":8192,"sources":[
                {**sources[0],"measured":[{"row_index":i,"sequence_tokens":n} for i,n in ((0,100),(1,8193),(2,200),(3,None))]},
                {**sources[1],"measured":[{"row_index":i,"sequence_tokens":n} for i,n in ((0,8192),(1,300),(2,400),(3,9000))]}]}
        made=build_direct_native_training_plan(sources,[plan],2,sequence_profile=profile)
        queue=made["queue"];spans=[made["direct_sources_by_version"][e["dataset_version"]] for e in queue]
        first,second=[s["repo"] for s in sources]
        ordered=[(s["repo"],s["row_start"],s["row_count"]) for s in spans]
        self.assertEqual(ordered,[(first,0,1),(first,2,1),(second,0,2),(second,2,1),
                                  (first,4,2),(second,4,2),(first,1,1),(first,3,1),(second,3,1)])
        rows=[(s["repo"],i) for s in spans for i in range(s["row_start"],s["row_start"]+s["row_count"])]
        self.assertEqual(len(rows),12);self.assertEqual(set(rows),{(s["repo"],i) for s in sources for i in range(6)})
        done=[e["dataset_version"] for e in queue[:-3]]
        self.assertEqual(next_native_training(done,lambda:queue),queue[-3])
        self.assertIsNone(next_native_training([e["dataset_version"] for e in queue],lambda:queue))
        self.assertEqual(build_direct_native_training_plan(sources,[plan],2,sequence_profile=profile),made)
        legacy=build_direct_native_training_plan(sources,[plan],2)
        self.assertEqual(len(legacy["queue"]),6)
        self.assertEqual(legacy["direct_sources_by_version"][legacy["queue"][0]["dataset_version"]]["row_start"],0)

    def test_sequence_profile_rejects_invalid_source_indices_and_checkpoint_binding(self):
        from learning_asset_contract import LearningAssetContractError
        model="Qwen/Qwen3.5-4B";repo,(rev,file)=next(iter(NATIVE_TEACHER_SOURCES.items()))
        sources=[{"repo":repo,"revision":rev,"file":file,"file_sha256":"a"*64,"row_count":3}]
        plan={"target_model":model,"dev_holdout_digest":"b"*64,"memory_reservation_bytes":24*1024**3}
        entry={**sources[0],"measured":[{"row_index":0,"sequence_tokens":100}]}
        profile={"schema":"gace.native-sequence-profile/v1","target_model":model,"checkpoint_revision":"c"*40,
            "checkpoint_manifest_sha256":"d"*64,"tokenizer_sha256":"e"*64,"max_length":8192,"sources":[entry]}
        for bad in ({**profile,"max_length":16384},{**profile,"sources":[{**entry,"file_sha256":"f"*64}]},
                    {**profile,"sources":[{**entry,"measured":[{"row_index":3,"sequence_tokens":1}]}]},
                    {**profile,"sources":[{**entry,"measured":entry["measured"]*2}]}):
            with self.assertRaises(LearningAssetContractError):
                build_direct_native_training_plan(sources,[plan],2,sequence_profile=bad)
        with self.assertRaisesRegex(LearningAssetContractError,"SEQUENCE_PROFILE_BINDING"):
            compose_direct_native_owner(None,{},sources=sources,model_plans=[plan],batch_size=2,
                dev_versions={model:"dev"},checkpoint_manifests={model:"f"*64},sequence_profile=profile)
        legacy={"read_rights":lambda b:None}
        owner=compose_direct_native_owner(None,legacy,sources=sources,model_plans=[plan],batch_size=2,
            dev_versions={model:"dev"},checkpoint_manifests={model:"d"*64},sequence_profile=profile)
        self.assertIs(owner["read_rights"],legacy["read_rights"])
        self.assertEqual(len(owner["read_native_training_queue"]([])),2)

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
        # The current scheduler supplies explicit completed progress; do not
        # enter the unrelated legacy education-store path in this fixture.
        queue=owner["read_native_training_queue"]([])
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

    def test_pinned_first_pass_queue_copies_descriptors_without_rebuilding_original_plan(self):
        from unittest.mock import patch
        from learning_asset_store import next_native_training
        from learning_asset_public_intake import SARGEDEV_REPO,SARGEDEV_REVISION,SARGEDEV_TRAIN_SHA256,SARGEDEV_ROWS
        model="Qwen/Qwen3.5-4B"
        decision={"sources":[{"repo":SARGEDEV_REPO,"revision":SARGEDEV_REVISION,"file":"train.jsonl","file_sha256":SARGEDEV_TRAIN_SHA256,"row_count":SARGEDEV_ROWS}],
                  "model_plan":{"target_model":model,"dev_holdout_digest":sha(_dump([]).encode())},
                  "batch_size":16,"dev_version":"unused"}
        owner=compose_direct_native_owner(None,{},sources=[],model_plans=[],batch_size=16,dev_versions={},
            checkpoint_manifests={model:"c"*64},decision=decision)
        read=owner["read_native_training_queue"]
        original=read([])
        self.assertEqual(len(original),(SARGEDEV_ROWS+15)//16)
        first=original[0].copy(); original[0]["run_id"]="changed"; original.pop()
        with patch("learning_asset_store._dump",side_effect=AssertionError("static queue reserialization")):
            fresh=read([])
            self.assertEqual(fresh[0],first)
            self.assertEqual(len(fresh),(SARGEDEV_ROWS+15)//16)
        self.assertEqual(next_native_training([],read,interleaved=True),first)
        self.assertEqual(next_native_training([first["run_id"]],read,interleaved=True)["previous_version"],first["run_id"])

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
            self.assertEqual(first["objective"],"decision-v1")
            done=[first["run_id"]]
            self.assertEqual(next_native_training(done,read,interleaved=True)["objective"],"decision-v1")
            self.assertNotIn("objective",next_native_training(done,read))

    def test_unregistered_direct_source_owner_denies_without_raw_keyerror(self):
        from learning_asset_store import direct_source_right
        from learning_asset_contract import LearningAssetContractError
        model="Qwen/Qwen3.5-4B"
        source={"repo":"unregistered/source","revision":"a"*40,
                "file":"train.jsonl","file_sha256":"b"*64}
        registry={}
        def read_rights(binding):
            return registry[binding["source"]["repo"]]
        with self.assertRaisesRegex(LearningAssetContractError,
                                    "LEARNING_DIRECT_SOURCE_RIGHT_DENIED"):
            direct_source_right(None,source,model,"local_learning",read_rights)
        self.assertEqual(registry,{})
        # An unrelated owner runtime failure must not be mistaken for a grant.
        def broken_owner(binding):
            raise RuntimeError("OWNER_UNAVAILABLE")
        with self.assertRaisesRegex(RuntimeError,"OWNER_UNAVAILABLE"):
            direct_source_right(None,source,model,"local_learning",broken_owner)

    def test_jev_only_owner_does_not_require_ordinary_source_or_dev(self):
        from unittest.mock import patch
        from learning_asset_store import next_native_training
        from learning_asset_public_intake import SARGEDEV_REPO,SARGEDEV_REVISION,SARGEDEV_TRAIN_SHA256
        model="Qwen/Qwen3.5-4B"
        dev_rows=[["dev-fixture","a"*64,[{"role":"user","content":"fixture"}]]]
        dd=sha(_dump(dev_rows).encode())
        def dev(version,digest):
            self.assertEqual((version,digest),("decision-dev",dd))
            return {"dataset_version":version,"purpose":"DEV","rows_sha256":dd,
                    "rows":dev_rows,"evaluation_snapshot_sha256":"b"*64}
        legacy={"read_independent_dev":dev,"read_rights":lambda binding:None}
        plan={"target_model":model,"dev_holdout_digest":dd,"memory_reservation_bytes":14*1024**3}
        decision={"sources":[{"repo":SARGEDEV_REPO,"revision":SARGEDEV_REVISION,"file":"train.jsonl",
                   "file_sha256":SARGEDEV_TRAIN_SHA256,"row_count":32}],"model_plan":plan,
                   "batch_size":16,"dev_version":"decision-dev"}
        owner=compose_direct_native_owner(None,legacy,sources=[],model_plans=[],batch_size=16,
            dev_versions={},checkpoint_manifests={model:"c"*64},decision=decision)
        with patch("learning_asset_store.native_education_queue_from_store",side_effect=AssertionError("ordinary education not configured")):
            first=next_native_training([],owner["read_native_training_queue"],interleaved=True)
            self.assertEqual(first["objective"],"decision-v1")
            self.assertEqual(first["target_model"],model)
            selection=owner["read_selection"]({"dataset_version":first["dataset_version"],"target_model":model,"dev_holdout_digest":dd})
            self.assertEqual(selection["direct_source"]["row_start"],0)
            self.assertEqual(owner["read_independent_dev"](first["dataset_version"],dd)["rows"],dev_rows)
            self.assertIs(owner["read_rights"],legacy["read_rights"])
            second=next_native_training([first["run_id"]],owner["read_native_training_queue"],interleaved=True)
            self.assertEqual(second["previous_version"],first["run_id"])
            self.assertIsNone(next_native_training([first["run_id"],second["run_id"]],owner["read_native_training_queue"],interleaved=True))
            self.assertIsNone(next_native_training([],owner["read_native_training_queue"],interleaved=True,denied=first["dataset_version"]))
        from learning_asset_contract import LearningAssetContractError
        with self.assertRaises(LearningAssetContractError):
            compose_direct_native_owner(None,legacy,sources=[],model_plans=[],batch_size=16,
                dev_versions={},checkpoint_manifests={model:"c"*64})

    def test_pinned_apache_public_source_needs_no_duplicate_local_grant(self):
        from learning_asset_store import direct_source_right
        from learning_asset_public_intake import SARGEDEV_REPO,SARGEDEV_REVISION,SARGEDEV_TRAIN_SHA256
        from learning_asset_contract import LearningAssetContractError
        source={"repo":SARGEDEV_REPO,"revision":SARGEDEV_REVISION,"file":"train.jsonl","file_sha256":SARGEDEV_TRAIN_SHA256}
        model="Qwen/Qwen3.5-4B"
        def missing(binding):
            raise KeyError("unregistered")
        evidence=direct_source_right(None,source,model,"local_learning",missing)
        self.assertEqual(evidence["schema"],"gace.public-license-evidence/v1")
        self.assertEqual(evidence["license"],"Apache-2.0")
        self.assertEqual(evidence["binding"]["source"],source)
        self.assertEqual(evidence,direct_source_right(None,source,model,"local_learning",missing))
        for changed,target,purpose in [(source,model,"external_teacher_transmission"),({**source,"file":"test.jsonl"},model,"local_learning"),({**source,"file_sha256":"0"*64},model,"local_learning"),({**source,"revision":"0"*40},model,"local_learning"),(source,"Qwen/Qwen2.5-Coder-7B-Instruct","local_learning")]:
            with self.assertRaisesRegex(LearningAssetContractError,"LEARNING_DIRECT_SOURCE_RIGHT_DENIED"):
                direct_source_right(None,changed,target,purpose,missing)

    def test_pinned_public_jev_can_train_before_dev_is_ready(self):
        from learning_asset_store import create_formal_owner_readers, next_native_training
        from learning_asset_public_intake import SARGEDEV_REPO,SARGEDEV_REVISION,SARGEDEV_TRAIN_SHA256
        from learning_asset_contract import LearningAssetContractError
        from unittest.mock import patch
        model="Qwen/Qwen3.5-4B";empty=sha(_dump([]).encode())
        source={"repo":SARGEDEV_REPO,"revision":SARGEDEV_REVISION,"file":"train.jsonl","file_sha256":SARGEDEV_TRAIN_SHA256,"row_count":16}
        plan={"target_model":model,"dev_holdout_digest":empty,"memory_reservation_bytes":14*1024**3}
        def not_called(*args):raise AssertionError("unnecessary DEV or grant")
        legacy={"read_selection":not_called,"read_rights":not_called,"read_independent_dev":not_called}
        owner=compose_direct_native_owner(None,legacy,sources=[],model_plans=[],batch_size=16,dev_versions={},checkpoint_manifests={model:"c"*64},decision={"sources":[source],"model_plan":plan,"batch_size":16,"dev_version":None})
        first=next_native_training([],owner["read_native_training_queue"]);version=first["dataset_version"]
        readers=create_formal_owner_readers(None,read_selection=owner["read_selection"],read_rights=not_called,read_verified_row=not_called,normalize_rows=not_called,read_owner_consumption=not_called,read_independent_dev=owner["read_independent_dev"])
        batch={"dataset_version":version,"dataset_digest":"a"*64,"rights_receipt_sha256":"b"*64,"rows":[{"public":True}]}
        with patch("learning_asset_store.read_direct_original_batch",return_value=batch):
            self.assertEqual(readers["prepare_formal_batch"](version,model,empty),{"batch":batch,"dev_rows":[]})
            self.assertEqual(readers["read_dev_holdout"](version,empty),[])
        with self.assertRaises(LearningAssetContractError):
            compose_direct_native_owner(None,legacy,sources=[],model_plans=[],batch_size=16,dev_versions={},checkpoint_manifests={model:"c"*64},decision={"sources":[{**source,"repo":"Mapika/decider"}],"model_plan":plan,"batch_size":16,"dev_version":None})
