#!/usr/bin/env python3
"""Deterministic candidate-intake tests; all fixtures/storage are temporary."""
import io
import json
import pathlib
import sqlite3
import subprocess
from contextlib import closing
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'scripts'))
import learning_asset_store as store
from learning_asset_contract import LearningAssetContractError, assert_local_learning_execution_allowed


def bundle(version='0.3', *, edit=None, extra=None, manifest_edit=None):
    def row(case, group, kind, instruction):
        return {'id':case,'scenario_group':group,'dataset_split':kind,'instruction':instruction,
                'provenance':'assistant_authored_synthetic','training_eligible':'candidate_only','expected_decision':'test label'}
    sft=row('case-1','group-1','sft','plan a fixture')
    recovery=row('case-2','group-2','recovery','repair a fixture')
    pref={'id':'pref-1','scenario_group':'group-1','prompt':[{'role':'user','content':'plan a fixture'}],
          'chosen':'yes','rejected':'no','provenance':'assistant_authored_synthetic','training_eligible':'candidate_only'}
    evaluation={'id':'eval-1','scenario_group':'eval-group','dataset_split':'evaluation','instruction':'evaluate a different fixture','training_eligible':False,'scoring_rubric':'secret label'}
    rows={'candidates/training_sft.jsonl':[sft],'candidates/training_recovery.jsonl':[recovery],
          'candidates/training_preference.jsonl':[pref],'evaluation/evaluation.jsonl':[evaluation],
          'evaluation/prompts_only.jsonl':[{'id':evaluation['id'],'instruction':evaluation['instruction']}],
          'trainer_ready_format/sft_messages.jsonl':[{'messages':[]},{'messages':[]}],
          'trainer_ready_format/dpo_pairs.jsonl':[{'prompt':[], 'chosen':'yes','rejected':'no'}]}
    if edit:
        edit(rows)
    files={name:(''.join(json.dumps(x)+'\n' for x in records)).encode() for name,records in rows.items()}
    if extra:
        files.update(extra)
    manifest={'dataset_name':store.DATASET_NAME,'version':version,'training_status':'candidate_not_teacher_verified',
              'independent_eval_required':True,'counts':{'sft':1,'recovery':1,'preference_pairs':1,'evaluation':1,'unique_training_scenarios':2},
              'files':{name:{'sha256':store.sha(raw),'bytes':len(raw)} for name,raw in files.items()}}
    if manifest_edit:
        manifest_edit(manifest)
    out=io.BytesIO()
    with zipfile.ZipFile(out,'w',zipfile.ZIP_DEFLATED) as z:
        for name,data in files.items():
            z.writestr(name,data)
        z.writestr('dataset_manifest.json',json.dumps(manifest))
    return out.getvalue()


class LearningStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='learning-store-test-')
        self.root=pathlib.Path(self.temp.name)
        (self.root/'data').mkdir()
    def tearDown(self):
        self.temp.cleanup()
    def put(self,raw):
        path=self.root/'input.zip'; path.write_bytes(raw)
        return store.register(self.root,path,store.sha(raw))
    def test_register_readback_duplicate_and_origin_bytes(self):
        raw=bundle(); r=self.put(raw)
        self.assertEqual((r['status'],r['records']),('REGISTERED',4))
        self.assertEqual(self.put(raw)['status'],'ALREADY_REGISTERED')
        self.assertEqual(store.verify(self.root)['status'],'PASS')
        m=store.get_candidate(self.root,'debugai-v0.3:case-1')
        self.assertNotIn('expected_decision',m)
        self.assertFalse(m['kb_search_eligible'])
        self.assertEqual(m['rights']['local_learning'],'unknown')
        self.assertEqual(store.get_candidate(self.root,'debugai-v0.3:case-1',include_local_review_payload=True)['local_review_only']['expected_decision'],'test label')
        with closing(sqlite3.connect(self.root/'data/learning/learning-assets.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT archive FROM datasets').fetchone()[0],raw)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM assets').fetchone()[0],4)
        with self.assertRaisesRegex(LearningAssetContractError,'NOT_CONNECTED'):
            assert_local_learning_execution_allowed(m,rights_confirmation={'trusted_readback':True})
    def test_eval_readback_denied(self):
        self.put(bundle())
        for include in (False,True):
            with self.assertRaisesRegex(LearningAssetContractError,'EVALUATION_ISOLATED'):
                store.get_candidate(self.root,'debugai-v0.3:eval-1',include_local_review_payload=include)
    def test_wrong_archive_hash_no_storage(self):
        path=self.root/'input.zip';path.write_bytes(bundle())
        with self.assertRaisesRegex(LearningAssetContractError,'ARCHIVE_SHA'):
            store.register(self.root,path,'0'*64)
        self.assertFalse((self.root/'data/learning').exists())
    def test_manifest_tamper_no_storage(self):
        with self.assertRaisesRegex(LearningAssetContractError,'MANIFEST_HASH'):
            self.put(bundle(manifest_edit=lambda m:m['files']['candidates/training_sft.jsonl'].update(sha256='0'*64)))
        self.assertFalse((self.root/'data/learning').exists())
    def test_unsafe_zip_no_extraction(self):
        with self.assertRaisesRegex(LearningAssetContractError,'ZIP_UNSAFE'):
            self.put(bundle(extra={'../bad':b'bad'}))
        self.assertFalse((self.root/'bad').exists())
    def test_exact_prompt_leak_rejected(self):
        def edit(rows):
            rows['evaluation/evaluation.jsonl'][0]['instruction']='plan a fixture'
            rows['evaluation/prompts_only.jsonl'][0]['instruction']='plan a fixture'
        with self.assertRaisesRegex(LearningAssetContractError,'PROMPT_SPLIT_LEAK'):
            self.put(bundle(edit=edit))
    def test_scenario_group_leak_rejected(self):
        def edit(rows): rows['evaluation/evaluation.jsonl'][0]['scenario_group']='group-1'
        with self.assertRaisesRegex(LearningAssetContractError,'GROUP_SPLIT_LEAK'):
            self.put(bundle(edit=edit))
    def test_eval_prompt_sidecar_mismatch(self):
        def edit(rows): rows['evaluation/prompts_only.jsonl'][0]['instruction']='wrong'
        with self.assertRaisesRegex(LearningAssetContractError,'PROMPT_MANIFEST_MISMATCH'):
            self.put(bundle(edit=edit))
    def test_version_conflict_rollback(self):
        raw=bundle();self.put(raw)
        with self.assertRaisesRegex(LearningAssetContractError,'VERSION_CONFLICT'):
            self.put(bundle(extra={'extra.txt':b'different'}))
        self.assertEqual(store.verify(self.root)['datasets'][0]['archive_sha256'],store.sha(raw))
    def test_cross_version_split_conflict(self):
        self.put(bundle())
        def edit(rows):
            rows['evaluation/evaluation.jsonl'][0]['scenario_group']='group-1'
            rows['candidates/training_sft.jsonl'][0].update(id='case-new',scenario_group='group-new')
            rows['candidates/training_preference.jsonl'][0]['scenario_group']='group-new'
        with self.assertRaisesRegex(LearningAssetContractError,'CROSS_VERSION_CONFLICT'):
            self.put(bundle('0.4',edit=edit))
        self.assertEqual(len(store.verify(self.root)['datasets']),1)
    def test_same_case_same_split_new_version(self):
        self.put(bundle());self.put(bundle('0.4'))
        self.assertEqual(len(store.verify(self.root)['datasets']),2)
    def test_transaction_failure_rolls_back(self):
        self.put(bundle())
        original=store._validate_ledger
        def fail_on_new(db,version,*args):
            if version=='0.4': raise LearningAssetContractError('TEST_BEFORE_COMMIT')
            return original(db,version,*args)
        with patch.object(store,'_validate_ledger',side_effect=fail_on_new):
            with self.assertRaisesRegex(LearningAssetContractError,'TEST_BEFORE_COMMIT'):
                self.put(bundle('0.4'))
        self.assertEqual(len(store.verify(self.root)['datasets']),1)
    def test_training_input_label_free_and_eval_preference_denied(self):
        def edit(rows):
            train=rows['candidates/training_sft.jsonl'][0]
            train.update(scenario_group=train['id'],verification_status='authored_and_static_review_not_executed_or_teacher_verified',
                         teacher_model=None,category='orchestration',difficulty=1,context='fixture',
                         evidence=[{'kind':'synthetic_fixture','observation':'observed'}])
            rows['candidates/training_preference.jsonl'][0]['scenario_group']=train['id']
        self.put(bundle(edit=edit))
        result=store.get_training_input(self.root,'debugai-v0.3:case-1')
        self.assertEqual(result['id'],'case-1')
        self.assertNotIn('expected_decision',result)
        self.assertNotIn('scoring_rubric',result)
        with self.assertRaisesRegex(LearningAssetContractError,'TRAINING_INPUT_INVALID'):
            store.get_training_input(self.root,'debugai-v0.3:pref-1')
        with self.assertRaisesRegex(LearningAssetContractError,'EVALUATION_ISOLATED'):
            store.get_training_input(self.root,'debugai-v0.3:eval-1')

    def test_legacy_projection_rejects_copied_dev_rubric(self):
        secret="Only the evaluator knows this synthetic reference solution phrase."
        def edit(rows):
            train=rows["candidates/training_sft.jsonl"][0]
            train.update(scenario_group=train["id"],verification_status="authored_and_static_review_not_executed_or_teacher_verified",
                         teacher_model=None,category="orchestration",difficulty=1,context="Fixture "+secret,
                         evidence=[{"kind":"synthetic_fixture","observation":"observed"}])
            rows["candidates/training_preference.jsonl"][0]["scenario_group"]=train["id"]
            rows["evaluation/evaluation.jsonl"][0]["scoring_rubric"]=secret
        self.put(bundle(edit=edit))
        with self.assertRaisesRegex(LearningAssetContractError,"DEV_LABEL_COPY"):
            store.get_training_input(self.root,"debugai-v0.3:case-1")

    def test_interrupted_writer_recovery_via_idempotent_registration(self):
        raw=bundle(); self.put(raw)
        dbpath=self.root/'data/learning/learning-assets.sqlite3'
        script="""import os,sqlite3,sys
con=sqlite3.connect(sys.argv[1],isolation_level=None)
con.execute('PRAGMA cache_size=1')
con.execute('BEGIN IMMEDIATE')
con.execute('UPDATE datasets SET archive=?',(b'x'*262144,))
os._exit(91)
"""
        result=subprocess.run([sys.executable,'-B','-c',script,str(dbpath)],timeout=10,check=False)
        self.assertEqual(result.returncode,91)
        self.assertEqual(self.put(raw)['status'],'ALREADY_REGISTERED')
        self.assertEqual(store.verify(self.root)['datasets'][0]['archive_sha256'],store.sha(raw))
    def test_concurrent_first_registration_and_replay(self):
        import time
        raw=bundle()
        archive=self.root/"same.zip"
        archive.write_bytes(raw)
        gate=self.root/"start"
        worker="""import pathlib,sys,time
sys.path.insert(0,sys.argv[1])
import learning_asset_store as store
gate,ready=map(pathlib.Path,sys.argv[2:4])
ready.touch()
deadline=time.monotonic()+15
while not gate.exists():
    if time.monotonic()>deadline: raise RuntimeError("test start timeout")
    time.sleep(.01)
sys.argv=["learning_asset_store","--kb-root",sys.argv[4],"register","--archive",sys.argv[5],"--sha256",sys.argv[6]]
raise SystemExit(store.main())
"""
        scripts=str(pathlib.Path(store.__file__).resolve().parent)
        processes=[]
        try:
            for i in range(2):
                ready=self.root/f"ready-{i}"
                cmd=[sys.executable,"-B","-c",worker,scripts,str(gate),str(ready),
                     str(self.root),str(archive),store.sha(raw)]
                processes.append((subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True),ready))
            deadline=time.monotonic()+15
            while not all(ready.exists() for _,ready in processes):
                if any(p.poll() is not None for p,_ in processes) or time.monotonic()>deadline:
                    self.fail("concurrent workers did not reach the start gate")
                time.sleep(.01)
            gate.touch()
            statuses=[]
            for p,_ in processes:
                stdout,stderr=p.communicate(timeout=30)
                self.assertEqual(p.returncode,0,stderr)
                statuses.append(json.loads(stdout)["status"])
            self.assertCountEqual(statuses,["REGISTERED","ALREADY_REGISTERED"])
            result=store.verify(self.root)
            self.assertEqual(len(result["datasets"]),1)
            self.assertEqual(result["datasets"][0]["records"],4)
            self.assertEqual(result["datasets"][0]["archive_sha256"],store.sha(raw))
        finally:
            for p,_ in processes:
                if p.poll() is None:
                    p.kill()
                p.communicate(timeout=10)

    def test_index_tampering_rejected(self):
        self.put(bundle())
        with closing(sqlite3.connect(self.root/'data/learning/learning-assets.sqlite3')) as db:
            db.execute("UPDATE assets SET origin_sha='bad' WHERE case_id='case-1'")
            db.commit()
        with self.assertRaisesRegex(LearningAssetContractError,'INDEX_MISMATCH'):
            store.get_candidate(self.root,'debugai-v0.3:case-1')
    def test_original_tampering_rejected(self):
        self.put(bundle())
        with closing(sqlite3.connect(self.root/'data/learning/learning-assets.sqlite3')) as db:
            db.execute("UPDATE datasets SET archive=?",(b'bad',))
            db.commit()
        with self.assertRaisesRegex(LearningAssetContractError,'ARCHIVE_SHA'):
            store.verify(self.root)
    def test_forged_teacher_verified_manifest_rejected(self):
        with self.assertRaisesRegex(LearningAssetContractError,'UNVERIFIED_STATUS_REQUIRED'):
            self.put(bundle(manifest_edit=lambda m:m.update(training_status='teacher_verified')))
    def test_symlinked_learning_directory_rejected(self):
        with tempfile.TemporaryDirectory(prefix='learning-store-outside-') as outside:
            try: (self.root/'data/learning').symlink_to(outside,target_is_directory=True)
            except OSError: self.skipTest('symlink not supported')
            with self.assertRaisesRegex(LearningAssetContractError,'DIRECTORY_UNSAFE'):
                self.put(bundle())
            self.assertEqual(list(pathlib.Path(outside).iterdir()),[])


