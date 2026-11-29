"""Read-only reuse of the existing ACTIVE ModuleCatalog case sidecar.

No new index, DB, owner grant, model training, search-corpus write or external
transport. The local review material is not a label-free teacher input.
"""
import re
import stat
from pathlib import Path
from learning_asset_store import _real_dir, _json, _jsonl, _dump, sha, fail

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
    st=path.lstat()
    if not stat.S_ISREG(st.st_mode) or getattr(st,"st_file_attributes",0)&0x400 or st.st_size>limit:
        fail("LEARNING_REUSE_FILE_UNSAFE")
    with path.open("rb") as f:
        data=f.read(limit+1)
    if len(data)>limit:
        fail("LEARNING_REUSE_FILE_UNSAFE")
    return data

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
    if m.get("status")!="ACTIVE" or r.get("status")!="ACTIVE" or any(x.get("catalogCommit")!=commit or x.get("projectionSchemaVersion")!=2 for x in (m,s,r)):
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
    parents={}
    for _,row in metadata:
        parent=row.get("parent_asset_id")
        gace=row.get("_gace")
        verification=row.get("verification")
        if not isinstance(parent,str) or not parent or not isinstance(gace,dict) or gace.get("commit")!=commit or not isinstance(verification,dict) or verification.get("status")!="verified":
            fail("LEARNING_REUSE_PARENT_PROVENANCE_INVALID")
        parents.setdefault(parent,[]).append(row["knowledge_id"])
    return binding,snapshot_sha256,parents,cases

def read_active_case_evidence(root, *, case_ids=None, include_local_review_payload=False, expected_snapshot_sha256=None):
    """Discover references or return an exact local review-only case batch."""
    if case_ids is not None:
        if not isinstance(case_ids,(list,tuple)) or not case_ids or not all(isinstance(x,str) and x for x in case_ids) or len(set(case_ids))!=len(case_ids):
            fail("LEARNING_REUSE_CASE_IDS_INVALID")
        case_ids=tuple(case_ids)
    if include_local_review_payload and (case_ids is None or not isinstance(expected_snapshot_sha256,str)):
        fail("LEARNING_REUSE_REVIEW_SNAPSHOT_REQUIRED")
    binding,digest,parents,cases=_snapshot(root)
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
