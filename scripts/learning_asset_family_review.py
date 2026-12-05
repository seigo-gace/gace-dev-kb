"""Review existing selected KB candidates without granting training rights.

Local only. No evaluation text or answer is returned. Character-shingle
similarity is a triage signal, NOT independent semantic verification.
Uses the existing SQLite snapshot and rights-binding contract.
"""
from collections import defaultdict
import json, unicodedata
from learning_asset_store import _connect, _audit_all, _dump, sha, fail
from learning_asset_contract import rights_readback_binding
from learning_asset_original_intake import excluded_digests, EXCLUDED_ARCHIVE_SHA

def _selection_digest(value):
    return sha(json.dumps(value,ensure_ascii=True,sort_keys=True,separators=(",",":"),allow_nan=False).encode())

def _selection(receipt):
    fields={"schema","dataset_version","model","purpose","selection_decision_ref","design_revision","excluded_source_sha256","train_count","dev_count","train_selection_sha256","dev_selection_sha256","train_candidates","dev_candidates","status","execution_authorized","rights_verified","independent_verification_complete","final_holdout","training_dataset_sha256","selection_receipt_sha256"}
    if not isinstance(receipt,dict) or set(receipt)!=fields or receipt["schema"]!="gace.kb.initial-selection-receipt.v1":
        fail("LEARNING_SELECTION_INVALID")
    body={k:v for k,v in receipt.items() if k!="selection_receipt_sha256"}
    if _selection_digest(body)!=receipt["selection_receipt_sha256"]:
        fail("LEARNING_SELECTION_DIGEST_MISMATCH")
    if (receipt["status"]!="USER_ADOPTED_REVIEW_SELECTION" or receipt["purpose"]!="INITIAL_LOCAL_SFT_REVIEW"
        or receipt["excluded_source_sha256"]!=EXCLUDED_ARCHIVE_SHA or receipt["training_dataset_sha256"] is not None
        or any(receipt[k] is not False for k in ("execution_authorized","rights_verified","independent_verification_complete","final_holdout"))
        or not all(isinstance(receipt[k],str) and receipt[k] for k in ("dataset_version","model","design_revision","selection_decision_ref"))):
        fail("LEARNING_SELECTION_NOT_REVIEW_ONLY")
    fields={"case_id","asset_id","split","purpose","source_sha256","example_group_id","archive_sha256","kind"}
    seen=set();groups=set()
    for key,split,purpose,kind in (("train","train","INITIAL_SFT","sft"),("dev","eval","DEV","evaluation")):
        rows=receipt[key+"_candidates"]
        if not isinstance(rows,list) or not rows or type(receipt[key+"_count"]) is not int or len(rows)!=receipt[key+"_count"] or _selection_digest(rows)!=receipt[key+"_selection_sha256"]:
            fail("LEARNING_SELECTION_LIST_MISMATCH")
        for item in rows:
            if (not isinstance(item,dict) or set(item)!=fields or not all(isinstance(v,str) and v for v in item.values())
                or (item["split"],item["purpose"],item["kind"])!=(split,purpose,kind)
                or item["archive_sha256"] in excluded_digests() or item["asset_id"] in seen or item["example_group_id"] in groups):
                fail("LEARNING_SELECTION_SCOPE_INVALID")
            seen.add(item["asset_id"]);groups.add(item["example_group_id"])
    return receipt["train_candidates"],receipt["dev_candidates"]

def _shingles(prompt):
    # Unicode normalization supports Japanese and English; preserve letters/numbers.
    compact="".join(c for c in unicodedata.normalize("NFKC",prompt).casefold() if c.isalnum())
    return frozenset(compact[i:i+3] for i in range(max(0,len(compact)-2)))

