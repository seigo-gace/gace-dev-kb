import csv, json, pathlib, tempfile, time, unittest, sys
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
from learning_asset_public_intake import NATIVE_TEACHER_SOURCES,file_sha,read_direct_native_training_range
from learning_asset_store import build_direct_native_training_plan,read_direct_original_batch,sha,_dump
class DirectOriginalSourceTests(unittest.TestCase):
    def test_source_and_owner_batch_without_kb_database(self):
        with tempfile.TemporaryDirectory() as d:
            root=pathlib.Path(d)/"G-ACE-KB"
            name, (revision,file)=next(iter(NATIVE_TEACHER_SOURCES.items()))
            path=root.parent/"deep-qwen-public-datasets"/"DeepSeek-teacher"/"train"/name/revision/file
            path.parent.mkdir(parents=True)
            originals=[{"user":" question "+str(i),"assistant":"\n<think>reason</think>\nanswer  ","model":"deepseek-v4"} for i in range(3)]
            with path.open("w",encoding="utf-8",newline="") as stream:
                writer=csv.DictWriter(stream,fieldnames=list(originals[0]));writer.writeheader();writer.writerows(originals)
            before=path.read_bytes()
            source={"repo":name,"revision":revision,"file":file,"file_sha256":file_sha(path),"row_count":3}
            model="Qwen/Qwen3.5-4B"
            plan=build_direct_native_training_plan([source],[{"target_model":model,"dev_holdout_digest":"a"*64,"memory_reservation_bytes":24*1024**3}],2)
            rows=[]
            for entry in plan["queue"]:
                version=entry["dataset_version"];span=plan["direct_sources_by_version"][version]
                def rights(binding):
                    return {"schema":"gace.rights-confirmation.v1","binding":binding,"owner_id":"fixture-owner","receipt_id":"fixture-receipt",
                            "evidence_sha256":"b"*64,"issued_at":int(time.time())-1,"expires_at":int(time.time())+3600,
                            "decision":"allowed","revocation_state":"not_revoked"}
                def normalize(records,model):
                    return [["native-"+sha(_dump(r["source_locator"]).encode()),sha(_dump(r).encode()),r["messages"],{"direct_original":True}] for r in records]
                batch=read_direct_original_batch(root,{"dataset_version":version,"target_model":model,"direct_source":span},
                       read_rights=rights,normalize_rows=normalize)
                rows.extend(batch["rows"])
            self.assertEqual([r["messages"][1]["content"] for r in rows],[r["assistant"] for r in originals])
            self.assertEqual([r["source_locator"]["row_index"] for r in rows],[0,1,2])
            self.assertFalse(root.exists())
            self.assertEqual(path.read_bytes(),before)

    def test_second_stage_reads_original_without_registering_source(self):
        from learning_asset_store import direct_original_review,read_native_education_source,read_case_teacher_rubric
        from learning_asset_contract import LearningAssetContractError
        with tempfile.TemporaryDirectory() as d:
            root=pathlib.Path(d)/"G-ACE-KB"
            name,(revision,file)=next(iter(NATIVE_TEACHER_SOURCES.items()))
            path=root.parent/"deep-qwen-public-datasets"/"DeepSeek-teacher"/"train"/name/revision/file
            path.parent.mkdir(parents=True)
            with path.open("w",encoding="utf-8",newline="") as stream:
                writer=csv.DictWriter(stream,fieldnames=["user","assistant","model"])
                writer.writeheader();writer.writerow({"user":"original exercise","assistant":"teacher reference","model":"deepseek-v4"})
            before=path.read_bytes()
            model="Qwen/Qwen3.5-4B"
            source={"repo":name,"revision":revision,"file":file,"file_sha256":file_sha(path),"row_count":1}
            plan=build_direct_native_training_plan([source],[{"target_model":model,"dev_holdout_digest":"a"*64,"memory_reservation_bytes":24*1024**3}],1)
            version=plan["queue"][0]["dataset_version"];span=plan["direct_sources_by_version"][version]
            rows=read_direct_native_training_range(root,span,dataset_version=version,target_model=model)
            review=direct_original_review(rows[0])
            now=int(time.time())
            def rights(binding):
                self.assertEqual(binding["purpose"],"local_learning")
                return {"schema":"gace.rights-confirmation.v1","binding":binding,"owner_id":"fixture-owner","receipt_id":"fixture-receipt",
                        "evidence_sha256":"b"*64,"issued_at":now-1,"expires_at":now+3600,"decision":"allowed","revocation_state":"not_revoked"}
            def selection(req):
                self.assertEqual(req,{"dataset_version":version,"target_model":model,"dev_holdout_digest":"a"*64})
                return {"dataset_version":version,"target_model":model,"direct_source":span}
            def read_source(value,target):
                return read_native_education_source(root,value,target,read_selection=selection,read_rights=rights,read_queue=lambda:plan["queue"])
            self.assertEqual(read_source(review,model),review)
            binding={k:review[k] for k in ("asset_id","case_id","review_sha256","dataset_version")}
            binding.update(run_id=version,target_model=model,prompt_sha256="c"*64)
            weight={"schema":"gace.ai-core.inference-weight/v1","gate_model":"qwen35","model_id":model,"status":"NOT_VERIFIED",
                    "training_run_id":"native-education-previous","trained_binding_digest":"d"*64,"artifact_sha256":"e"*64}
            common={"data_class":"LOCAL_ONLY","teacher_called":False,"training_execution_authorized":False,
                    "quality_status":"NOT_INDEPENDENTLY_VERIFIED","finish_reason":"stop","weight_identity":weight}
            def digest(value):return sha(_dump(value).encode())
            def seal(value,key):return {**value,key:digest(value)}
            initial=seal({**common,"schema":"gace.ai-core.student-practice-result/v1","binding":binding,"answer":"initial"},"result_digest")
            guidance={"feedback":"fix","correction":"correct","verification_criteria":"verify"}
            rev=seal({**common,"schema":"gace.ai-core.guided-student-practice/v1","case_specific_teacher_review":True,
                "binding":{**binding,"baseline_result_digest":initial["result_digest"],"case_teacher_effect_id":"case-teacher-"+digest(["case-guidance-v1",initial["result_digest"]]),
                "case_teacher_guidance_digest":digest(guidance),"teacher_receipt_digest":"f"*64},"answer":"revised"},"result_digest")
            packet=seal({"schema":"gace.dq.teacher-candidate-return/v2","source":review,"initial":initial,"teacher_guidance":guidance,
                "revision":rev,"data_class":"LOCAL_ONLY","training_execution_authorized":False,"external_transmission_authorized":False},"candidate_digest")
            rubric=seal({"schema":"gace.kb.case-evaluation-rubric/v1","source_review_sha256":review["review_sha256"],
                "owner_id":"independent-owner","method":"INDEPENDENT_EVALUATION","scope":"TEXT_ONLY","criteria":[{"id":"correct","requirement":"independent criterion"}]},"rubric_digest")
            self.assertEqual(read_case_teacher_rubric(root,packet,read_rights=rights,read_case_rubric=lambda _:rubric,read_native_source=read_source),rubric)
            with self.assertRaisesRegex(LearningAssetContractError,"SOURCE_CHANGED"):
                read_case_teacher_rubric(root,packet,read_rights=rights,read_case_rubric=lambda _:rubric)
            with self.assertRaisesRegex(LearningAssetContractError,"SOURCE_CHANGED"):
                read_source({**review,"review_input":{"instruction":"changed","context":""}},model)
            self.assertFalse(root.exists())
            self.assertEqual(path.read_bytes(),before)
            # The original itself must not become a KB candidate. Only the
            # independently verified corrected trajectory is returned.
            from learning_asset_store import register_case_teacher_candidate,get_candidate
            proof=seal({"schema":"gace.kb.case-teacher-verification/v1","candidate_digest":packet["candidate_digest"],
                "source_review_sha256":review["review_sha256"],"revision_result_digest":rev["result_digest"],
                "owner_id":"independent-owner","method":"INDEPENDENT_EVALUATION","test_digest":rubric["rubric_digest"],
                "evidence_sha256":"1"*64,"decision":"PASS"},"receipt_sha256")
            (root/"data").mkdir(parents=True)
            first=register_case_teacher_candidate(root,packet,read_rights=rights,read_case_verification=lambda _:proof,read_native_source=read_source)
            self.assertEqual(first["status"],"REGISTERED")
            self.assertEqual(first["source_asset_id"],review["asset_id"])
            self.assertFalse(first["training_execution_authorized"])
            self.assertEqual(register_case_teacher_candidate(root,packet,read_rights=rights,read_case_verification=lambda _:proof,
                read_native_source=read_source)["status"],"ALREADY_REGISTERED")
            saved=get_candidate(root,first["asset_id"],include_local_review_payload=True)
            self.assertEqual(saved["rights"]["local_learning"],"unknown")
            payload=saved["local_review_only"]["teacher_output"]
            self.assertEqual(json.loads(payload["packet_json"]),packet)
            self.assertEqual(json.loads(payload["verification_json"]),proof)
            self.assertEqual(path.read_bytes(),before)
            from learning_asset_store import native_education_queue_from_store
            calls=[]
            def derived_right(binding):
                calls.append(binding)
                return {"schema":"gace.rights-confirmation.v1","binding":binding,"owner_id":"fixture-owner",
                    "receipt_id":"derived-right","evidence_sha256":"2"*64,"issued_at":now-1,"expires_at":now+3600,
                    "decision":"allowed","revocation_state":"not_revoked"}
            def verified(context,review):
                return {"receipt":{"decision":"PASS","binding":context}}
            legacy={"read_rights":derived_right,"read_verified_row":verified}
            get_dev=lambda version,digest:{"evaluation_snapshot_sha256":"3"*64}
            entries,selections=native_education_queue_from_store(root,plan["queue"],legacy,get_dev,batch_size=16)
            self.assertEqual(len(entries),1)
            self.assertEqual(entries[0]["previous_version"],version)
            self.assertEqual(selections[entries[0]["dataset_version"]]["asset_ids"],[first["asset_id"]])
            self.assertEqual(native_education_queue_from_store(root,plan["queue"],{**legacy,"read_verified_row":lambda *args:None},get_dev,batch_size=16),([],{}))
            self.assertEqual(native_education_queue_from_store(root,plan["queue"],{**legacy,"read_rights":lambda b:{**derived_right(b),"decision":"denied"}},get_dev,batch_size=16),([],{}))
            self.assertTrue(calls)

    def test_approved_education_queue_uses_same_model_predecessor(self):
        from learning_asset_store import next_native_training
        from learning_asset_contract import LearningAssetContractError
        first={"dataset_version":"direct-native-first","target_model":"Qwen/Qwen3.5-4B","dev_holdout_digest":"a"*64,"memory_reservation_bytes":24*1024**3,"previous_version":None}
        education={**first,"dataset_version":"native-education-first","previous_version":first["dataset_version"]}
        self.assertEqual(next_native_training([],lambda:[first,education]),first)
        self.assertEqual(next_native_training([first["dataset_version"]],lambda:[first,education]),education)
        with self.assertRaises(LearningAssetContractError):
            next_native_training([],lambda:[{**education,"previous_version":None}])
        with self.assertRaises(LearningAssetContractError):
            next_native_training([],lambda:[first,{**education,"target_model":"Qwen/Qwen2.5-Coder-7B-Instruct"}])

    def test_original_pass_never_depends_on_education_store(self):
        from learning_asset_store import compose_direct_native_owner,next_native_training
        from unittest.mock import patch
        model="Qwen/Qwen3.5-4B"
        name,(revision,file)=next(iter(NATIVE_TEACHER_SOURCES.items()))
        source={"repo":name,"revision":revision,"file":file,"file_sha256":"f"*64,"row_count":2}
        plans=[{"target_model":model,"dev_holdout_digest":"a"*64,"memory_reservation_bytes":24*1024**3}]
        composed=compose_direct_native_owner(pathlib.Path("/unused"),{},sources=[source],model_plans=plans,
             batch_size=1,dev_versions={model:"old-dev"},checkpoint_manifests={model:"b"*64})
        queue=composed["read_native_training_queue"]
        with patch("learning_asset_store.native_education_queue_from_store",side_effect=RuntimeError("unavailable derived owner")) as derived:
            first=next_native_training([],queue)
            second=next_native_training([first["dataset_version"]],queue)
            self.assertEqual(second["previous_version"],first["dataset_version"])
            derived.assert_not_called()
            with self.assertRaisesRegex(RuntimeError,"unavailable derived owner"):
                next_native_training([first["dataset_version"],second["dataset_version"]],queue)
