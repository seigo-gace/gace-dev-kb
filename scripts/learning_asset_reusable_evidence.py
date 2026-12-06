"""Read-only reuse of the existing ACTIVE ModuleCatalog case sidecar.

No new index, DB, owner grant, model training, search-corpus write or external
transport. The local review material is not a label-free teacher input.
"""
import re
from pathlib import Path
from learning_asset_store import _real_dir, _read_regular_bytes, _json, _jsonl, _dump, sha, fail

_FIELDS=("casesSha256","knowledgeMetadataSha256","deliveryManifestSha256")
_NAMES=("cases.jsonl","knowledge-metadata.jsonl","delivery-manifest.json")
def _child(root,*parts):
    for part in parts:
        child=_real_dir(root/part)
        if child.parent!=root:
            fail("LEARNING_REUSE_PATH_UNSAFE")
        root=child
    return root

def _read(path,limit):
    # Use the same bounded and race-checked read as original intake.
    return _read_regular_bytes(path,limit)

def _authority(path):
    raw=_read(path,1024*1024)
    value=_json(raw[3:] if raw.startswith(b"\xef\xbb\xbf") else raw)
    if not isinstance(value,dict):
        fail("LEARNING_REUSE_AUTHORITY_INVALID")
    return raw,value

def _snapshot(root):
    root=_real_dir(root)
    current=_child(root,"data","knowledge-sources","accepted","modulecatalog-reusable-current")
    marker_path=_child(root,"data","knowledge-records")/"modulecatalog-reusable-active.json"
    state_path=current/"runtime-state.json"
    mb,m=_authority(marker_path)
    sb,s=_authority(state_path)
    commit=m.get("catalogCommit")
    if not isinstance(commit,str) or not re.fullmatch("[a-fA-F0-9]{40}",commit):
        fail("LEARNING_REUSE_COMMIT_INVALID")
    receipt_path=_child(root,"data","knowledge-intake","modulecatalog","receipts")/(commit+".json")
    rb,r=_authority(receipt_path)
    if any(x.get("status")!="ACTIVE" or x.get("catalogCommit")!=commit or x.get("projectionSchemaVersion")!=2 for x in (m,s,r)):
        fail("LEARNING_REUSE_ACTIVE_AUTHORITY_MISMATCH")
    blobs={}
    for field,name in zip(_FIELDS,_NAMES):
        raw=_read(current/name,128*1024*1024)
        digest=sha(raw)
        values=[x.get(field) for x in (m,s,r)]
        if not all(isinstance(v,str) and re.fullmatch("[a-fA-F0-9]{64}",v) and v.lower()==digest for v in values):
            fail("LEARNING_REUSE_SIDECAR_HASH_MISMATCH")
        blobs[name]=raw
    cases=list(_jsonl(blobs["cases.jsonl"]))
    metadata=list(_jsonl(blobs["knowledge-metadata.jsonl"]))
    for field,n in (("caseCount",len(cases)),("knowledgeUnitCount",len(metadata))):
        if not all(type(x.get(field)) is int and x[field]==n for x in (m,s,r)):
            fail("LEARNING_REUSE_SIDECAR_COUNT_MISMATCH")
    if _read(marker_path,1024*1024)!=mb or _read(state_path,1024*1024)!=sb or _read(receipt_path,1024*1024)!=rb:
        fail("LEARNING_REUSE_ACTIVE_CHANGED")
    binding={"schema":"gace.kb.active-case-evidence.v1","catalog_commit":commit.lower(),"case_count":len(cases),"knowledge_count":len(metadata),"sidecar_sha256":{n:sha(blobs[n]) for n in _NAMES}}
    snapshot_sha256=sha(_dump(binding).encode())
    parents={};units={};unit_ids=set()
    for raw,row in metadata:
        parent=row.get("parent_asset_id")
        gace=row.get("_gace")
        verification=row.get("verification")
        if not isinstance(parent,str) or not parent or not isinstance(gace,dict) or gace.get("commit")!=commit or not isinstance(verification,dict) or verification.get("status")!="verified":
            fail("LEARNING_REUSE_PARENT_PROVENANCE_INVALID")
        kid=row.get("knowledge_id")
        if not isinstance(kid,str) or not kid or kid in unit_ids:
            fail("LEARNING_REUSE_KNOWLEDGE_ID_INVALID")
        unit_ids.add(kid)
        parents.setdefault(parent,[]).append(kid)
        # Retain the exact source line only in this local snapshot.
        units[kid]=(sha(raw),row)
    return binding,snapshot_sha256,parents,cases,units

