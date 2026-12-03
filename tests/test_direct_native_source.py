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
