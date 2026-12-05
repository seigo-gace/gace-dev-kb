
"""Exact original-source intake for existing embedded learning asset store.
Candidate storage only; source claims are not verified by registration.
"""
import io, json, re, stat, zipfile, hashlib
from pathlib import Path, PurePosixPath
from learning_asset_contract import SCHEMA_VERSION, assert_isolated_storage_allowed, validate_learning_bundle, LearningAssetContractError, dev_label_fingerprints, evaluation_purpose, ID_RE
SCHEMA = "gace.kb.original-source-intake.v1"
GENERIC_SCHEMA = "gace.kb.original-source-intake.v2"
# Historical v1 manifest identity; do not change old archive bytes.
EXCLUDED_ARCHIVE_SHA = "c96907f0b9c70110c7697e6be76b26b6680bb210977f1881826167aa76e10643"
ROLE = {"training_sft":"sft", "training_recovery":"recovery", "training_preference":"preference_pairs", "evaluation":"evaluation", "sources":"sources", "original_text":"original_text"}
EXPECTED = {
1:("training_sft",33,"f6aa776f223d28fdba43ea8dd9ae24da65ba1530b46c0079d42b0ed003a682a9"),
2:("training_preference",8,"88ecfc0e551b663c2f1905ee4a1ba58b777907a431d975140f836faccf1181f1"),
3:("training_recovery",6,"a804715c74c78e0023e1a217edd5e6999e6e1a64a97bf4f085457fd4ed2f1e50"),
4:("evaluation",5,"3581fa1a937817e806b159d35ba90740fe3f1f664430a4642b05fb3ce9baf6cc"),
5:("sources",7,"ee7ef7aa4ac939ab0a484186647d73f203cae30008b66ce53bce28b6f4ca2e17"),
7:("original_text",None,"d920f75a52d4aa5a9474f640b8754f6377d0e6b2b317b80c78a56a8af7c8f46c")}
BLOCKS=(("sources",10),("training_sft",9),("training_preference",5),("training_recovery",5),("evaluation",5))
def fail(code): raise LearningAssetContractError(code)
def sha(raw): return hashlib.sha256(raw).hexdigest()
def parse(raw):
    def pairs(items):
        result={}
        for k,v in items:
            if k in result: fail("ORIGINAL_DUPLICATE_KEY")
            result[k]=v
        return result
    try: return json.loads(raw.decode("utf-8"),object_pairs_hook=pairs,parse_constant=lambda _:fail("ORIGINAL_NONFINITE"))
    except (ValueError,UnicodeError) as e: raise LearningAssetContractError("ORIGINAL_JSON_INVALID") from e
def rows(raw):
    for line in raw.splitlines(keepends=True):
        if not line.strip(): fail("ORIGINAL_BLANK_LINE")
        row=parse(line)
        if not isinstance(row,dict): fail("ORIGINAL_ROW_NOT_OBJECT")
        yield line,row
def extract7(raw):
    blocks=re.findall(rb"(?m)^"+b"\x60"*3+rb"jsonl\r?\n(.*?)^"+b"\x60"*3+rb"\r?$",raw,re.S)
    if len(blocks)!=5: fail("ORIGINAL7_BLOCK_COUNT")
    result={}
    for (role,count),data in zip(BLOCKS,blocks):
        if len(list(rows(data)))!=count: fail("ORIGINAL7_ROW_COUNT")
        result[role]=data
    return result