class DirectTeacherProjectionTests(unittest.TestCase):
    def test_direct_answer_is_the_only_supervised_target_for_sft_and_recovery(self):
        d=store._case_teacher_digest
        for kind,record_kind in (("sft","NATURAL_DIALOGUE"),("recovery","RECOVERY")):
            source={"schema":"gace.kb.original-candidate-review-input.v1","asset_id":"original:fixture",
                "case_id":"fixture","kind":kind,"review_input":{"instruction":"Repair the cause","context":"fixture"},
                "authority":"CANDIDATE_REVIEW_ONLY","execution_authorized":False}
            source["review_sha256"]=d(source)
            b={k:source[k] for k in ("asset_id","case_id","review_sha256")}
            b["target_model"]="Qwen/Qwen3.5-4B"
            req="a"*64
            effect="case-teacher-direct-"+d(["direct-teacher-v1",b,req])
            answer={"schema":"gace.ai-core.direct-teacher-answer/v1","binding":{**b,
                "case_teacher_effect_id":effect,"request_digest":req,"teacher_receipt_digest":"b"*64},
                "answer":"Exact teacher solution","finish_reason":"stop","data_class":"LOCAL_ONLY",
                "quality_status":"NOT_INDEPENDENTLY_VERIFIED","training_execution_authorized":False}
            answer["result_digest"]=d(answer)
            packet={"schema":"gace.dq.teacher-candidate-return/v3","source":source,"teacher_answer":answer,
                "data_class":"LOCAL_ONLY","training_execution_authorized":False,"external_transmission_authorized":False}
            packet["candidate_digest"]=d(packet)
            proof={"schema":"gace.kb.case-teacher-verification/v1","candidate_digest":packet["candidate_digest"],
                "source_review_sha256":source["review_sha256"],"revision_result_digest":answer["result_digest"],
                "owner_id":"independent-reviewer","method":"INDEPENDENT_EVALUATION","test_digest":"c"*64,
                "evidence_sha256":"d"*64,"decision":"PASS"}
            proof["receipt_sha256"]=d(proof)
            messages,targets=store.project_case_teacher_messages(packet,proof,record_kind,"Solve the problem")
            self.assertEqual(len(messages),3)
            self.assertEqual(targets,[2])
            self.assertEqual(messages[2],{"role":"assistant","content":answer["answer"]})
            bad={**proof,"decision":"FAIL"}
            bad["receipt_sha256"]=d({k:v for k,v in bad.items() if k!="receipt_sha256"})
            with self.assertRaises(LearningAssetContractError):
                store.project_case_teacher_messages(packet,bad,record_kind,"Solve the problem")

