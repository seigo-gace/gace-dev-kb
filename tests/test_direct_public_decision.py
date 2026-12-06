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

    def test_continuous_range_exceeds_old_job_limit_and_restarts_exact_cursor(self):
        from learning_asset_contract import LearningAssetContractError
        with tempfile.TemporaryDirectory() as d:
            root=pathlib.Path(d)/"G-ACE-KB"
            path=root.parent/"deep-qwen-public-datasets"/"public-decision-teacher"/"SargeDev"/"jev-distill-corpus-v3"/intake.SARGEDEV_REVISION/"train.jsonl"
            path.parent.mkdir(parents=True)
            original={"id":"x","kind":"noul","state":"exact text","question":"ready?","options":["false","true"],"target":[.13,.87],"domain":"test","family":"technical","source":"yuri_v3"}
            raw=b"".join((json.dumps({**original,"id":str(i)})+"\n").encode() for i in range(1105))
            path.write_bytes(raw)
            sha=hashlib.sha256(raw).hexdigest()
            source={"repo":intake.SARGEDEV_REPO,"revision":intake.SARGEDEV_REVISION,"file":"train.jsonl","file_sha256":sha,"row_start":3,"row_count":1102}
            args={"dataset_version":"direct-native-decision-fixture","target_model":"Qwen/Qwen3.5-4B"}
            intake.sargedev_offsets.cache_clear()
            try:
                with patch.object(intake,"SARGEDEV_TRAIN_SHA256",sha),patch.object(intake,"SARGEDEV_ROWS",1105):
                    pages=list(intake.iter_sargedev_decision_pages(root,source,page_rows=127,**args))
                    self.assertEqual([len(p) for p in pages],[127]*8+[86])
                    rows=[r for p in pages for r in p]
                    self.assertEqual([r["source_locator"]["row_index"] for r in rows],list(range(3,1105)))
                    self.assertEqual([r["original"]["id"] for r in rows],[str(i) for i in range(3,1105)])
                    with self.assertRaises(LearningAssetContractError):
                        intake.read_direct_native_training_range(root,source,**args)
                    rest=list(intake.iter_sargedev_decision_pages(root,{**source,"row_start":130,"row_count":975},page_rows=239,**args))
                    self.assertEqual([r for p in rest for r in p],rows[127:])
                    self.assertEqual(intake.sargedev_offsets.cache_info().misses,1)
                    self.assertEqual(path.read_bytes(),raw)
                    stream=intake.iter_sargedev_decision_pages(root,source,page_rows=127,**args)
                    next(stream)
                    path.write_bytes(raw+b"\n")
                    with self.assertRaises(LearningAssetContractError):
                        next(stream)
            finally:
                intake.sargedev_offsets.cache_clear()

    def test_sargedev_direct_distribution_and_cached_original_offsets(self):
        from learning_asset_contract import LearningAssetContractError
        with tempfile.TemporaryDirectory() as d:
            root=pathlib.Path(d)/"G-ACE-KB"
            path=root.parent/"deep-qwen-public-datasets"/"public-decision-teacher"/"SargeDev"/"jev-distill-corpus-v3"/intake.SARGEDEV_REVISION/"train.jsonl"
            path.parent.mkdir(parents=True)
            original={"id":"x","kind":"noul","state":"exact text","question":"ready?","options":["false","true"],"target":[.13,.87],"domain":"test","family":"technical","source":"yuri_v3"}
            raw=b"".join((json.dumps({**original,"id":str(i)})+"\n").encode() for i in range(3))
            path.write_bytes(raw)
            sha=hashlib.sha256(raw).hexdigest()
            source={"repo":intake.SARGEDEV_REPO,"revision":intake.SARGEDEV_REVISION,"file":"train.jsonl","file_sha256":sha,"row_start":1,"row_count":1}
            args={"dataset_version":"direct-native-decision-fixture","target_model":"Qwen/Qwen3.5-4B"}
            intake.sargedev_offsets.cache_clear()
            from types import SimpleNamespace
            native_fstat=intake.os.fstat
            def windows_fd_stat(fd):
                st=native_fstat(fd)
                return SimpleNamespace(st_dev=st.st_dev,st_ino=st.st_ino+1,st_size=st.st_size,
                                       st_mtime_ns=st.st_mtime_ns,st_ctime_ns=st.st_ctime_ns)
            with patch.object(intake,"SARGEDEV_TRAIN_SHA256",sha),patch.object(intake,"SARGEDEV_ROWS",3),patch.object(intake.os,"fstat",side_effect=windows_fd_stat):
                row=intake.read_direct_native_training_range(root,source,**args)[0]
                self.assertEqual(row["original"],{**original,"id":"1"})
                self.assertEqual(json.loads(row["messages"][1]["content"]),{"target":[.13,.87]})
                self.assertEqual(row["teacher_model"],"Jev/1.13")
                row2=intake.read_direct_native_training_range(root,{**source,"row_start":2},**args)[0]
                self.assertEqual(row2["source_locator"]["row_index"],2)
                self.assertEqual(intake.sargedev_offsets.cache_info().hits,1)
                with self.assertRaises(LearningAssetContractError):
                    intake.read_direct_native_training_range(root,{**source,"file":"test.jsonl"},**args)
                path.write_bytes(raw+b"\n")
                with self.assertRaises(LearningAssetContractError):
                    intake.read_direct_native_training_range(root,source,**args)
            self.assertFalse(root.exists())
            intake.sargedev_offsets.cache_clear()
