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
