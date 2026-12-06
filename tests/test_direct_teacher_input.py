import csv,pathlib,sys,tempfile,time,unittest
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
from learning_asset_store import read_direct_teacher_case_input,direct_original_review
from learning_asset_public_intake import NATIVE_TEACHER_SOURCES,file_sha,read_direct_native_training_range
class DirectTeacherInputTests(unittest.TestCase):
    def test_original_reference_and_separate_external_right_without_registration(self):
        with tempfile.TemporaryDirectory() as d:
            root=pathlib.Path(d)/"G-ACE-KB";repo,(rev,file)=next(iter(NATIVE_TEACHER_SOURCES.items()))
            path=root.parent/"deep-qwen-public-datasets"/"DeepSeek-teacher"/"train"/repo/rev/file
            path.parent.mkdir(parents=True)
            original={"user":" original question ","assistant":" exact answer ","model":"deepseek-v4"}
            with path.open("w",encoding="utf-8",newline="") as f:
                w=csv.DictWriter(f,fieldnames=list(original));w.writeheader();w.writerow(original)
            source={"repo":repo,"revision":rev,"file":file,"file_sha256":file_sha(path),"row_start":0,"row_count":1}
            model="Qwen/Qwen3.5-4B";version="direct-native-test"
            row=read_direct_native_training_range(root,source,dataset_version=version,target_model=model)[0]
            review=direct_original_review(row)
            def rights(binding):
                self.assertEqual(binding["purpose"],"external_teacher_transmission")
                self.assertEqual(binding["provider"],"deepseek/deepseek-v4.1-flash-1017")
                return {"schema":"gace.rights-confirmation.v1","binding":binding,"owner_id":"fixture-owner","receipt_id":"fixture-receipt",
                  "evidence_sha256":"a"*64,"issued_at":int(time.time())-1,"expires_at":int(time.time())+3600,
                  "decision":"allowed","revocation_state":"not_revoked"}
            packet=read_direct_teacher_case_input(root,model,version,review["case_id"],review["review_sha256"],"b"*64,
                read_selection=lambda r:{"dataset_version":version,"target_model":model,"direct_source":source},read_rights=rights)
            self.assertEqual(packet["source"],review)
            self.assertEqual(packet["teacher_reference"]["answer"],original["assistant"])
            self.assertFalse(packet["paid_execution_authorized"])
            self.assertFalse(root.exists())

    def test_native_direct_teacher_rubric_requires_original_readback(self):
        from learning_asset_store import read_case_teacher_rubric,_case_teacher_digest,_validate_case_teacher_packet,project_case_teacher_messages
        from learning_asset_contract import LearningAssetContractError
        model="Qwen/Qwen3.5-4B";case="native-"+"a"*64
        source={"schema":"gace.direct-native-review/v1","authority":"DIRECT_ORIGINAL_READ_ONLY",
                "kind":"sft","execution_authorized":False,"asset_id":case,"case_id":case,
                "dataset_version":"direct-native-test","review_input":{"instruction":" unchanged question ","context":""},
                "source_sha256":"b"*64,"archive_sha256":"c"*64,"example_group_id":"prompt:"+"d"*64}
        source["review_sha256"]=_case_teacher_digest(source)
        b={k:source[k] for k in ("asset_id","case_id","review_sha256")};b["target_model"]=model
        rd="e"*64
        answer={"schema":"gace.ai-core.direct-teacher-answer/v1","binding":{**b,"case_teacher_effect_id":"case-teacher-direct-"+_case_teacher_digest(["direct-teacher-v1",b,rd]),"teacher_receipt_digest":"f"*64,"request_digest":rd},
                "answer":" exact teacher answer ","finish_reason":"stop","data_class":"LOCAL_ONLY","quality_status":"NOT_INDEPENDENTLY_VERIFIED","training_execution_authorized":False}
        answer["result_digest"]=_case_teacher_digest(answer)
        p={"schema":"gace.dq.teacher-candidate-return/v3","source":source,"teacher_answer":answer,"data_class":"LOCAL_ONLY","training_execution_authorized":False,"external_transmission_authorized":False}
        p["candidate_digest"]=_case_teacher_digest(p)
        self.assertEqual(_validate_case_teacher_packet(p),(source,model))
        rubric={"schema":"gace.kb.case-evaluation-rubric/v1","source_review_sha256":source["review_sha256"],"owner_id":"independent-fixture",
                 "method":"INDEPENDENT_EVALUATION","scope":"TEXT_ONLY","criteria":[{"id":"correct","requirement":"correct solution"}]}
        rubric["rubric_digest"]=_case_teacher_digest(rubric)
        req={"schema":"gace.kb.case-rubric-source/v1","asset_id":case,"target_model":model,"source_review_sha256":source["review_sha256"],"source":source}
        kwargs={"read_rights":lambda b:None,"read_case_rubric":lambda d:rubric,"read_native_source":lambda s,m:source}
        self.assertEqual(read_case_teacher_rubric(None,req,**kwargs),rubric)
        self.assertEqual(read_case_teacher_rubric(None,p,**kwargs),rubric)
        with self.assertRaisesRegex(LearningAssetContractError,"SOURCE_CHANGED"):
            read_case_teacher_rubric(None,req,**{**kwargs,"read_native_source":lambda s,m:None})
        proof={"schema":"gace.kb.case-teacher-verification/v1","candidate_digest":p["candidate_digest"],"source_review_sha256":source["review_sha256"],
               "revision_result_digest":answer["result_digest"],"owner_id":"independent-fixture","method":"INDEPENDENT_EVALUATION","test_digest":rubric["rubric_digest"],"evidence_sha256":"1"*64,"decision":"PASS"}
        proof["receipt_sha256"]=_case_teacher_digest(proof)
        messages,targets=project_case_teacher_messages(p,proof,"NATURAL_DIALOGUE","fixture")
        self.assertEqual(messages[-1]["content"],answer["answer"])
        self.assertEqual(targets,[2])