if __name__=='__main__':
    unittest.main()

class DatasetGateReadbackTests(unittest.TestCase):
    setUp=LearningStoreTests.setUp
    tearDown=LearningStoreTests.tearDown
    put=LearningStoreTests.put

    def test_registration_receipt_stable_after_reopen_and_reregister(self):
        raw=bundle()
        a=self.put(raw)["registration_receipt"]
        b=self.put(raw)["registration_receipt"]
        c=store.verify(self.root)["datasets"][0]["registration_receipt"]
        self.assertEqual(a,b);self.assertEqual(b,c)
        self.assertEqual(a["authority"],"CANDIDATE_STORAGE_ONLY")

    def test_audit_excludes_only_by_explicit_reason_and_no_dataset_hash(self):
        self.put(bundle())
        db=self.root/"data/learning/learning-assets.sqlite3"
        before=store.sha(db.read_bytes())
        a=store.audit_dataset_gate(self.root,"Qwen/Qwen3.5-4B")
        self.assertEqual(a,store.audit_dataset_gate(self.root,"Qwen/Qwen3.5-4B"))
        self.assertEqual(a["candidate_count"],2)
        self.assertEqual(a["admitted_count"],0)
        self.assertEqual(a["excluded_counts"],{"LEARNING_RIGHTS_CONFIRMATION_NOT_CONNECTED":2,
            "EVALUATION_ISOLATED":1,"NON_SFT_RECOVERY":1})
        self.assertIsNone(a["dataset_sha256"])
        self.assertEqual(a["rights_receipts"],[])
        self.assertEqual(store.sha(db.read_bytes()),before)

    def test_permissive_flag_does_not_authorize(self):
        self.put(bundle())
        from learning_asset_contract import assert_local_learning_execution_allowed
        record=store.get_candidate(self.root,"debugai-v0.3:case-1")
        with patch("learning_asset_contract.RIGHTS_LEDGER_READBACK_CONNECTED",True):
            with self.assertRaisesRegex(LearningAssetContractError,"NOT_CONNECTED"):
                assert_local_learning_execution_allowed(record)
        with patch.object(store,"assert_local_learning_execution_allowed",return_value=None):
            a=store.audit_dataset_gate(self.root,"Qwen/Qwen3.5-4B")
            self.assertEqual(a["admitted_count"],0)
            self.assertEqual(a["excluded_counts"]["LEARNING_OWNER_RECEIPT_AND_INDEPENDENT_ACCEPTANCE_REQUIRED"],2)

    def test_rights_binding_shape_never_authorizes(self):
        self.put(bundle())
        from learning_asset_contract import rights_readback_binding, validate_rights_readback_shape
        r=store.get_candidate(self.root,"debugai-v0.3:case-1")
        kw={"purpose":"local_learning","target_model":"Qwen/Qwen3.5-4B"}
        binding=rights_readback_binding(r,**kw)
        fixture={"schema":"gace.rights-confirmation.v1","binding":binding,
             "receipt_id":"test-fixture","owner_id":"fixture-owner","evidence_sha256":"a"*64,
             "issued_at":10,"expires_at":20,"revocation_state":"not_revoked","decision":"allowed"}
        self.assertEqual(validate_rights_readback_shape(r,fixture,now=15,**kw)["status"],"SHAPE_VALID_NOT_AUTHORIZED")
        with self.assertRaisesRegex(LearningAssetContractError,"NOT_CONNECTED"):
            assert_local_learning_execution_allowed(r,rights_confirmation=fixture)
        for key,value,code in (("expires_at",15,"EXPIRED"),("revocation_state","revoked","DENIED"),
                               ("decision","denied","DENIED"),("binding",{**binding,"asset_sha256":"0"*64},"BINDING_MISMATCH")):
            with self.subTest(key=key),self.assertRaisesRegex(LearningAssetContractError,code):
                validate_rights_readback_shape(r,{**fixture,key:value},now=15,**kw)
        ext={"purpose":"external_teacher_transmission","target_model":"Qwen/Qwen3.5-4B"}
        with self.assertRaisesRegex(LearningAssetContractError,"PROVIDER_INVALID"):
            rights_readback_binding(r,provider="unknown",**ext)
        self.assertNotEqual(rights_readback_binding(r,provider="deepseek/deepseek-v4.1-flash-1017",**ext),binding)

    def test_snapshot_dedup_across_dataset_versions_preserves_all_sources(self):
        self.put(bundle("0.3"))
        self.put(bundle("0.4"))
        a=store.get_candidate(self.root,"debugai-v0.3:case-1")
        b=store.get_candidate(self.root,"debugai-v0.4:case-1")
        self.assertNotEqual(a["learning_asset_id"],b["learning_asset_id"])
        self.assertEqual(store.stable_asset_identity(a),store.stable_asset_identity(b))
        result=store.audit_dataset_gate(self.root,"Qwen/Qwen3.5-4B")
        self.assertEqual(result["candidate_count"],4)
        self.assertEqual(result["unique_candidate_groups"],2)
        self.assertEqual(result["duplicate_candidate_count"],2)
        self.assertEqual(result["evaluation_isolation"],"PASS_EXACT_CASE_GROUP_SOURCE_PROMPT")
        self.assertEqual(result["excluded_counts"]["LEARNING_RIGHTS_CONFIRMATION_NOT_CONNECTED"],4)
        self.assertEqual(result["admitted_count"],0)
        self.assertEqual(len(result["candidate_registration_receipts"]),2)
        self.assertIsNone(result["dataset_sha256"])

    def test_candidate_evaluation_commitment_does_not_invent_holdout(self):
        self.put(bundle())
        a=store.audit_dataset_gate(self.root,"Qwen/Qwen3.5-4B")
        with closing(sqlite3.connect(self.root/"data/learning/learning-assets.sqlite3")) as db:
            rows=[json.loads(row[0]) for row in db.execute("SELECT metadata FROM assets ORDER BY asset_id")]
        expected=store.sha(store._dump([r for r in rows if r["split"]=="eval"]).encode())
        self.assertEqual(a["evaluation_candidate_sha256"],expected)
        self.assertEqual(a["candidate_provenance_sha256"],store.sha(store._dump(rows).encode()))
        self.assertEqual(a["evaluation_candidate_count"],1)
        self.assertEqual(a["holdout_candidate_count"],0)
        self.assertIsNone(a["holdout_candidate_sha256"])
        self.assertIsNone(a["holdout_sha256"])
        self.assertEqual(a["holdout_status"],"NOT_REGISTERED")
        self.assertNotIn("secret label",json.dumps(a))
        self.assertEqual(a,store.audit_dataset_gate(self.root,"Qwen/Qwen3.5-4B"))

    def test_unverified_teacher_and_unexecuted_or_failed_recovery_never_admitted(self):
        def mark(rows):
            rows["candidates/training_sft.jsonl"][0].update(teacher_model="deepseek",verification_status="teacher_correction")
            rows["candidates/training_recovery.jsonl"][0].update(verification_status="not_executed")
        self.put(bundle(edit=mark))
        def failed(rows):
            mark(rows)
            rows["candidates/training_recovery.jsonl"][0].update(verification_status="failed")
        self.put(bundle("0.4",edit=failed))
        with patch.object(store,"assert_local_learning_execution_allowed",return_value=None):
            a=store.audit_dataset_gate(self.root,"Qwen/Qwen3.5-4B")
        self.assertEqual(a["unverified_candidate_counts"],{"sft":2,"recovery":2})
        self.assertEqual(a["teacher_output_admitted_count"],0)
        self.assertEqual(a["execution_verified_recovery_admitted_count"],0)
        self.assertEqual(a["independent_verification_status"],"NOT_CONNECTED")
        self.assertEqual(a["admitted_count"],0)
        self.assertIsNone(a["dataset_sha256"])

    def test_snapshot_rejects_cross_split_readback_even_if_insertion_bypassed(self):
        self.put(bundle())
        with closing(sqlite3.connect(self.root/"data/learning/learning-assets.sqlite3")) as db:
            r=json.loads(db.execute("SELECT metadata FROM assets WHERE split='eval'").fetchone()[0])
            r["example_group_id"]="group-1"
            db.execute("UPDATE assets SET metadata=? WHERE split='eval'",(store._dump(r),))
            db.commit()
            with self.assertRaisesRegex(LearningAssetContractError,"SNAPSHOT_SPLIT_CONFLICT"):
                store._snapshot_candidate_groups(db)
        with self.assertRaisesRegex(LearningAssetContractError,"READBACK_MISMATCH"):
            store.audit_dataset_gate(self.root,"Qwen/Qwen3.5-4B")
