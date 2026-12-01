"""Initial-selection binding and bounded local family-review regressions."""
import pathlib,tempfile,unittest,sys,json
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
import learning_asset_store as store
import learning_asset_original_intake as intake
import learning_asset_family_review as family
from learning_asset_contract import LearningAssetContractError

class InitialSelectionReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=pathlib.Path(self.temp.name)
        (self.root/"data").mkdir()
        self.version="2027.1.83"
        p1="Review the payment transaction and preserve the original ledger before applying correction"
        p2="Review the payment transaction and preserve the original ledger before applying correction; do not commit"
        rows={"train.jsonl":("training_sft",[{"id":"sft-a","instruction":p1,"context":"fixture"},{"id":"sft-b","instruction":p2,"context":"fixture"}]),"dev.jsonl":("evaluation",[{"id":"dev-a","instruction":p1+" then verify the receipt","answer":"PRIVATE EVAL LABEL"}]),"hold.jsonl":("holdout",[{"id":"held-a","instruction":"Hidden test prompt","answer":"HIDDEN LABEL"}])}
        blobs={};descriptors={}
        for name,(role,items) in rows.items():
            raw="".join(json.dumps(x)+"\n" for x in items).encode()
            blobs[name]=raw
            descriptors[name]={"role":role,"source_id":"fixture","sha256":store.sha(raw),"bytes":len(raw),"count":len(items),"lineage_sha256":[]}
        raw=intake.build_generic(self.version,descriptors,blobs)
        p=self.root/"input.zip";p.write_bytes(raw);store.register(self.root,p,store.sha(raw))
        _,records=intake.inspect(raw,store.sha(raw))
        self.rows={r["case_id"]:r for r in records}
    def item(self,case,purpose):
        r=self.rows[case];p=r["provenance"]
        return {"case_id":case,"asset_id":r["learning_asset_id"],"split":r["split"],"purpose":purpose,"source_sha256":r["source_sha256"],"example_group_id":r["example_group_id"],"archive_sha256":p["archive_sha256"],"kind":p["kind"]}
    def receipt(self):
        train=[self.item("sft-a","INITIAL_SFT"),self.item("sft-b","INITIAL_SFT")]
        dev=[self.item("dev-a","DEV")]
        body={"schema":"gace.kb.initial-selection-receipt.v1","dataset_version":self.version,"model":"Qwen/Qwen3.5-4B","purpose":"INITIAL_LOCAL_SFT_REVIEW","selection_decision_ref":"fixture","design_revision":"fixture","excluded_source_sha256":intake.EXCLUDED_ARCHIVE_SHA,"train_count":2,"dev_count":1,"train_selection_sha256":family._selection_digest(train),"dev_selection_sha256":family._selection_digest(dev),"train_candidates":train,"dev_candidates":dev,"status":"USER_ADOPTED_REVIEW_SELECTION","execution_authorized":False,"rights_verified":False,"independent_verification_complete":False,"final_holdout":False,"training_dataset_sha256":None}
        return {**body,"selection_receipt_sha256":family._selection_digest(body)}
    def rehash(self,r):
        r["train_selection_sha256"]=family._selection_digest(r["train_candidates"])
        r["dev_selection_sha256"]=family._selection_digest(r["dev_candidates"])
        r["selection_receipt_sha256"]=family._selection_digest({k:v for k,v in r.items() if k!="selection_receipt_sha256"})
    def test_consumed_originals_are_label_free_local_practice_not_a_replay(self):
        import time
        from contextlib import closing
        from unittest.mock import patch
        from learning_asset_contract import rights_readback_binding
        record=self.rows["sft-a"]
        aid=record["learning_asset_id"]
        model="Qwen/Qwen3.5-4B"
        version="formal-practice-fixture"
        snapshot={"dataset_version":version,"target_model":model,"asset_ids":[aid],
                  "stable_asset_identities":[store.stable_asset_identity(record)],"dataset_digest":"a"*64}
        consumed={"consumption_digest":"b"*64,"binding":{"model":model}}
        now=int(time.time())
        grant={"schema":"gace.rights-confirmation.v1","binding":rights_readback_binding(record,purpose="local_learning",target_model=model),
               "receipt_id":"fixture-grant","owner_id":"fixture-owner","evidence_sha256":"c"*64,
               "issued_at":now-60,"expires_at":now+60,"revocation_state":"not_revoked","decision":"allowed"}
        def read_rights(binding):
            self.assertEqual(binding,grant["binding"])
            return grant
        args={"target_model":model,"dataset_version":version,"consumption_digest":"b"*64,"read_rights":read_rights}
        dbpath=self.root/"data"/"learning"/"learning-assets.sqlite3"
        before=store.sha(dbpath.read_bytes())
        with patch.object(store,"_formal_snapshot",return_value=snapshot),patch.object(store,"read_formal_training_consumption",return_value=consumed):
            result=store.read_consumed_student_practice(self.root,**args)
            self.assertEqual(result["exercises"],store.get_original_review_batch(self.root,[aid]))
            self.assertEqual(result["data_class"],"LOCAL_ONLY")
            self.assertFalse(result["external_transmission_authorized"])
            self.assertFalse(result["training_execution_authorized"])
            self.assertEqual(result["practice_digest"],store.sha(store._dump({k:v for k,v in result.items() if k!="practice_digest"}).encode()))
            for label in ("PRIVATE EVAL LABEL","HIDDEN LABEL","Hidden test prompt"):
                self.assertNotIn(label,json.dumps(result))
            with self.assertRaisesRegex(LearningAssetContractError,"CONSUMPTION_MISMATCH"):
                store.read_consumed_student_practice(self.root,**{**args,"consumption_digest":"0"*64})
            with self.assertRaisesRegex(LearningAssetContractError,"RECEIPT_DENIED"):
                store.read_consumed_student_practice(self.root,**{**args,"read_rights":lambda _:{**grant,"decision":"denied"}})
            with patch.object(store,"_formal_snapshot",return_value={**snapshot,"stable_asset_identities":["0"*64]}):
                with self.assertRaisesRegex(LearningAssetContractError,"SOURCE_CHANGED"):
                    store.read_consumed_student_practice(self.root,**args)
        self.assertEqual(store.sha(dbpath.read_bytes()),before)

    def test_actual_binding_and_no_evaluation_output(self):
        r=self.receipt();a=store.review_initial_selection(self.root,r)
        self.assertEqual(a["train_count"],2)
        self.assertEqual(a["dev_count"],1)
        self.assertEqual(a["holdout_unassessed_count"],1)
        self.assertEqual(len(a["selected_train_rights_bindings"]),2)
        self.assertEqual(a["selected_train_pair_count"],1)
        self.assertTrue(a["selected_cross_split_review_asset_ids"])
        self.assertFalse(a["execution_authorized"])
        self.assertFalse(a["semantic_verified"])
        self.assertEqual(a,store.review_initial_selection(self.root,r))
        out=json.dumps(a)
        for secret in ("PRIVATE EVAL LABEL","HIDDEN LABEL","Hidden test prompt","dev-a","held-a"):
            self.assertNotIn(secret,out)
    def test_tampering_and_fake_grant_rejected(self):
        r=self.receipt();r["model"]="another-model"
        with self.assertRaisesRegex(LearningAssetContractError,"DIGEST_MISMATCH"):
            store.review_initial_selection(self.root,r)
        r=self.receipt();r["execution_authorized"]=True;self.rehash(r)
        with self.assertRaisesRegex(LearningAssetContractError,"NOT_REVIEW_ONLY"):
            store.review_initial_selection(self.root,r)
        r=self.receipt();r["train_candidates"][0]["source_sha256"]="0"*64;self.rehash(r)
        with self.assertRaisesRegex(LearningAssetContractError,"SELECTION_STALE"):
            store.review_initial_selection(self.root,r)
    def test_lexical_triage_preserves_distinct_examples(self):
        a="入力値の検証を先に行い正常な登録済みデータを保持して障害原因を調査する"
        b="入力値の検証を先に行い正常な登録済みデータを保持して障害原因を調査すること"
        c="画像表示の配色を調整し読みやすさを確認する"
        hits,_,_=family._screen([family._shingles(x) for x in (a,b,c)])
        self.assertEqual([(i,j) for i,j,_,_ in hits],[(0,1)])

    def test_general_family_review_across_versions_and_lineage(self):
        old=self.rows["sft-a"]["provenance"]["source_file_sha256"]
        version="2027.1.84"
        rows={
            "repeat.jsonl":("training_sft",[{"id":"sft-b",
                "instruction":"Review the payment transaction and preserve the original ledger before applying correction; do not commit",
                "context":"fixture"}],[]),
            "derived.jsonl":("training_sft",[{"id":"derived-a",
                "instruction":"Reconcile account adjustments using source receipts",
                "context":"fixture"}],[old]),
            "distinct.jsonl":("training_sft",[{"id":"distinct-a",
                "instruction":"画像表示の配色を調整し読みやすさを確認する",
                "context":"fixture"}],[]),
        }
        blobs={};descriptors={}
        for name,(role,items,lineage) in rows.items():
            raw="".join(json.dumps(x)+"\n" for x in items).encode()
            blobs[name]=raw
            descriptors[name]={"role":role,"source_id":"fixture",
                "sha256":store.sha(raw),"bytes":len(raw),"count":len(items),
                "lineage_sha256":lineage}
        raw=intake.build_generic(version,descriptors,blobs)
        p=self.root/"another.zip";p.write_bytes(raw)
        store.register(self.root,p,store.sha(raw))
        _,records=intake.inspect(raw,store.sha(raw))
        new={r["case_id"]:r["learning_asset_id"] for r in records}
        old_id=self.rows["sft-b"]["learning_asset_id"]
        ids=[old_id,new["sft-b"],new["derived-a"],new["distinct-a"]]
        a=store.review_candidate_families(self.root,ids)
        self.assertEqual(a,store.review_candidate_families(self.root,ids))
        self.assertIn(old_id,a["hold_reasons"]["exact_train"])
        self.assertIn(new["sft-b"],a["hold_reasons"]["exact_train"])
        self.assertIn(new["derived-a"],a["hold_reasons"]["lineage_train"])
        self.assertEqual(a["unflagged_review_only_asset_ids"],[new["distinct-a"]])
        self.assertEqual(a["holdout_unassessed_count"],1)
        self.assertFalse(a["semantic_verified"])
        self.assertFalse(a["execution_authorized"])
        self.assertFalse(a["rights_verified"])
        for secret in ("PRIVATE EVAL LABEL","HIDDEN LABEL","Hidden test prompt","dev-a","held-a"):
            self.assertNotIn(secret,json.dumps(a))
        with self.assertRaisesRegex(LearningAssetContractError,"DUPLICATE_ID"):
            store.review_candidate_families(self.root,[old_id,old_id])
        with self.assertRaisesRegex(LearningAssetContractError,"NOT_ACTIVE_TRAIN_CANDIDATE"):
            store.review_candidate_families(self.root,[self.rows["dev-a"]["learning_asset_id"]])

    def test_sparse_screen_matches_previous_pair_enumeration(self):
        import random
        from collections import defaultdict
        rng=random.Random(20261130)
        features=[frozenset(rng.sample(range(60),18)) for _ in range(64)]
        features.extend([features[0],features[1],features[0]|frozenset(range(60,65))])
        postings=defaultdict(list)
        for i,fs in enumerate(features):
            for f in fs:postings[f].append(i)
        cap=max(8,len(features)//5)
        pairs=set();skipped=0
        for members in postings.values():
            if len(members)>cap:
                skipped+=1;continue
            for n,i in enumerate(members):
                for j in members[n+1:]:pairs.add((i,j))
        hits=[]
        for i,j in sorted(pairs):
            a,b=features[i],features[j];common=len(a&b)
            if common<12:continue
            jac=common/len(a|b);contain=common/min(len(a),len(b))
            if jac>=.45 or contain>=.80:hits.append((i,j,round(jac,6),round(contain,6)))
        self.assertEqual(family._screen(features),(hits,len(pairs),skipped))

    def test_family_review_reuses_single_member_read_and_omits_holdout_features(self):
        import zipfile
        from unittest.mock import patch
        original=zipfile.ZipFile.read
        reads=[]
        def observe(z,name,*args,**kwargs):
            reads.append(name.filename if isinstance(name,zipfile.ZipInfo) else name)
            return original(z,name,*args,**kwargs)
        ids=[self.rows["sft-a"]["learning_asset_id"],self.rows["sft-b"]["learning_asset_id"]]
        with patch.object(zipfile.ZipFile,"read",observe),patch.object(family,"_shingles",wraps=family._shingles) as features:
            result=store.review_candidate_families(self.root,ids)
        for name in ("train.jsonl","dev.jsonl","hold.jsonl"):
            self.assertEqual(reads.count(name),1,name)
        self.assertEqual(features.call_count,3)
        self.assertEqual(result["holdout_unassessed_count"],1)
        self.assertFalse(result["execution_authorized"])
        self.assertNotIn("HIDDEN LABEL",json.dumps(result))

    def test_transitive_lineage_reaches_cross_split_family(self):
        def rec(a,split,digest,parents):
            return {"learning_asset_id":a,"split":split,"source_sha256":digest,
                    "provenance":{"archive_sha256":digest,"source_file_sha256":digest,"lineage_sha256":parents}}
        a,b,c,d=("a"*64,"b"*64,"c"*64,"d"*64)
        records=[rec("train-a","train",a,[]),rec("train-b","train",b,[a]),
                 rec("eval-c","eval",c,[b]),rec("different","train",d,[])]
        within,cross=family._lineage_review(records,{"train-a","train-b","different"})
        self.assertEqual(within,{"train-a","train-b"})
        self.assertEqual(cross,{"train-a","train-b"})

    def test_calibration_reports_misses_and_counterexample_holds(self):
        # Explicit synthetic labels: opposite actions are distinct even when
        # wording overlaps; a fully rewritten problem can be missed.
        prompts=["Preserve the database backup before changing the production schema.",
                 "Preserve the database backup before changing the production schema and verify it.",
                 "Delete the database backup before changing the production schema.",
                 "Keep a recoverable copy ahead of a live table migration.",
                 "画像の文字色を変更して読みやすさを検証する",
                 "画像の文字色を変更して読みやすさを検証すること"]
        labels=[(0,1,True),(0,2,False),(0,3,True),(0,4,False),(4,5,True)]
        result=family.measure_family_screen(prompts,labels)
        self.assertEqual(sum(result[k] for k in ("true_positive","false_positive","false_negative","true_negative")),5)
        self.assertGreaterEqual(result["false_negative"],1)
        self.assertGreaterEqual(result["false_positive"],1)
        self.assertFalse(result["semantic_verified"])
        self.assertFalse(result["execution_authorized"])
        self.assertNotIn(prompts[0],json.dumps(result))
        self.assertEqual(result,family.measure_family_screen(prompts,labels))
        with self.assertRaisesRegex(LearningAssetContractError,"CALIBRATION_PAIR_INVALID"):
            family.measure_family_screen(prompts,[(0,1,True),(0,1,False)])