def _derive_members(originals):
    """Re-derive exact archive members without recompression."""
    if set(originals) not in ({1,2,3,4,5},{7}): fail("ORIGINAL_UPLOAD_SET_INVALID")
    version="2026.11.29.1" if 1 in originals else "2026.11.29.7"
    members={}; descriptors={}
    def add(name,raw,upload,role,count):
        members[name]=raw
        descriptors[name]={"bytes":len(raw),"sha256":sha(raw),"upload":upload,"role":role,"count":count}
    for upload,raw in sorted(originals.items()):
        role,count,digest=EXPECTED[upload]
        if sha(raw)!=digest: fail("ORIGINAL_SOURCE_HASH_MISMATCH")
        name=f"original/{upload}/{role}"+(".txt" if upload==7 else ".jsonl")
        if count is not None and len(list(rows(raw)))!=count: fail("ORIGINAL_SOURCE_COUNT_MISMATCH")
        add(name,raw,upload,role,count)
        if upload==7:
            for role,data in extract7(raw).items(): add(f"extracted/7/{role}.jsonl",data,7,role,len(list(rows(data))))
    counts={"sft":0,"recovery":0,"preference_pairs":0,"evaluation":0,"sources":0}
    groups=set()
    for name,d in descriptors.items():
        role=ROLE[d["role"]]
        if role=="original_text": continue
        counts[role]+=d["count"]
        if role in {"sft","recovery"}:
            for _,row in rows(members[name]): groups.add(sha(" ".join(row["instruction"].casefold().split()).encode()))
    counts["unique_training_scenarios"]=len(groups)
    manifest={"schema":SCHEMA,"dataset_name":"DebugAI Orchestration Distillation Dataset","version":version,"training_status":"candidate_original_unverified","independent_eval_required":True,"files":descriptors,"counts":counts,"excluded_archive_sha256":EXCLUDED_ARCHIVE_SHA,"group_basis":"exact_normalized_instruction_only_not_semantic_verification"}
    return {**members,"dataset_manifest.json":json.dumps(manifest,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()}

def build(originals):
    """Package exact original bytes only when an archive is required."""
    buf=io.BytesIO()
    with zipfile.ZipFile(buf,"w",compression=zipfile.ZIP_DEFLATED) as z:
        for n,raw in sorted(_derive_members(originals).items()):
            info=zipfile.ZipInfo(n,(2026,11,29,0,0,0));info.compress_type=zipfile.ZIP_DEFLATED;z.writestr(info,raw)
    return buf.getvalue()

# Operational exclusion state is versioned with the existing KB source.
# Missing or invalid state fails closed; the legacy constant is retained
# solely to reproduce the historical manifest and selection binding.
EXCLUSION_POLICY_PATH=Path(__file__).resolve().parents[1]/"config"/"learning-asset-exclusions.json"
def excluded_digests():
    from learning_asset_store import _read_regular_bytes
    try:
        value=parse(_read_regular_bytes(EXCLUSION_POLICY_PATH,64*1024))
    except (OSError,LearningAssetContractError) as exc:
        raise LearningAssetContractError("ORIGINAL_EXCLUSION_POLICY_UNAVAILABLE") from exc
    if (not isinstance(value,dict) or set(value)!={"schema","decision_ref","excluded_sha256"}
        or value["schema"]!="gace.kb.learning-source-exclusions.v1"
        or not isinstance(value["decision_ref"],str) or not value["decision_ref"].strip()
        or not isinstance(value["excluded_sha256"],list)
        or not 1<=len(value["excluded_sha256"])<=1024
        or not all(isinstance(x,str) and re.fullmatch("[a-f0-9]{64}",x) for x in value["excluded_sha256"])
        or len(set(value["excluded_sha256"]))!=len(value["excluded_sha256"])
        or EXCLUDED_ARCHIVE_SHA not in value["excluded_sha256"]):
        fail("ORIGINAL_EXCLUSION_POLICY_INVALID")
    return frozenset(value["excluded_sha256"])

def safe_jsonl_name(name):
    if not isinstance(name,str) or not name.endswith(".jsonl"):
        fail("ORIGINAL_MANIFEST_MEMBER_NAME")
    p=PurePosixPath(name)
    if p.is_absolute() or p.as_posix()!=name or ".." in p.parts or "\\" in name or ":" in name:
        fail("ORIGINAL_MANIFEST_MEMBER_NAME")
    return p

def _generic_manifest(version, descriptors, members, *, on_record=None):
    """Validate declared source bytes and derive counts; never infer usage rights."""
    if not isinstance(version,str) or not re.fullmatch(r"[0-9]+(?:[.][0-9]+){1,5}",version) or len(version)>40:
        fail("ORIGINAL_MANIFEST_VERSION")
    if not isinstance(descriptors,dict) or not 1<=len(descriptors)<=31 or set(descriptors)!=set(members):
        fail("ORIGINAL_MANIFEST_MEMBER_SET")
    if sum(len(raw) for raw in members.values())>128*1024*1024:
        fail("ORIGINAL_ARCHIVE_LIMIT")
    counts={k:0 for k in ("sft","recovery","preference_pairs","evaluation","sources","holdout")}
    groups=set()
    excluded=excluded_digests()
    for name,d in descriptors.items():
        safe_jsonl_name(name)
        required={"role","source_id","sha256","bytes","count","lineage_sha256"}
        if not isinstance(d,dict) or set(d) not in (required,required|{"evaluation_purpose","evaluation_owner_ref"}):
            fail("ORIGINAL_MANIFEST_DESCRIPTOR")
        if "evaluation_purpose" in d:
            # Source declaration only, not owner authentication, evaluation
            # execution, unseen status or permission to release the labels.
            purpose=d["evaluation_purpose"];owner=d["evaluation_owner_ref"]
            if purpose not in {"evaluation":("DEV",),"holdout":("ADOPTION","FINAL")}.get(d["role"],()) or not isinstance(owner,str) or not ID_RE.fullmatch(owner):
                fail("ORIGINAL_EVALUATION_PURPOSE_INVALID")
        role=d["role"];source_id=d["source_id"];lineage=d["lineage_sha256"]
        if role not in {"training_sft","training_recovery","training_preference","evaluation","sources","holdout"}:
            fail("ORIGINAL_MANIFEST_ROLE")
        if not isinstance(source_id,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}",source_id):
            fail("ORIGINAL_MANIFEST_SOURCE_ID")
        if not isinstance(lineage,list) or len(lineage)>128 or not all(isinstance(x,str) and re.fullmatch("[a-f0-9]{64}",x) for x in lineage):
            fail("ORIGINAL_MANIFEST_LINEAGE")
        raw=members[name]
        if not isinstance(raw,bytes) or len(raw)>32*1024*1024 or type(d["bytes"]) is not int or d["bytes"]!=len(raw) or d["sha256"]!=sha(raw):
            fail("ORIGINAL_MEMBER_HASH")
        lowered=raw.lower()
        if d["sha256"] in excluded or excluded.intersection(lineage) or any(x.encode() in lowered for x in excluded):
            fail("ORIGINAL_SOURCE_EXCLUDED")
        del lowered
        kind=ROLE.get(role,role)
        if type(d["count"]) is not int or d["count"]<1:
            fail("ORIGINAL_SOURCE_COUNT_MISMATCH")
        count=0
        for index,(line,row) in enumerate(rows(raw),1):
            count=index
            normalized=None;prompt_digest=None
            if kind in {"sft","recovery"}:
                if not isinstance(row.get("instruction"),str) or not row["instruction"].strip() or not isinstance(row.get("context"),str) or (not row["context"].strip() and not (row.get("provenance")=="public_teacher_native_reference" and row["context"]=="" and isinstance(row.get("native_source"),dict))):
                    fail("ORIGINAL_MANIFEST_REVIEW_FIELDS")
                normalized=" ".join(row["instruction"].casefold().split())
                prompt_digest=sha(normalized.encode());groups.add(prompt_digest)
            if on_record is not None and kind!="original_text":
                on_record(name,d,index,line,row,normalized,prompt_digest)
        if count!=d["count"]:
            fail("ORIGINAL_SOURCE_COUNT_MISMATCH")
        counts[kind]+=count
    counts["unique_training_scenarios"]=len(groups)
    return {"schema":GENERIC_SCHEMA,"dataset_name":"DebugAI Orchestration Distillation Dataset","version":version,"training_status":"candidate_original_unverified","independent_eval_required":True,"files":descriptors,"counts":counts,"group_basis":"exact_normalized_instruction_only_not_semantic_verification"}

def build_generic(version,descriptors,members):
    manifest=_generic_manifest(version,descriptors,members)
    buf=io.BytesIO()
    with zipfile.ZipFile(buf,"w",compression=zipfile.ZIP_DEFLATED) as z:
        for name,raw in sorted({**members,"dataset_manifest.json":json.dumps(manifest,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()}.items()):
            info=zipfile.ZipInfo(name);info.compress_type=zipfile.ZIP_DEFLATED;z.writestr(info,raw)
    return buf.getvalue()

def inspect(raw,expected_sha,*,on_train_row=None,on_family_prompt=None,on_dev_fingerprints=None,on_source_evidence=None):
    if not raw or len(raw)>32*1024*1024 or sha(raw)!=expected_sha: fail("ORIGINAL_ARCHIVE_HASH")
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        infos=z.infolist();names=[i.filename for i in infos]
        if len(names)!=len(set(names)) or len(names)>32 or sum(i.file_size for i in infos)>128*1024*1024:fail("ORIGINAL_ARCHIVE_LIMIT")
        for i in infos:
            p=PurePosixPath(i.filename)
            if p.is_absolute() or p.as_posix()!=i.filename or ".." in p.parts or "\\" in i.filename or ":" in i.filename or i.is_dir() or stat.S_ISLNK(i.external_attr>>16) or i.flag_bits&1:fail("ORIGINAL_ARCHIVE_UNSAFE")
        manifest_raw=z.read("dataset_manifest.json")
        manifest=parse(manifest_raw)
        if not isinstance(manifest,dict) or manifest.get("schema") not in (SCHEMA,GENERIC_SCHEMA):fail("ORIGINAL_SCHEMA")
        desc=manifest.get("files")
        if not isinstance(desc,dict):fail("ORIGINAL_MANIFEST_DESCRIPTOR")
        if set(names)!=set(desc)|{"dataset_manifest.json"}:fail("ORIGINAL_MEMBER_SET")
        members={n:z.read(n) for n in desc}
        generic=manifest["schema"]==GENERIC_SCHEMA
        records=[];seen=set();splits={};evaluation_groups={}
        pending_train=[];pending_family=[];pending_dev=set();pending_sources=[]
        version=manifest.get("version")
        def add_record(n,d,index,line,row,normalized_prompt=None,prompt_digest=None):
            kind=ROLE.get(d["role"],d["role"])
            if kind=="sources":
                if on_source_evidence is not None:
                    # Keep exact source claims and provenance, not learning labels.
                    fields=("source_id","url","license","repo","version","provenance","verification","access_date")
                    pending_sources.append({"dataset_version":version,"archive_sha256":expected_sha,
                                            "member":n,"line":index,"source_line_sha256":sha(line),
                                            "source_member_sha256":d["sha256"],
                                            "claims":{key:row[key] for key in fields if key in row}})
                return
            split="holdout" if kind=="holdout" else ("eval" if kind=="evaluation" else "train")
            case=row.get("id");prompt=row.get("instruction")
            if not isinstance(case,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,120}",case) or case in seen or not isinstance(prompt,str) or not prompt.strip():fail("ORIGINAL_ID_OR_PROMPT")
            seen.add(case)
            if normalized_prompt is None:
                normalized_prompt=" ".join(prompt.casefold().split())
            p=prompt_digest if prompt_digest is not None else sha(normalized_prompt.encode())
            if p in splits and splits[p]!=split:fail("ORIGINAL_EXACT_SPLIT_LEAK")
            splits[p]=split
            r={"schema_version":SCHEMA_VERSION,"learning_asset_id":f"original-v{version}:{case}","dataset_version":version,"case_id":case,"source_sha256":sha(line),"verification_state":"candidate","split":split,"example_group_id":"prompt:"+p,"rights":{"classification":"internal_only","external_transmission":"unknown","local_learning":"unknown","public_git_export":"denied"},"kb_search_eligible":False,"provenance":{"origin":"owner_original_upload","archive_sha256":expected_sha,"member":n,"line":index,"kind":kind,"prompt_sha256":p}}
            if generic:
                r["provenance"].update(source_id=d["source_id"],source_file_sha256=d["sha256"],lineage_sha256=d["lineage_sha256"])
                if "evaluation_purpose" in d:
                    r["provenance"].update(evaluation_purpose=d["evaluation_purpose"],evaluation_owner_ref=d["evaluation_owner_ref"])
            assert_isolated_storage_allowed(r)
            purpose=evaluation_purpose(r)
            if purpose is not None:
                if p in evaluation_groups and evaluation_groups[p]!=purpose:
                    fail("ORIGINAL_EVALUATION_PURPOSE_LEAK")
                evaluation_groups[p]=purpose
            records.append(r)
            # No callbacks before complete manifest and bundle validation.
            # Only requested view types are retained, never evaluation labels.
            if on_train_row is not None and split=="train":
                pending_train.append((r,line))
            if on_family_prompt is not None and kind in ("sft","recovery","evaluation"):
                pending_family.append((r,normalized_prompt))
            if on_dev_fingerprints is not None and split=="eval":
                pending_dev.update(dev_label_fingerprints(row))
        if generic:
            expected_manifest=_generic_manifest(version,desc,members,on_record=add_record)
            if manifest!=expected_manifest:fail("ORIGINAL_REBUILD_MISMATCH")
        else:
            for n,d in desc.items():
                if len(members[n])!=d["bytes"] or sha(members[n])!=d["sha256"]:fail("ORIGINAL_MEMBER_HASH")
            originals={d["upload"]:members[n] for n,d in desc.items() if n.startswith("original/")}
            expected=_derive_members(originals)
            observed={**members,"dataset_manifest.json":manifest_raw}
            if expected!=observed:fail("ORIGINAL_REBUILD_MISMATCH")
            for n,d in desc.items():
                kind=ROLE.get(d["role"],d["role"])
                if kind=="original_text" or (kind=="sources" and on_source_evidence is None):continue
                for index,(line,row) in enumerate(rows(members[n]),1):
                    add_record(n,d,index,line,row)
        validate_learning_bundle(records,expected_dataset_version=version)
        if on_train_row is not None:
            for record,line in pending_train:on_train_row(record,line)
        if on_family_prompt is not None:
            for record,prompt in pending_family:on_family_prompt(record,prompt)
        if on_dev_fingerprints is not None:
            on_dev_fingerprints(pending_dev)
        if on_source_evidence is not None:
            for evidence in pending_sources:on_source_evidence(evidence)
        return manifest,records
