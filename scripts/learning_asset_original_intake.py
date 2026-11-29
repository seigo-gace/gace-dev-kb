
"""Exact original-source intake for existing embedded learning asset store.
Candidate storage only; source claims are not verified by registration.
"""
import io, json, re, stat, zipfile, hashlib
from pathlib import PurePosixPath
from learning_asset_contract import SCHEMA_VERSION, assert_isolated_storage_allowed, validate_learning_bundle, LearningAssetContractError
SCHEMA = "gace.kb.original-source-intake.v1"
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
def inspect(raw,expected_sha):
    if not raw or len(raw)>32*1024*1024 or sha(raw)!=expected_sha: fail("ORIGINAL_ARCHIVE_HASH")
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        infos=z.infolist();names=[i.filename for i in infos]
        if len(names)!=len(set(names)) or len(names)>32 or sum(i.file_size for i in infos)>128*1024*1024:fail("ORIGINAL_ARCHIVE_LIMIT")
        for i in infos:
            p=PurePosixPath(i.filename)
            if p.is_absolute() or p.as_posix()!=i.filename or ".." in p.parts or "\\" in i.filename or ":" in i.filename or i.is_dir() or stat.S_ISLNK(i.external_attr>>16) or i.flag_bits&1:fail("ORIGINAL_ARCHIVE_UNSAFE")
        manifest_raw=z.read("dataset_manifest.json")
        manifest=parse(manifest_raw)
        if manifest.get("schema")!=SCHEMA:fail("ORIGINAL_SCHEMA")
        desc=manifest["files"]
        if set(names)!=set(desc)|{"dataset_manifest.json"}:fail("ORIGINAL_MEMBER_SET")
        members={n:z.read(n) for n in desc}
        for n,d in desc.items():
            if len(members[n])!=d["bytes"] or sha(members[n])!=d["sha256"]:fail("ORIGINAL_MEMBER_HASH")
        originals={d["upload"]:members[n] for n,d in desc.items() if n.startswith("original/")}
        # Re-derive and compare exact member bytes, including the manifest.
        # No ZIP rebuild or second decompression is needed for verification.
        expected=_derive_members(originals)
        observed={**members,"dataset_manifest.json":manifest_raw}
        if expected!=observed:fail("ORIGINAL_REBUILD_MISMATCH")
        records=[];seen=set();splits={}
        version=manifest["version"]
        for n,d in desc.items():
            kind=ROLE[d["role"]]
            if kind in {"sources","original_text"}:continue
            split="eval" if kind=="evaluation" else "train"
            for index,(line,row) in enumerate(rows(members[n]),1):
                case=row.get("id");prompt=row.get("instruction")
                if not isinstance(case,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,120}",case) or case in seen or not isinstance(prompt,str) or not prompt.strip():fail("ORIGINAL_ID_OR_PROMPT")
                seen.add(case);p=sha(" ".join(prompt.casefold().split()).encode())
                if p in splits and splits[p]!=split:fail("ORIGINAL_EXACT_SPLIT_LEAK")
                splits[p]=split
                r={"schema_version":SCHEMA_VERSION,"learning_asset_id":f"original-v{version}:{case}","dataset_version":version,"case_id":case,"source_sha256":sha(line),"verification_state":"candidate","split":split,"example_group_id":"prompt:"+p,"rights":{"classification":"internal_only","external_transmission":"unknown","local_learning":"unknown","public_git_export":"denied"},"kb_search_eligible":False,"provenance":{"origin":"owner_original_upload","archive_sha256":expected_sha,"member":n,"line":index,"kind":kind,"prompt_sha256":p}}
                assert_isolated_storage_allowed(r);records.append(r)
        validate_learning_bundle(records,expected_dataset_version=version)
        return manifest,records