def read_active_case_evidence(root, *, case_ids=None, include_local_review_payload=False, expected_snapshot_sha256=None):
    """Discover references or return an exact local review-only case batch."""
    if case_ids is not None:
        if not isinstance(case_ids,(list,tuple)) or not case_ids or not all(isinstance(x,str) and x for x in case_ids) or len(set(case_ids))!=len(case_ids):
            fail("LEARNING_REUSE_CASE_IDS_INVALID")
        case_ids=tuple(case_ids)
    if include_local_review_payload and (case_ids is None or not isinstance(expected_snapshot_sha256,str)):
        fail("LEARNING_REUSE_REVIEW_SNAPSHOT_REQUIRED")
    binding,digest,parents,cases,units=_snapshot(root)
    if expected_snapshot_sha256 is not None and expected_snapshot_sha256!=digest:
        fail("LEARNING_REUSE_SNAPSHOT_MISMATCH")
    references={}
    for raw,row in cases:
        case_id=row.get("case_id")
        parent=row.get("parent_asset_id")
        if not isinstance(case_id,str) or not case_id or case_id in references or parent not in parents or not isinstance(row.get("test_content"),str) or not row["test_content"].strip() or not isinstance(row.get("source_test"),str) or not row["source_test"].strip():
            fail("LEARNING_REUSE_CASE_PROVENANCE_INVALID")
        missing=[k for k in ("scenario","input","expected","actual") if row.get(k) in (None,"",[],{})]
        ref={"case_id":case_id,"parent_asset_id":parent,"case_source_sha256":sha(raw),"source_test":row["source_test"],"catalog_commit":binding["catalog_commit"],"parent_knowledge_ids":sorted(parents[parent]),"source_test_result":row.get("result"),"missing_training_fields":missing,"authority":"SOURCE_EVIDENCE_ONLY","execution_authorized":False,"training_ready":False}
        references[case_id]=(ref,row)
    chosen=tuple(sorted(references)) if case_ids is None else case_ids
    if any(i not in references for i in chosen):
        fail("LEARNING_REUSE_CASE_NOT_FOUND")
    out=[]
    for i in chosen:
        ref,row=references[i]
        out.append({"reference":ref,"local_review_only":row} if include_local_review_payload else ref)
    return {**binding,"snapshot_sha256":digest,"authority":"SOURCE_EVIDENCE_ONLY","execution_authorized":False,"training_ready_count":0,"references":out}