def _screen(features, *, jaccard=.45, containment=.80, shared_min=12):
    """Sparse candidate enumeration; skip ubiquitous features, report limits."""
    if not (0<jaccard<=1 and 0<containment<=1 and type(shared_min) is int and shared_min>0):
        fail("LEARNING_FAMILY_THRESHOLD_INVALID")
    postings=defaultdict(list)
    for i,fs in enumerate(features):
        for f in fs:postings[f].append(i)
    cap=max(8,len(features)//5)
    skipped=sum(len(members)>cap for members in postings.values())
    hits=[];candidate_count=0
    # Enumerate each unordered candidate once without holding the complete
    # cross-corpus candidate-pair set. Preserve all old screening semantics,
    # including the contribution of common shingles to final similarity.
    for i,a in enumerate(features):
        candidates=set()
        for f in a:
            members=postings[f]
            if len(members)<=cap:
                candidates.update(j for j in members if j>i)
        candidate_count+=len(candidates)
        for j in sorted(candidates):
            b=features[j]
            common=len(a&b)
            if common<shared_min:continue
            jac=common/len(a|b);contain=common/min(len(a),len(b))
            if jac>=jaccard or contain>=containment:
                hits.append((i,j,round(jac,6),round(contain,6)))
    return hits,candidate_count,skipped

def _capture_family_prompt(features,record,prompt):
    # Only the in-process hash-bound normalized prompt becomes a feature set.
    # No evaluation answer, holdout prompt or raw member is passed here.
    if sha(prompt.encode())!=record["provenance"]["prompt_sha256"]:
        fail("LEARNING_FAMILY_PROMPT_MISMATCH")
    aid=record["learning_asset_id"]
    if aid in features:
        fail("LEARNING_FAMILY_DUPLICATE_FEATURE")
    features[aid]=_shingles(prompt)


def _family_features(records, captured):
    """Reuse features derived during the same validated archive read."""
    eligible=sorted((r for r in records if (r["split"]=="train" and r["provenance"]["kind"] in ("sft","recovery")) or (r["split"]=="eval" and r["provenance"]["kind"]=="evaluation")),key=lambda r:r["learning_asset_id"])
    if set(captured)!={r["learning_asset_id"] for r in eligible}:
        fail("LEARNING_FAMILY_FEATURE_BINDING_MISMATCH")
    features=[];exact=defaultdict(list)
    for i,r in enumerate(eligible):
        p=r["provenance"]
        features.append(captured[r["learning_asset_id"]])
        for k in (("case",r["case_id"]),("group",r["example_group_id"]),("origin",r["source_sha256"]),("prompt",p["prompt_sha256"])):
            exact[k].append(i)
    return eligible,features,exact


def review_initial_selection(root,receipt):
    """Rebind an existing reviewed selection to one live read snapshot.

    Compare active train/eval prompt features inside KB. Never read holdout
    payload here and never disclose evaluation IDs, prompt or answer. No
    selected row, similarity hit or rights binding constitutes authorization.
    """
    train,dev=_selection(receipt)
    train_ids={r["asset_id"] for r in train};dev_ids={r["asset_id"] for r in dev}
    selected={r["asset_id"]:r for r in train+dev}
    db=_connect(root)
    try:
        db.execute("BEGIN")
        records=[];captured={}
        _audit_all(db,lambda m,rs,d:records.extend(rs),active_only=True,
                   on_family_prompt=lambda r,p:_capture_family_prompt(captured,r,p))
        by_id={r["learning_asset_id"]:r for r in records}
        for aid,item in selected.items():
            r=by_id.get(aid)
            if r is None or r["dataset_version"]!=receipt["dataset_version"]:
                fail("LEARNING_SELECTION_STALE")
            p=r["provenance"]
            actual={"case_id":r["case_id"],"asset_id":aid,"split":r["split"],"purpose":item["purpose"],"source_sha256":r["source_sha256"],"example_group_id":r["example_group_id"],"archive_sha256":p["archive_sha256"],"kind":p["kind"]}
            if actual!=item or r["verification_state"]!="candidate":
                fail("LEARNING_SELECTION_STALE")
        eligible,features,exact=_family_features(records,captured)
        hits,pairs,skipped=_screen(features)
        # Exact matches remain detectable even if all shingles are ubiquitous.
        exact_pairs=set()
        for ids in exact.values():
            if len(ids)>1:
                for n,i in enumerate(ids):
                    for j in ids[n+1:]:exact_pairs.add((i,j))
        risk_pairs=exact_pairs|{(i,j) for i,j,_,_ in hits}
        train_risks=set();cross_risks=set();selected_pair_count=0
        for i,j in risk_pairs:
            a,b=eligible[i],eligible[j];ai=a["learning_asset_id"];bi=b["learning_asset_id"]
            if ai in train_ids and bi in train_ids:selected_pair_count+=1
            if a["split"]==b["split"]=="train":
                train_risks.update({ai,bi}&train_ids)
            elif a["split"]!=b["split"]:
                cross_risks.update({ai,bi}&train_ids)
        # Return only selected training bindings; no evaluation identity/text.
        bindings=[rights_readback_binding(by_id[r["asset_id"]],purpose="local_learning",target_model=receipt["model"]) for r in train]
        body={"selection_receipt_sha256":receipt["selection_receipt_sha256"],"target_model":receipt["model"],"dataset_version":receipt["dataset_version"],"train_count":len(train_ids),"dev_count":len(dev_ids),"selected_train_rights_bindings":bindings,"candidate_train_count":sum(r["split"]=="train" for r in eligible),"candidate_eval_count":sum(r["split"]=="eval" for r in eligible),"holdout_unassessed_count":sum(r["split"]=="holdout" for r in records),"lexical_candidate_pair_count":pairs,"lexical_hit_count":len(hits),"exact_pair_count":len(exact_pairs),"skipped_common_shingles":skipped,"selected_train_pair_count":selected_pair_count,"selected_train_review_asset_ids":sorted(train_risks),"selected_cross_split_review_asset_ids":sorted(cross_risks),"method":"LOCAL_SPARSE_CHARACTER_TRIGRAM_REVIEW_ONLY_V1","semantic_verified":False,"rights_verified":False,"independent_verification_complete":False,"execution_authorized":False}
        return {**body,"review_sha256":sha(_dump(body).encode())}
    finally:
        db.close()

def _exact_review(records, train_ids):
    """Group exact identities without materializing all pairs."""
    groups=defaultdict(list)
    for r in records:
        p=r["provenance"]
        for key in (("case",r["case_id"]),("group",r["example_group_id"]),
                    ("origin",r["source_sha256"]),("prompt",p["prompt_sha256"])):
            groups[key].append(r)
    within=set()
    cross=set()
    for members in groups.values():
        candidates={r["learning_asset_id"] for r in members
                    if r["learning_asset_id"] in train_ids}
        if len(candidates)>1:
            within.update(candidates)
        if candidates and any(r["split"]!="train" for r in members):
            cross.update(candidates)
    return within,cross


def _lineage_review(records, train_ids):
    """Hold transitive declared ancestry without confusing it with equality.

    Only explicitly cited digests create edges. Merely sharing an archive
    or file is not a declaration of the same problem. Preserve the original
    rows and all counterexamples; ambiguous groups require owner review.
    """
    origins=defaultdict(list)
    descendants=defaultdict(list)
    for r in records:
        p=r["provenance"]
        for digest in {r["source_sha256"],p["archive_sha256"],
                       p.get("source_file_sha256")} - {None}:
            origins[digest].append(r)
        for digest in set(p.get("lineage_sha256",())):
            descendants[digest].append(r)
    by_id={r["learning_asset_id"]:r for r in records}
    parent={}
    def find(a):
        parent.setdefault(a,a)
        while parent[a]!=a:
            parent[a]=parent[parent[a]]
            a=parent[a]
        return a
    def union(a,b):
        a,b=find(a),find(b)
        if a!=b:
            parent[max(a,b)]=min(a,b)
    for digest,derived in descendants.items():
        members={r["learning_asset_id"]:r
                 for r in origins.get(digest,[])+derived}
        sources={(r["provenance"].get("source_file_sha256") or
                  r["provenance"]["archive_sha256"]) for r in members.values()}
        if len(sources)<2:
            continue
        ids=sorted(members)
        for aid in ids[1:]:
            union(ids[0],aid)
    components=defaultdict(set)
    for aid in parent:
        components[find(aid)].add(aid)
    within=set();cross=set()
    for members in components.values():
        candidates=members&train_ids
        if len(members)>1:
            within.update(candidates)
        if candidates and any(by_id[aid]["split"]!="train" for aid in members):
            cross.update(candidates)
    return within,cross


def measure_family_screen(prompts, adjudicated_pairs, *, jaccard=.45, containment=.80, shared_min=12):
    """Offline calibration only; explicit labels are not rights or authority.

    Report screening false positives/negatives on an independently supplied
    labeled sample. No raw prompt, label answer or evaluation identity in the
    result; no persistent threshold change or automatic admission.
    """
    if (not isinstance(prompts,(list,tuple)) or len(prompts)<2
            or not all(isinstance(p,str) and p.strip() for p in prompts)
            or not isinstance(adjudicated_pairs,(list,tuple)) or not adjudicated_pairs):
        fail("LEARNING_FAMILY_CALIBRATION_INVALID")
    labels={}
    for pair in adjudicated_pairs:
        if not isinstance(pair,(list,tuple)) or len(pair)!=3:
            fail("LEARNING_FAMILY_CALIBRATION_PAIR_INVALID")
        i,j,duplicate=pair
        if type(i) is not int or type(j) is not int or not 0<=i<j<len(prompts) or type(duplicate) is not bool or (i,j) in labels:
            fail("LEARNING_FAMILY_CALIBRATION_PAIR_INVALID")
        labels[i,j]=duplicate
    features=[_shingles(p) for p in prompts]
    hits,pairs,skipped=_screen(features,jaccard=jaccard,containment=containment,shared_min=shared_min)
    found={(i,j) for i,j,_,_ in hits}
    # Exact identity uses the same casefold/whitespace normalization as intake.
    normalized=[" ".join(p.casefold().split()) for p in prompts]
    stats={"true_positive":0,"false_positive":0,"false_negative":0,"true_negative":0}
    for (i,j),duplicate in labels.items():
        hit=(i,j) in found or normalized[i]==normalized[j]
        key=("true_" if hit==duplicate else "false_")+("positive" if hit else "negative")
        stats[key]+=1
    body={"schema":"gace.kb.family-screen-calibration.v1","labeled_pairs":len(labels),
          "prompt_count":len(prompts),"thresholds":{"jaccard":jaccard,"containment":containment,"shared_min":shared_min},
          "sample_sha256":sha(_dump([list(prompts),list(adjudicated_pairs)]).encode()),
          "candidate_pairs":pairs,"skipped_common_shingles":skipped,**stats,
          "semantic_verified":False,"execution_authorized":False}
    return {**body,"calibration_sha256":sha(_dump(body).encode())}


def review_candidate_families(root,asset_ids):
    """Review arbitrary active training candidate IDs across dataset versions.

    A hit holds candidates pending independent review; a miss is not semantic
    clearance. Evaluation and holdout IDs, prompts and answers are not returned.
    No external access, mutation, or training authority.
    """
    from learning_asset_store import _id
    if not isinstance(asset_ids,(list,tuple)) or not asset_ids:
        fail("LEARNING_FAMILY_IDS_INVALID")
    ids=tuple(_id(a) for a in asset_ids)
    if len(set(ids))!=len(ids):
        fail("LEARNING_FAMILY_DUPLICATE_ID")
    db=_connect(root)
    try:
        db.execute("BEGIN")
        records=[];captured={}
        _audit_all(db,lambda m,rs,d:records.extend(rs),active_only=True,
                   on_family_prompt=lambda r,p:_capture_family_prompt(captured,r,p))
        records.sort(key=lambda r:r["learning_asset_id"])
        train_ids={r["learning_asset_id"] for r in records
                   if r["split"]=="train"
                   and r["provenance"]["kind"] in ("sft","recovery")
                   and r["verification_state"]=="candidate"}
        requested=set(ids)
        if not requested<=train_ids:
            fail("LEARNING_FAMILY_ASSET_NOT_ACTIVE_TRAIN_CANDIDATE")
        eligible,features,_=_family_features(records,captured)
        exact_within,exact_cross=_exact_review(records,train_ids)
        lineage_within,lineage_cross=_lineage_review(records,train_ids)
        hits,pairs,skipped=_screen(features)
        lexical_within=set()
        lexical_cross=set()
        for i,j,_,_ in hits:
            a,b=eligible[i],eligible[j]
            affected={a["learning_asset_id"],b["learning_asset_id"]}&train_ids
            if a["split"]==b["split"]=="train":
                lexical_within.update(affected)
            elif a["split"]!=b["split"]:
                lexical_cross.update(affected)
        reasons={"exact_train":exact_within,"exact_cross_split":exact_cross,
                 "lineage_train":lineage_within,"lineage_cross_split":lineage_cross,
                 "lexical_train":lexical_within,"lexical_cross_split":lexical_cross}
        held=set().union(*reasons.values())&requested
        body={"schema":"gace.kb.candidate-family-review.v1",
              "candidate_snapshot_sha256":sha(_dump(records).encode()),
              "requested_train_asset_ids":list(ids),
              "active_train_candidate_count":len(train_ids),
              "review_hold_asset_ids":sorted(held),
              "unflagged_review_only_asset_ids":sorted(requested-held),
              "hold_reasons":{k:sorted(v&requested) for k,v in reasons.items()},
              "lexical_candidate_pair_count":pairs,
              "lexical_hit_count":len(hits),
              "skipped_common_shingles":skipped,
              "holdout_unassessed_count":sum(r["split"]=="holdout" for r in records),
              "method":"EXACT_LINEAGE_LOCAL_SPARSE_LEXICAL_REVIEW_V1",
              "semantic_verified":False,"rights_verified":False,
              "independent_verification_complete":False,"execution_authorized":False}
        return {**body,"review_sha256":sha(_dump(body).encode())}
    finally:
        db.close()
