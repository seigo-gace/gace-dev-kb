"""Manifest intake through the existing store, including exclusion and isolation."""
import pathlib,tempfile,unittest,sys,json
from unittest.mock import patch
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
import learning_asset_store as store
import learning_asset_original_intake as intake
from learning_asset_contract import LearningAssetContractError
from test_learning_asset_store import bundle

class ManifestIntakeTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=pathlib.Path(self.temp.name)
        (self.root/"data").mkdir()
        self.inbox=self.root/"inbox";self.inbox.mkdir()
    def write(self,version="2027.1.83",rows=None,lineage=None):
        rows=rows or {"new.jsonl":("training_sft",[{"id":"new-1","instruction":"brand new task","context":"fixture"},{"id":"new-2","instruction":"another new task","context":"fixture"}]),"eval.jsonl":("evaluation",[{"id":"eval-new","instruction":"independent fixture"}]),"hold.jsonl":("holdout",[{"id":"hold-new","instruction":"different held out task"}])}
        files={}
        for name,(role,records) in rows.items():
            raw=("".join(json.dumps(r)+"\n" for r in records)).encode()
            (self.inbox/name).write_bytes(raw)
            files[name]={"role":role,"source_id":"new-source-81","sha256":store.sha(raw),"bytes":len(raw),"count":len(records),"lineage_sha256":lineage or []}
        spec={"schema":intake.GENERIC_SCHEMA,"version":version,"files":files}
        path=self.inbox/"manifest.json";raw=json.dumps(spec).encode();path.write_bytes(raw)
        return path,store.sha(raw)
    def test_new_version_counts_repeat_and_review(self):
        p,h=self.write()
        a=store.register_original_manifest(self.root,p,h)
        self.assertEqual(a["status"],"REGISTERED")
        self.assertEqual(a["records"],4)
        self.assertEqual(store.register_original_manifest(self.root,p,h)["status"],"ALREADY_REGISTERED")
        self.assertEqual(store.get_original_review_batch(self.root,["original-v2027.1.83:new-1"])[0]["kind"],"sft")
        for case in ("eval-new","hold-new"):
            with self.assertRaisesRegex(LearningAssetContractError,"EVALUATION_ISOLATED"):
                store.get_candidate(self.root,"original-v2027.1.83:"+case)
        self.assertEqual(store.audit_dataset_gate(self.root,"Qwen/Qwen3.5-4B")["admitted_count"],0)
    def test_manifest_and_file_tamper(self):
        p,h=self.write()
        with self.assertRaisesRegex(LearningAssetContractError,"MANIFEST_HASH"):
            store.register_original_manifest(self.root,p,"0"*64)
        (self.inbox/"new.jsonl").write_text("bad")
        with self.assertRaisesRegex(LearningAssetContractError,"MEMBER_HASH"):
            store.register_original_manifest(self.root,p,h)
    def test_excluded_declared_lineage(self):
        p,h=self.write(lineage=[intake.EXCLUDED_ARCHIVE_SHA])
        with self.assertRaisesRegex(LearningAssetContractError,"SOURCE_EXCLUDED"):
            store.register_original_manifest(self.root,p,h)
    def test_repacked_old_candidate_rejected(self):
        raw=bundle();p=self.root/"old.zip";p.write_bytes(raw)
        old=store.sha(raw);store.register(self.root,p,old)
        p,h=self.write(rows={"new.jsonl":("training_sft",[{"id":"case-1","instruction":"new words","context":"fixture"}])})
        with patch.object(intake,"excluded_digests",return_value=intake.excluded_digests()|{old}):
            with self.assertRaisesRegex(LearningAssetContractError,"EXCLUDED_LINEAGE_REVIEW_REQUIRED"):
                store.register_original_manifest(self.root,p,h)
    def test_bad_path(self):
        p,h=self.write()
        d=json.loads(p.read_text());d["files"]["../bad.jsonl"]=d["files"].pop("new.jsonl")
        raw=json.dumps(d).encode();p.write_bytes(raw)
        with self.assertRaisesRegex(LearningAssetContractError,"MEMBER_NAME"):
            store.register_original_manifest(self.root,p,store.sha(raw))

    def test_generic_inspection_parses_each_member_once(self):
        p,h=self.write()
        spec=json.loads(p.read_text())
        members={name:(self.inbox/name).read_bytes() for name in spec["files"]}
        raw=intake.build_generic(spec["version"],spec["files"],members)
        train=[];family=[];dev=[]
        with patch.object(intake,"rows",wraps=intake.rows) as parse_rows:
            m,records=intake.inspect(raw,store.sha(raw),on_train_row=lambda r,line:train.append(r),
                                     on_family_prompt=lambda r,prompt:family.append(r),
                                     on_dev_fingerprints=dev.append)
        self.assertEqual(parse_rows.call_count,len(members))
        self.assertEqual(len(records),4)
        self.assertEqual(len(train),2)
        self.assertEqual(len(family),3)
        self.assertEqual(len(dev),1)
        self.assertFalse(dev[0])
        self.assertEqual(m["counts"]["holdout"],1)

    def test_generic_invalid_manifest_cannot_return_callback_rows(self):
        import io,zipfile
        p,h=self.write()
        spec=json.loads(p.read_text())
        members={name:(self.inbox/name).read_bytes() for name in spec["files"]}
        raw=intake.build_generic(spec["version"],spec["files"],members)
        buf=io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(raw)) as src,zipfile.ZipFile(buf,"w",zipfile.ZIP_DEFLATED) as dest:
            for name in src.namelist():
                content=src.read(name)
                if name=="dataset_manifest.json":
                    m=json.loads(content);m["counts"]["sft"]+=1;content=json.dumps(m).encode()
                dest.writestr(name,content)
        callbacks=[]
        bad=buf.getvalue()
        with self.assertRaisesRegex(LearningAssetContractError,"REBUILD_MISMATCH"):
            intake.inspect(bad,store.sha(bad),on_train_row=lambda *args:callbacks.append(args),
                           on_family_prompt=lambda *args:callbacks.append(args),
                           on_dev_fingerprints=lambda *args:callbacks.append(args))
        self.assertEqual(callbacks,[])

    def test_exclusion_policy_drives_new_lineage_without_source_edit(self):
        original=intake.excluded_digests()
        additional="a"*64
        policy=self.root/"exclusions.json"
        data={"schema":"gace.kb.learning-source-exclusions.v1","decision_ref":"fixture",
              "excluded_sha256":sorted(original|{additional})}
        policy.write_text(json.dumps(data),encoding="utf-8")
        with patch.object(intake,"EXCLUSION_POLICY_PATH",policy):
            self.assertEqual(intake.excluded_digests(),original|{additional})
            p,h=self.write(lineage=[additional])
            with self.assertRaisesRegex(LearningAssetContractError,"SOURCE_EXCLUDED"):
                store.register_original_manifest(self.root,p,h)
            data["excluded_sha256"].remove(intake.EXCLUDED_ARCHIVE_SHA)
            policy.write_text(json.dumps(data),encoding="utf-8")
            with self.assertRaisesRegex(LearningAssetContractError,"EXCLUSION_POLICY_INVALID"):
                intake.excluded_digests()
            policy.unlink()
            with self.assertRaisesRegex(LearningAssetContractError,"EXCLUSION_POLICY_UNAVAILABLE"):
                intake.excluded_digests()

    def test_configured_excluded_archive_repack_requires_review(self):
        raw=bundle("0.3");path=self.root/"original.zip";path.write_bytes(raw)
        old=store.sha(raw);store.register(self.root,path,old)
        with patch.object(intake,"excluded_digests",return_value=intake.excluded_digests()|{old}):
            repacked=bundle("0.4");path.write_bytes(repacked)
            with self.assertRaisesRegex(LearningAssetContractError,"EXCLUDED_LINEAGE_REVIEW_REQUIRED"):
                store.register(self.root,path,store.sha(repacked))
            self.assertEqual(store.verify(self.root)["datasets"][0]["archive_sha256"],old)

    def test_evaluation_layers_are_declared_not_independently_accepted(self):
        p,h=self.write(rows={
            "train.jsonl":("training_sft",[{"id":"t","instruction":"independent training task","context":"fixture"}]),
            "dev.jsonl":("evaluation",[{"id":"d","instruction":"dev question","answer":"dev answer"}]),
            "adopt.jsonl":("holdout",[{"id":"a","instruction":"adoption question","answer":"adoption answer private"}]),
            "final.jsonl":("holdout",[{"id":"f","instruction":"final question","answer":"final answer private"}]),
            "unknown.jsonl":("holdout",[{"id":"u","instruction":"unassigned holdout question"}])})
        spec=json.loads(p.read_text())
        for name,purpose in (("dev.jsonl","DEV"),("adopt.jsonl","ADOPTION"),("final.jsonl","FINAL")):
            spec["files"][name].update(evaluation_purpose=purpose,evaluation_owner_ref="fixture-owner")
        raw=json.dumps(spec).encode();p.write_bytes(raw)
        store.register_original_manifest(self.root,p,store.sha(raw))
        layers=store.audit_dataset_gate(self.root,"Qwen/Qwen3.5-4B")["evaluation_layers"]
        for purpose in ("DEV","ADOPTION","FINAL","UNASSIGNED"):
            self.assertEqual(layers[purpose]["candidate_count"],1)
            self.assertFalse(layers[purpose]["owner_verified"])
            self.assertIsNone(layers[purpose]["use_count"])
            self.assertIsNone(layers[purpose]["independent_receipt_sha256"])
        self.assertEqual(layers["UNASSIGNED"]["declared_owner_count"],0)
        for aid in ("d","a","f","u"):
            with self.assertRaisesRegex(LearningAssetContractError,"EVALUATION_ISOLATED"):
                store.get_candidate(self.root,"original-v2027.1.83:"+aid,include_local_review_payload=True)
        members={name:(self.inbox/name).read_bytes() for name in spec["files"]}
        archive=intake.build_generic(spec["version"],spec["files"],members)
        with patch.object(intake,"dev_label_fingerprints",wraps=intake.dev_label_fingerprints) as fingerprints:
            intake.inspect(archive,store.sha(archive),on_dev_fingerprints=lambda x:None)
            self.assertEqual(fingerprints.call_count,1)
            self.assertEqual(fingerprints.call_args.args[0]["id"],"d")

    def test_evaluation_layer_reuse_or_wrong_role_denied(self):
        rows={"one.jsonl":("holdout",[{"id":"a","instruction":"same held out question"}]),
              "two.jsonl":("holdout",[{"id":"f","instruction":"same held out question"}])}
        p,h=self.write(rows=rows)
        spec=json.loads(p.read_text())
        for name,purpose in (("one.jsonl","ADOPTION"),("two.jsonl","FINAL")):
            spec["files"][name].update(evaluation_purpose=purpose,evaluation_owner_ref="fixture-owner")
        raw=json.dumps(spec).encode();p.write_bytes(raw)
        with self.assertRaisesRegex(LearningAssetContractError,"EVALUATION_PURPOSE_LEAK"):
            store.register_original_manifest(self.root,p,store.sha(raw))
        spec["files"].pop("two.jsonl")
        spec["files"]["one.jsonl"]["evaluation_purpose"]="DEV"
        raw=json.dumps(spec).encode();p.write_bytes(raw)
        with self.assertRaisesRegex(LearningAssetContractError,"EVALUATION_PURPOSE_INVALID"):
            store.register_original_manifest(self.root,p,store.sha(raw))
        spec["files"]["one.jsonl"]["evaluation_purpose"]="ADOPTION"
        raw=json.dumps(spec).encode();p.write_bytes(raw)
        store.register_original_manifest(self.root,p,store.sha(raw))
        spec["version"]="2027.1.84"
        spec["files"]["one.jsonl"]["evaluation_purpose"]="FINAL"
        raw=json.dumps(spec).encode();p.write_bytes(raw)
        with self.assertRaisesRegex(LearningAssetContractError,"EVALUATION_PURPOSE_CONFLICT"):
            store.register_original_manifest(self.root,p,store.sha(raw))
        self.assertEqual(len(store.verify(self.root)["datasets"]),1)

    def test_rights_evidence_binds_source_claims_not_permissions(self):
        rows={"train.jsonl":("training_sft",[
            {"id":"t","instruction":"fixture task","context":"fixture","license":"MIT","provenance":"declared",
             "source_urls":["https://example.invalid/a","https://example.invalid/b"],"expected_decision":"PRIVATE_ANSWER"}]),
            "sources.jsonl":("sources",[
             {"url":"https://example.invalid/a","license":"MIT","source_id":"a","verification":"declared"},
             {"url":"https://example.invalid/a","license":"unknown","source_id":"b","verification":"unverified"}]),
            "eval.jsonl":("evaluation",[{"id":"e","instruction":"different eval","answer":"PRIVATE_EVAL"}])}
        p,h=self.write(rows=rows)
        store.register_original_manifest(self.root,p,h)
        aid="original-v2027.1.83:t"
        with patch.object(store,"_audit_all",wraps=store._audit_all) as audit:
            result=store.read_original_rights_evidence_batch(self.root,[aid],purpose="local_learning",target_model="Qwen/Qwen3.5-4B")
            self.assertEqual(audit.call_count,1)
        entry=result["entries"][0]
        self.assertEqual(entry["binding"]["asset_id"],aid)
        self.assertEqual(len(entry["source_references"]),2)
        self.assertEqual(entry["unmatched_source_urls"],["https://example.invalid/b"])
        self.assertFalse(entry["source_claims_complete"])
        self.assertFalse(entry["rights_verified"])
        self.assertFalse(result["execution_authorized"])
        self.assertNotIn("PRIVATE_ANSWER",json.dumps(result))
        self.assertNotIn("PRIVATE_EVAL",json.dumps(result))
        self.assertEqual(result,store.read_original_rights_evidence_batch(self.root,[aid],purpose="local_learning",target_model="Qwen/Qwen3.5-4B"))
        self.assertNotEqual(result["evidence_batch_sha256"],store.read_original_rights_evidence_batch(self.root,[aid],purpose="external_teacher_transmission",target_model="Qwen/Qwen3.5-4B",provider="deepseek/deepseek-v4.1-flash-1017")["evidence_batch_sha256"])
        with self.assertRaisesRegex(LearningAssetContractError,"EVALUATION_ISOLATED"):
            store.read_original_rights_evidence_batch(self.root,["original-v2027.1.83:e"],purpose="local_learning",target_model="Qwen/Qwen3.5-4B")


    def test_formal_reader_binds_source_rights_independent_row_and_snapshot(self):
        import time
        p,h=self.write()
        store.register_original_manifest(self.root,p,h)
        ids=["original-v2027.1.83:new-1","original-v2027.1.83:new-2"]
        model="Qwen/Qwen3.5-4B"
        def digest(value):return store.sha(store._dump(value).encode())
        now=int(time.time())
        rights_calls=[]
        def rights(binding):
            rights_calls.append(binding["asset_id"])
            return {"schema":"gace.rights-confirmation.v1","binding":binding,
                    "receipt_id":"test-"+binding["asset_id"],"owner_id":"fixture-rights-owner",
                    "evidence_sha256":digest(binding),"issued_at":now-1,"expires_at":now+600,
                    "revocation_state":"not_revoked","decision":"allowed"}
        def verified(context,review):
            b=context["source_binding"]
            messages=[{"role":"system","content":"fixture"},{"role":"user","content":review["review_input"]["instruction"]},
                      {"role":"assistant","content":"independently accepted fixture response"}]
            evidence=digest({"fixture":b["asset_id"]})
            row={"schema":"debugai.teacher-training-candidate/v2","source_asset_id":b["asset_id"],
                 "source_sha256":b["asset_sha256"],"case_id":review["case_id"],"scenario_group":b["scenario_group"],
                 "dataset_version":context["dataset_version"],"student_model":b["target_model"],"dataset_split":"sft",
                 "rights_decision_ref":context["rights_decision_ref"],"verifier_digest":evidence,
                 "teacher_model":None,"provenance":"local_independently_verified","messages":messages}
            row["example_digest"]=digest(row)
            proof={"schema":"gace.kb.independent-training-readback.v1","binding":context,"owner_id":"fixture-independent-owner",
                   "family_id":"family-"+review["case_id"],"example_digest":row["example_digest"],
                   "evidence_sha256":evidence,"decision":"PASS"}
            proof["receipt_sha256"]=digest(proof)
            return {"row":row,"receipt":proof}
        def normalize(rows,target):
            self.assertEqual(target,model)
            return [(r["case_id"],r["example_digest"],r["messages"],{"targets":[2]}) for r in rows]
        args={"dataset_version":"test-formal-v1","asset_ids":ids,"target_model":model,
              "evaluation_snapshot_sha256":digest("fixture-DEV"),"policy_revision":"fixture-v1",
              "read_rights":rights,"read_verified_row":verified,"normalize_rows":normalize}
        with patch.object(store,"_audit_all",wraps=store._audit_all) as audit:
            result=store.read_authorized_verified_batch(self.root,**args)
            self.assertEqual(audit.call_count,1)
        self.assertEqual(set(result),{"dataset_version","dataset_digest","rights_receipt_sha256","rows"})
        self.assertEqual(len(result["rows"]),2)
        self.assertEqual(rights_calls,ids+ids)
        self.assertEqual(result,store.read_authorized_verified_batch(self.root,**args))
        with self.assertRaisesRegex(LearningAssetContractError,"SNAPSHOT_CONFLICT"):
            store.read_authorized_verified_batch(self.root,**dict(args,asset_ids=list(reversed(ids))))
        with self.assertRaisesRegex(LearningAssetContractError,"OWNER_NOT_CONNECTED"):
            store.read_authorized_verified_batch(self.root,**dict(args,read_rights=None))
        with self.assertRaisesRegex(LearningAssetContractError,"RECEIPT_DENIED"):
            store.read_authorized_verified_batch(self.root,**dict(args,read_rights=lambda b:dict(rights(b),revocation_state="revoked")))
        with self.assertRaisesRegex(LearningAssetContractError,"EVALUATION_ISOLATED"):
            store.read_authorized_verified_batch(self.root,**dict(args,asset_ids=["original-v2027.1.83:eval-new"]))
        with self.assertRaisesRegex(LearningAssetContractError,"TRAINER_BINDING_MISMATCH"):
            def bad(context,review):
                result=verified(context,review)
                result["row"]["source_sha256"]="0"*64
                return result
            store.read_authorized_verified_batch(self.root,**dict(args,read_verified_row=bad))
        self.assertEqual(store.audit_dataset_gate(self.root,model)["admitted_count"],0)
