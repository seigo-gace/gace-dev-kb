import hashlib,json,pathlib,sys,tempfile,unittest
from unittest.mock import patch
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
import learning_asset_public_intake as intake
class DirectPublicDecisionTests(unittest.TestCase):
    def test_original_file_no_registration(self):
        with tempfile.TemporaryDirectory() as d:
            root=pathlib.Path(d)/"G-ACE-KB"
            name="teacher_data/custom_questions.jsonl"
            path=root.parent/"deep-qwen-public-datasets"/"public-decision-teacher"/"Mapika"/"decider"/intake.DECIDER_REVISION/name
            path.parent.mkdir(parents=True)
            original={"state":"original","questions":[{"type":"choice","instructions":"which","criteria":{"A":"a","B":"b"},"answer":"B","teacher_ok":True,"teacher_p":.8}]}
            raw=(json.dumps(original)+"\n").encode();path.write_bytes(raw)
            blob=hashlib.sha1(("blob "+str(len(raw))+"\0").encode()+raw).hexdigest()
            source={"repo":"Mapika/decider","revision":intake.DECIDER_REVISION,"file":name,
                    "file_sha256":hashlib.sha256(raw).hexdigest(),"row_start":0,"row_count":1}
            with patch.dict(intake.DECIDER_BLOBS,{name:(blob,len(raw))}):
                row=intake.read_direct_native_training_range(root,source,dataset_version="direct-native-decision-fixture",target_model="Qwen/Qwen3.5-4B")[0]
            self.assertEqual(row["original"],original)
            self.assertNotIn("answer",row["messages"][0]["content"])
            self.assertEqual(json.loads(row["messages"][1]["content"])[0]["answer"],"B")
            self.assertEqual(row["source_locator"]["source_row_sha256"],intake.sha(intake.encoded(original)))
            self.assertEqual(path.read_bytes(),raw)
            self.assertFalse(root.exists())
