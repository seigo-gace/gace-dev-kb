import gzip,json,pathlib,sys,tempfile,unittest
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
from learning_asset_public_intake import NATIVE_TEACHER_SOURCES,file_sha,read_direct_native_training_range
class DirectTrajectorySourceTests(unittest.TestCase):
    def test_structured_original_no_registration(self):
        with tempfile.TemporaryDirectory() as d:
            root=pathlib.Path(d)/"G-ACE-KB";repo="biscet/CodeThinker-DeepSeek-Agentic";rev,file=NATIVE_TEACHER_SOURCES[repo]
            path=root.parent/"deep-qwen-public-datasets"/"DeepSeek-teacher"/"train"/repo/rev/file
            path.parent.mkdir(parents=True)
            prompt=[{"role":"user","content":"q"},{"role":"assistant","content":None,"tool_calls":[{"id":"a"}]},{"role":"tool","tool_call_id":"a","content":"result"}]
            completion=[{"role":"assistant","content":"  a  ","reasoning_content":"thought"}]
            row={"prompt":prompt,"completion":completion,"teacher_model":"deepseek-v4","split":"train"}
            with gzip.open(path,"wt",encoding="utf-8") as stream:stream.write(json.dumps(row)+"\n")
            raw=path.read_bytes()
            result=read_direct_native_training_range(root,{"repo":repo,"revision":rev,"file":file,"file_sha256":file_sha(path),"row_start":0,"row_count":1},dataset_version="direct-native-test",target_model="Qwen/Qwen3.5-4B")[0]
            self.assertEqual(result["messages"][:result["completion_start"]],prompt)
            self.assertEqual(result["messages"][result["completion_start"]:],completion)
            self.assertEqual(path.read_bytes(),raw)
            self.assertFalse(root.exists())