def read_active_learning_candidates(root, *, knowledge_ids=None, expected_snapshot_sha256=None):
    """Local, metadata-only candidate discovery from verified ACTIVE units.

    Original line digests, stable identities, catalog/source paths and source
    provenance remain attached. No source text, answers, inferred scenario,
    model capability, rights grant or training eligibility is emitted.
    This is a view of the existing assets, not another persistent KB/index.
    """
    binding,digest,parents,cases,units=_snapshot(root)
    if expected_snapshot_sha256 is not None and expected_snapshot_sha256!=digest:
        fail("LEARNING_REUSE_SNAPSHOT_MISMATCH")
    if knowledge_ids is None:
        ids=sorted(units)
    elif (not isinstance(knowledge_ids,(list,tuple)) or not knowledge_ids
          or not all(isinstance(i,str) and i for i in knowledge_ids)
          or len(set(knowledge_ids))!=len(knowledge_ids)):
        fail("LEARNING_REUSE_KNOWLEDGE_IDS_INVALID")
    else:
        ids=list(knowledge_ids)
    if any(i not in units for i in ids):
        fail("LEARNING_REUSE_KNOWLEDGE_NOT_FOUND")
    case_map={};case_ids=set()
    for raw,row in cases:
        parent=row.get("parent_asset_id");case=row.get("case_id");source=row.get("source_test")
        if (parent not in parents or not isinstance(case,str) or not case
            or not isinstance(source,str) or not source
            or not isinstance(row.get("test_content"),str) or not row["test_content"].strip()):
            fail("LEARNING_REUSE_CASE_PROVENANCE_INVALID")
        key=(parent,case)
        if case in case_ids:
            fail("LEARNING_REUSE_CASE_PROVENANCE_INVALID")
        case_ids.add(case)
        case_map[key]={"case_id":case,"source_test":source,"source_sha256":sha(raw),
                       "result":row.get("result"),
                       "missing_training_fields":[k for k in ("scenario","input","expected","actual") if row.get(k) in (None,"",[],{})]}
    by_source={}
    for (parent,_),case in case_map.items():
        by_source.setdefault((parent,case["source_test"]),[]).append(case)
    out=[]
    for kid in ids:
        line_digest,row=units[kid]
        parent=row["parent_asset_id"];gace=row["_gace"]
        repo=gace.get("repository");source=gace.get("source")
        paths=row.get("source_paths");integrity=row.get("integrity");kind=row.get("knowledge_kind")
        provenance=row.get("provenance")
        missing=[]
        if (not isinstance(repo,str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+",repo)
            or source!=f"modulecatalog:{repo}@{gace.get('commit')}#assets/{parent}::{kid}"):
            missing.append("repository_source_reference")
        if not isinstance(paths,list) or not paths or not all(isinstance(p,str) and p.strip() for p in paths):
            missing.append("source_paths");paths=[]
        if not isinstance(kind,str) or not kind:
            missing.append("knowledge_kind");kind=None
        if not isinstance(integrity,dict) or not all(isinstance(integrity.get(k),str) and re.fullmatch("[a-fA-F0-9]{64}",integrity[k]) for k in ("asset_hash","bundle_hash")):
            missing.append("source_integrity")
        if not isinstance(provenance,dict) or not provenance:
            missing.append("source_provenance")
        matched={}
        for path in paths:
            for case in by_source.get((parent,path),[]):
                matched[case["case_id"]]=case
        case_refs=[matched[k] for k in sorted(matched)]
        # Knowledge ID is the existing stable unit identity. Use no changing
        # catalog revision in the stable key; the versioned binding includes it.
        stable=sha(_dump([repo,parent,kid]).encode())
        reference={"stable_candidate_id":"kb-unit:"+stable,"knowledge_id":kid,
                   "parent_asset_id":parent,"catalog_commit":binding["catalog_commit"],
                   "source_line_sha256":line_digest,"knowledge_kind":kind,
                   "repository":repo if isinstance(repo,str) else None,
                   "source_reference":source if isinstance(source,str) else None,
                   "source_paths":sorted(set(paths)),
                   "source_asset_sha256":integrity.get("asset_hash") if isinstance(integrity,dict) else None,
                   "source_bundle_sha256":integrity.get("bundle_hash") if isinstance(integrity,dict) else None,
                   "linked_case_refs":case_refs,"source_verification_status":"verified",
                   "missing_source_fields":missing,"local_learning_rights":"unknown",
                   "independent_learning_verification":False,"training_ready":False,
                   "authority":"SOURCE_EVIDENCE_ONLY","execution_authorized":False}
        out.append({**reference,"candidate_binding_sha256":sha(_dump(reference).encode())})
    if len({x["stable_candidate_id"] for x in out})!=len(out):
        fail("LEARNING_REUSE_DUPLICATE_STABLE_CANDIDATE")
    return {**binding,"snapshot_sha256":digest,"candidate_count":len(out),
            "complete_source_reference_count":sum(not x["missing_source_fields"] for x in out),
            "linked_case_candidate_count":sum(bool(x["linked_case_refs"]) for x in out),
            "training_ready_count":0,"execution_authorized":False,"candidates":out}
