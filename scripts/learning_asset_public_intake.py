"""Prepare original public-dataset candidates for the existing v2 intake.

No dataset downloads, teacher calls, rights grants or model updates. The
original file stays untouched; every projected row points to its exact source.
"""
import argparse
import hashlib
import json
import re
import tempfile
from itertools import islice
from functools import lru_cache
from array import array
import os
from pathlib import Path
from learning_asset_original_intake import GENERIC_SCHEMA, parse, sha
from learning_asset_contract import LearningAssetContractError

MAX_BATCH_BYTES = 16 * 1024 * 1024

SOURCES = {
    "toolace": ("Team-ACE/ToolACE", "apache-2.0", "G1/G5/G7", "C6"),
    "owl-sft": ("camel-ai/OWL-SFT", "apache-2.0", "G1/G3/G5/G6/G7", "C6"),
    "context-compaction": ("davanstrien/context-compaction-poc", "mit", "G1/G5/G6/G7", "C6"),
    "opencoder-stage2": ("OpenCoder-LLM/opc-sft-stage2", "mit", "G3", "C1/C2/C3"),
}
def fail(code):
    raise LearningAssetContractError(code)

def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")

def file_sha(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()

def text_field(value):
    if not isinstance(value, str) or not value.strip():
        fail("PUBLIC_INTAKE_ROW_INVALID")
    return value

def read_rows(path, *, start=0):
    suffix = path.suffix.lower()
    if suffix == ".parquet":
        try:
            import pyarrow.parquet as parquet
        except ImportError as exc:
            raise LearningAssetContractError("PUBLIC_INTAKE_PARQUET_READER_MISSING") from exc
        with parquet.ParquetFile(path) as reader:
            # Skip complete row groups by their original row counts. Only
            # decode the first partial group and later groups; identity uses
            # the absolute source row index, not the decoded row count.
            remaining = start
            first_group = 0
            while first_group < reader.num_row_groups:
                count = reader.metadata.row_group(first_group).num_rows
                if remaining < count:
                    break
                remaining -= count
                first_group += 1
            if first_group == reader.num_row_groups:
                return
            groups = list(range(first_group, reader.num_row_groups))
            rows = (row for batch in reader.iter_batches(batch_size=128, row_groups=groups)
                    for row in batch.to_pylist())
            yield from islice(rows, remaining, None)
    elif suffix == ".json":
        # The original ToolACE JSON array is about 37 MB. Larger sources
        # must use a bounded streaming reader rather than an unbounded load.
        if path.stat().st_size > 64 * 1024 * 1024:
            fail("PUBLIC_INTAKE_JSON_ARRAY_LIMIT")
        value = parse(path.read_bytes())
        if not isinstance(value, list):
            fail("PUBLIC_INTAKE_JSON_ARRAY_REQUIRED")
        yield from islice(value, start, None)
    elif suffix == ".jsonl":
        with path.open("rb") as stream:
            for index, line in enumerate(stream):
                if not line.strip():
                    fail("PUBLIC_INTAKE_ROW_INVALID")
                row = parse(line)
                if index >= start:
                    yield row
    else:
        fail("PUBLIC_INTAKE_FORMAT_UNSUPPORTED")

def project(dataset, row, *, source_sha, revision, source_file, row_index):
    if dataset not in SOURCES or not isinstance(row, dict):
        fail("PUBLIC_INTAKE_ROW_INVALID")
    repo, license_id, qwen, coder = SOURCES[dataset]
    url = f"https://huggingface.co/datasets/{repo}/tree/{revision}"
    if dataset == "opencoder-stage2":
        # OpenCoder educational_instruct is a code exercise with an independent
        # reference program and tests. Keep all answers/tests out of the teacher
        # input view; their presence does not certify them as executable or correct.
        instruction=text_field(row.get("instruction"))
        output=text_field(row.get("output"))
        code=text_field(row.get("code"))
        entry_point=text_field(row.get("entry_point"))
        tests=row.get("testcase")
        # The pinned educational source contains blank string entries among
        # real tests. Preserve its exact list; only reject missing/all-blank
        # tests or non-string entries. Candidate status does not certify tests.
        if (not isinstance(tests,list) or not tests
                or any(not isinstance(x,str) for x in tests)
                or not any(x.strip() for x in tests)):
            fail("PUBLIC_INTAKE_ROW_INVALID")
        context="Solve the supplied programming exercise. Provide a complete implementation and explain its verification conditions."
        reference={"output":output,"code":code,"entry_point":entry_point,"testcase":tests}
        family=sha(encoded([" ".join(instruction.casefold().split())]))
    elif dataset == "context-compaction":
        instruction = "Select relevant lines verbatim for this task: " + text_field(row.get("query"))
        context = text_field(row.get("code_context"))
        labels = row.get("line_labels")
        if not isinstance(labels, list) or not labels or any(x not in ("KEEP", "DROP") for x in labels):
            fail("PUBLIC_INTAKE_ROW_INVALID")
        reference = {"line_labels": labels, "compacted_context": text_field(row.get("compacted_context"))}
        family = sha(encoded([row["query"], row["code_context"]]))
    else:
        conversation = row.get("conversations")
        if not isinstance(conversation, list) or not conversation:
            fail("PUBLIC_INTAKE_ROW_INVALID")
        role, content = ("from", "value") if dataset == "toolace" else ("role", "content")
        if any(not isinstance(m, dict) or m.get(role) not in ("system", "user", "assistant", "tool")
               or not isinstance(m.get(content), str) for m in conversation):
            fail("PUBLIC_INTAKE_ROW_INVALID")
        user_index = next((i for i, m in enumerate(conversation) if m[role] == "user"), None)
        if user_index is None or any(m[role] != "system" for m in conversation[:user_index]):
            fail("PUBLIC_INTAKE_ROW_INVALID")
        if not any(m[role] == "assistant" for m in conversation[user_index + 1:]):
            fail("PUBLIC_INTAKE_ROW_INVALID")
        instruction = text_field(conversation[user_index][content])
        system = [m[content] for m in conversation[:user_index]]
        if dataset == "toolace":
            system.insert(0, text_field(row.get("system")))
            family = sha(encoded([row["system"], instruction]))
        else:
            family = text_field(row.get("task_id"))
            system.append(text_field(row.get("question")))
        context = "\n\n".join(system) or "Conversation planning task."
        # Later assistant/user/tool turns are not projected into teacher input.
        # They are preserved for local comparison, not accepted as a new label.
        reference = conversation[user_index + 1:]
    identity = sha(encoded([repo, revision, source_sha, source_file, row_index]))
    return {"id": dataset + "-" + identity,
            "instruction": instruction, "context": context,
            "reference_solution": reference,
            "source_urls": [url], "license": license_id,
            "provenance": "public_original_projection",
            "verification_status": "candidate_original_unverified",
            "source_locator": {"repo": repo, "revision": revision,
                               "file": source_file, "file_sha256": source_sha,
                               "row_index": row_index, "family_hint": family,
                               "source_row_sha256": sha(encoded(row)), "split": "train"},
            "curriculum_hint": {"qwen35": qwen, "coder": coder}}

# Native teacher originals: read the existing files, never create a second
# dataset, replace text, or infer teacher identity from a repository name.
NATIVE_TEACHER_SOURCES = {
    "Banaxi-Tech/Deepseek-V4-Reasoning-Code-2500": (
        "4fe95cc9ffb21c820d22f162f94c232d57e48a62", "train.csv"),
    "Jackrong/DeepSeek-V4-Distill-8000x": (
        "25f6ba88065a5add3c34a36b2eb43f55ff709b6f", "data/train.jsonl"),
    "biscet/CodeThinker-DeepSeek-Agentic": (
        "4ee67ef1dae0bd32de0eb3d7a15c1cdacd345783", "jsonl/sft/train.jsonl.gz"),
}


def native_teacher_payload(repo, row):
    """Return the original training fields, without any content transformation."""
    if not isinstance(row, dict):
        fail("PUBLIC_TEACHER_ROW_INVALID")
    if repo == "Banaxi-Tech/Deepseek-V4-Reasoning-Code-2500":
        return {"messages": [{"role": "user", "content": text_field(row.get("user"))},
                             {"role": "assistant", "content": text_field(row.get("assistant"))}],
                "teacher_model": text_field(row.get("model"))}
    if repo == "Jackrong/DeepSeek-V4-Distill-8000x":
        user, answer = text_field(row.get("input")), text_field(row.get("output"))
        conversations = row.get("conversations")
        # The redundant representations must agree; never choose a shorter
        # answer or silently omit turns from a conflicting original.
        if conversations not in ([{"from": "user", "value": user}, {"from": "assistant", "value": answer}],
                                 [{"from": "human", "value": user}, {"from": "gpt", "value": answer}]):
            fail("PUBLIC_TEACHER_PAIR_REPRESENTATION_CONFLICT")
        meta = row.get("meta")
        if not isinstance(meta, dict):
            fail("PUBLIC_TEACHER_ROW_INVALID")
        return {"messages": [{"role": "user", "content": user},
                             {"role": "assistant", "content": answer}],
                "teacher_model": text_field(meta.get("teacher_model"))}
    if repo == "biscet/CodeThinker-DeepSeek-Agentic":
        prompt, completion = row.get("prompt"), row.get("completion")
        if row.get("split") != "train" or not isinstance(prompt, list) or not prompt or not isinstance(completion, list) or not completion:
            fail("PUBLIC_TEACHER_ROW_INVALID")
        if any(not isinstance(m, dict) or not isinstance(m.get("role"), str)
               for m in prompt + completion):
            fail("PUBLIC_TEACHER_ROW_INVALID")
        # Do not flatten reasoning_content, tool_calls, names or tool IDs.
        return {"prompt": prompt, "completion": completion,
                "teacher_model": text_field(row.get("teacher_model"))}
    fail("PUBLIC_TEACHER_SOURCE_UNSUPPORTED")


def read_native_teacher_pairs(source, *, repo, revision, source_file, expected_sha, start=0, limit=100, indices=None):
    """Read an exact range directly from a completed, previously located original.

    The caller supplies the verified source digest and existing owner selection.
    Returned records are source data, NOT rights, independent verification or
    an authorized formal training batch. No files are created or modified.
    """
    import csv
    import gzip
    if NATIVE_TEACHER_SOURCES.get(repo) != (revision, source_file):
        fail("PUBLIC_TEACHER_SOURCE_INVALID")
    if type(start) is not int or start < 0 or type(limit) is not int or not 1 <= limit <= 1000:
        fail("PUBLIC_INTAKE_RANGE_INVALID")
    if indices is not None and (not isinstance(indices, (tuple, list)) or not 1 <= len(indices) <= 1000 or any(type(i) is not int or i < 0 for i in indices) or len(set(indices)) != len(indices)):
        fail("PUBLIC_INTAKE_RANGE_INVALID")
    if not isinstance(expected_sha, str) or not re.fullmatch("[a-f0-9]{64}", expected_sha):
        fail("PUBLIC_INTAKE_SOURCE_HASH_INVALID")
    source = Path(source)
    if source.is_symlink() or not source.is_file() or source.name != Path(source_file).name:
        fail("PUBLIC_TEACHER_SOURCE_INVALID")
    before = source.stat()
    indexed = source_file.endswith(".jsonl")
    # The existing verified offset-cache mechanism also serves the already
    # downloaded uncompressed teacher-answer JSONL and logical CSV records.
    # GZIP retains its original parser/integrity check; no copy is created.
    csv_indexed = source_file.endswith(".csv")
    if not indexed and not csv_indexed and file_sha(source) != expected_sha:
        fail("PUBLIC_INTAKE_SOURCE_HASH_MISMATCH")
    wanted = set(indices) if indices is not None else None
    def selected(rows):
        if wanted is None:
            return list(enumerate(islice(rows, start, start + limit), start))
        return [(i, row) for i, row in enumerate(islice(rows, max(wanted)+1)) if i in wanted]
    if csv_indexed:
        csv.field_size_limit(max(csv.field_size_limit(), 16 * 1024 * 1024))
        identity=source_identity(before)
        with source.open("r", encoding="utf-8-sig", newline="") as stream:
            fd_identity=source_identity(os.fstat(stream.fileno()))
            if source_identity(source.stat())!=identity:fail("PUBLIC_INTAKE_SOURCE_CHANGED")
            headers,offsets=native_csv_offsets(source,identity,fd_identity,expected_sha)
            positions=range(start,min(start+limit,len(offsets))) if wanted is None else sorted(i for i in wanted if i<len(offsets))
            rows=[]
            for i in positions:
                stream.seek(offsets[i])
                reader=csv.DictReader(iter(stream.readline,""),fieldnames=headers)
                try:row=next(reader)
                except StopIteration:fail("PUBLIC_INTAKE_SOURCE_CHANGED")
                rows.append((i,row))
            if source_identity(os.fstat(stream.fileno()))!=fd_identity or source_identity(source.stat())!=identity:
                fail("PUBLIC_INTAKE_SOURCE_CHANGED")
    elif indexed:
        identity=source_identity(before)
        with source.open("rb") as stream:
            fd_identity=source_identity(os.fstat(stream.fileno()))
            if source_identity(source.stat())!=identity:fail("PUBLIC_INTAKE_SOURCE_CHANGED")
            offsets=sargedev_offsets(source,identity,fd_identity,expected_sha,None,"PUBLIC_INTAKE")
            positions=range(start,min(start+limit,len(offsets))) if wanted is None else sorted(i for i in wanted if i<len(offsets))
            rows=[]
            for i in positions:
                stream.seek(offsets[i]);rows.append((i,parse(stream.readline())))
            if source_identity(os.fstat(stream.fileno()))!=fd_identity or source_identity(source.stat())!=identity:
                fail("PUBLIC_INTAKE_SOURCE_CHANGED")
    else:
        opener = gzip.open if source_file.endswith(".gz") else open
        with opener(source, "rb") as stream:
            rows = [(i, parse(line)) for i, line in selected(stream)]
    after = source.stat()
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
        fail("PUBLIC_INTAKE_SOURCE_CHANGED")
    result = []
    for index, row in rows:
        payload = native_teacher_payload(repo, row)
        result.append({"source_locator": {"repo": repo, "revision": revision,
                       "file": source_file, "file_sha256": expected_sha,
                       "row_index": index, "source_row_sha256": sha(encoded(row)),
                       "split": "train"}, "original": row, "payload": payload})
    return result


NATIVE_PAIR_PROVENANCE = "public_teacher_native_reference"
NATIVE_PAIR_LICENSES = {
    "Banaxi-Tech/Deepseek-V4-Reasoning-Code-2500": "apache-2.0",
    "Jackrong/DeepSeek-V4-Distill-8000x": "mit",
}


def native_source_path(root, relative_path):
    base = (Path(root).parent / "deep-qwen-public-datasets").resolve(strict=True)
    if not isinstance(relative_path, str) or "\\" in relative_path:
        fail("PUBLIC_TEACHER_SOURCE_INVALID")
    rel = Path(relative_path)
    if rel.is_absolute() or rel.as_posix() != relative_path or ".." in rel.parts or not rel.parts:
        fail("PUBLIC_TEACHER_SOURCE_INVALID")
    source = base / rel
    if source.resolve(strict=True) != source or not source.is_file():
        fail("PUBLIC_TEACHER_SOURCE_INVALID")
    return source


DIRECT_NATIVE_LICENSES={**NATIVE_PAIR_LICENSES,"biscet/CodeThinker-DeepSeek-Agentic":"apache-2.0"}


DECIDER_REVISION="b44b4c9880a67291206499b86aac89004850134a"
DECIDER_BLOBS={
    "teacher_data/commands.jsonl":("4f9ce7b52dab8fac7356242939bbbe444f8fa2af",4301135),
    "teacher_data/custom_questions.jsonl":("dd9a1ce793aad51e53cda14a76ba34de2e15fd1a",8137576),
    "teacher_data/routing_messages.jsonl":("e1287a810c9d374c37c8ff4c90feb0c5cd5b8e14",5057464),
    "teacher_data/routing_terse.jsonl":("9a6e11da8d31d55a5e97054d17d14b7438797c37",3578521),
    "teacher_data/situations.jsonl":("e914be3b8181f88a5f9b5be819204cdf53bcd177",1492316),
}


# SargeDev/jev-distill-corpus-v3 (Apache-2.0), publisher-pinned original train split.
# https://huggingface.co/datasets/SargeDev/jev-distill-corpus-v3
SARGEDEV_REPO="SargeDev/jev-distill-corpus-v3"
SARGEDEV_REVISION="75111a13a8455032f0435050bfc7e0c9026ecfe8"
SARGEDEV_TRAIN_SHA256="71e3ac5080e7da7d80d0dc867e3b4ac0307e1c3eb2c0843d578417f8510af9d6"
SARGEDEV_ROWS=655806
SARGEDEV_TEACHERS={"yuri_v3":"Jev/1.13","yuri_v1":"SargeDev/yuri_v1-32B-unspecified",
                   "openjev_v2":"ZefanCai/Open-Jev-v2-unspecified"}

def sargedev_messages(original):
    if (not isinstance(original,dict) or not {"id","kind","options","target","state","question","domain","family","source"}<=set(original)
            or original["source"] not in SARGEDEV_TEACHERS):
        fail("PUBLIC_SARGEDEV_ORIGINAL_INVALID")
    prompt={k:original[k] for k in ("kind","state","question","options")}
    return [{"role":"user","content":encoded(prompt).decode("utf-8")},
            {"role":"assistant","content":encoded({"target":original["target"]}).decode("utf-8")}]


def source_identity(st):
    return st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns


@lru_cache(maxsize=2)
def native_csv_offsets(path,path_identity,descriptor_identity,expected):
    """Verified logical CSV offsets, preserving quoted multiline records."""
    import csv
    h=hashlib.sha256()
    with path.open("rb") as raw:
        if source_identity(os.fstat(raw.fileno()))!=descriptor_identity or source_identity(path.stat())!=path_identity:
            fail("PUBLIC_INTAKE_SOURCE_CHANGED")
        for block in iter(lambda:raw.read(1024*1024),b""):h.update(block)
        if h.hexdigest()!=expected:fail("PUBLIC_INTAKE_SOURCE_HASH_MISMATCH")
        if source_identity(os.fstat(raw.fileno()))!=descriptor_identity or source_identity(path.stat())!=path_identity:
            fail("PUBLIC_INTAKE_SOURCE_CHANGED")
    offsets=[]
    with path.open("r",encoding="utf-8-sig",newline="") as stream:
        if source_identity(os.fstat(stream.fileno()))!=descriptor_identity or source_identity(path.stat())!=path_identity:
            fail("PUBLIC_INTAKE_SOURCE_CHANGED")
        reader=csv.DictReader(iter(stream.readline,""))
        headers=tuple(reader.fieldnames or ())
        while True:
            offset=stream.tell()
            try:next(reader)
            except StopIteration:break
            offsets.append(offset)
        if source_identity(os.fstat(stream.fileno()))!=descriptor_identity or source_identity(path.stat())!=path_identity:
            fail("PUBLIC_INTAKE_SOURCE_CHANGED")
    return headers,tuple(offsets)


@lru_cache(maxsize=2)
def sargedev_offsets(path,path_identity,descriptor_identity,expected,expected_rows,source_label="PUBLIC_SARGEDEV"):
    # One integrity-checked in-memory row-offset index per unchanged source.
    # No new file, copy, preprocessing, or full-corpus scan per batch.
    offsets=array("Q")
    h=hashlib.sha256()
    with path.open("rb") as stream:
        if (source_identity(os.fstat(stream.fileno()))!=descriptor_identity
                or source_identity(path.stat())!=path_identity):fail(source_label+"_SOURCE_CHANGED")
        while True:
            offset=stream.tell()
            line=stream.readline()
            if not line:break
            offsets.append(offset);h.update(line)
        if (source_identity(os.fstat(stream.fileno()))!=descriptor_identity or source_identity(path.stat())!=path_identity
                or (expected_rows is not None and len(offsets)!=expected_rows) or h.hexdigest()!=expected):
            fail(source_label+"_SOURCE_HASH_MISMATCH")
    return offsets


def iter_sargedev_decision_pages(root,source,*,dataset_version,target_model,page_rows):
    """Read one pinned range continuously; pages are transport units, not jobs.

    A single original descriptor and cached verified offset index are held for
    the full range. Each page preserves source order and exact row identities.
    """
    start,count=source["row_start"],source["row_count"]
    if (source["repo"]!=SARGEDEV_REPO or source["revision"]!=SARGEDEV_REVISION
            or source["file"]!="train.jsonl" or source["file_sha256"]!=SARGEDEV_TRAIN_SHA256
            or target_model!="Qwen/Qwen3.5-4B" or not dataset_version.startswith("direct-native-decision-")
            or type(start) is not int or type(count) is not int or start<0 or count<1
            or type(page_rows) is not int or page_rows<1 or start+count>SARGEDEV_ROWS):
        fail("PUBLIC_SARGEDEV_SOURCE_INVALID")
    path=native_source_path(root,"public-decision-teacher/"+SARGEDEV_REPO+"/"+SARGEDEV_REVISION+"/train.jsonl")
    # Compare like native stat observations rather than Windows path IDs
    # against descriptor IDs; keep both bound to the verified source cache.
    path_identity=source_identity(path.stat())
    rows=[]
    with path.open("rb") as stream:
        descriptor_identity=source_identity(os.fstat(stream.fileno()))
        def unchanged():
            if source_identity(os.fstat(stream.fileno()))!=descriptor_identity or source_identity(path.stat())!=path_identity:
                fail("PUBLIC_SARGEDEV_SOURCE_CHANGED")
        unchanged()
        offsets=sargedev_offsets(path,path_identity,descriptor_identity,SARGEDEV_TRAIN_SHA256,SARGEDEV_ROWS)
        stream.seek(offsets[start])
        for index in range(start,start+count):
            if not rows:unchanged()
            original=parse(stream.readline())
            messages=sargedev_messages(original)
            locator={"repo":source["repo"],"revision":source["revision"],"file":source["file"],
                     "file_sha256":source["file_sha256"],"row_index":index,"source_row_sha256":sha(encoded(original)),"split":"train"}
            rows.append({"schema":"gace.direct-public-decision/v1","dataset_version":dataset_version,
                         "student_model":target_model,"teacher_model":SARGEDEV_TEACHERS[original["source"]],
                         "source_locator":locator,"original":original,"messages":messages})
            if len(rows)==page_rows:
                unchanged()
                yield rows
                rows=[]
        if rows:
            unchanged()
            yield rows
        unchanged()


def read_sargedev_decision_range(root,source,*,dataset_version,target_model):
    count=source["row_count"]
    if type(count) is not int or not 1<=count<=1000:
        fail("PUBLIC_SARGEDEV_SOURCE_INVALID")
    return [row for page in iter_sargedev_decision_pages(root,source,dataset_version=dataset_version,
                    target_model=target_model,page_rows=count) for row in page]


def public_decider_messages(original):
    """Ephemeral prompt/label binding; no rewritten source file or registration.
    The decision-only optimizer projects the typed original, not these strings.
    """
    if "questions" in original:
        questions=[];labels=[]
        for q in original["questions"]:
            questions.append({k:v for k,v in q.items() if k in ("type","instructions","criteria","options")})
            labels.append({k:v for k,v in q.items() if k in ("answer","teacher_ok","teacher_p")})
        prompt={"state":original["state"],"questions":questions}
    else:
        prompt={k:original[k] for k in ("situation","question","options")}
        labels={"answer":original["answer"]}
    return [{"role":"user","content":encoded(prompt).decode("utf-8")},
            {"role":"assistant","content":encoded(labels).decode("utf-8")}]


def read_direct_public_decision_range(root,source,*,dataset_version,target_model):
    if (source["repo"]!="Mapika/decider" or source["revision"]!=DECIDER_REVISION
            or source["file"] not in DECIDER_BLOBS or target_model!="Qwen/Qwen3.5-4B"
            or not dataset_version.startswith("direct-native-decision-")
            or type(source["row_start"]) is not int or source["row_start"]<0
            or type(source["row_count"]) is not int or not 1<=source["row_count"]<=1000):
        fail("PUBLIC_DECIDER_SOURCE_INVALID")
    path=native_source_path(root,"public-decision-teacher/Mapika/decider/"+DECIDER_REVISION+"/"+source["file"])
    expected,size=DECIDER_BLOBS[source["file"]]
    before=path.stat()
    raw=path.read_bytes()
    if len(raw)!=size or hashlib.sha1(("blob "+str(size)+"\0").encode()+raw).hexdigest()!=expected or hashlib.sha256(raw).hexdigest()!=source["file_sha256"]:
        fail("PUBLIC_DECIDER_SOURCE_HASH_MISMATCH")
    start=source["row_start"];count=source["row_count"];result=[]
    for index,line in enumerate(islice(raw.splitlines(),start,start+count),start):
        original=parse(line)
        if not isinstance(original,dict):fail("PUBLIC_DECIDER_ORIGINAL_INVALID")
        locator={"repo":source["repo"],"revision":source["revision"],"file":source["file"],
                 "file_sha256":source["file_sha256"],"row_index":index,
                 "source_row_sha256":sha(encoded(original)),"split":"train"}
        result.append({"schema":"gace.direct-public-decision/v1","dataset_version":dataset_version,
              "student_model":target_model,"source_locator":locator,"teacher_model":"Qwen/Qwen3.5-27B",
              "original":original,"messages":public_decider_messages(original)})
    after=path.stat()
    if len(result)!=count or (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns):
        fail("PUBLIC_DECIDER_SOURCE_CHANGED_OR_INCOMPLETE")
    return result


def read_direct_native_training_range(root,source_range,*,dataset_version,target_model):
    """Read the original files into memory for the existing trainer.
    No KB database, candidate registration, derived file or teacher API.
    """
    fields={"repo","revision","file","file_sha256","row_start","row_count"}
    if (not isinstance(source_range,dict) or set(source_range)!=fields
            or not isinstance(dataset_version,str) or not dataset_version.startswith("direct-native-")
            or target_model not in ("Qwen/Qwen3.5-4B","Qwen/Qwen2.5-Coder-7B-Instruct")):
        fail("PUBLIC_DIRECT_NATIVE_RANGE_INVALID")
    repo=source_range["repo"]
    if repo==SARGEDEV_REPO:
        return read_sargedev_decision_range(root,source_range,dataset_version=dataset_version,target_model=target_model)
    if repo=="Mapika/decider":
        return read_direct_public_decision_range(root,source_range,dataset_version=dataset_version,target_model=target_model)
    if repo not in DIRECT_NATIVE_LICENSES or NATIVE_TEACHER_SOURCES.get(repo)!=(source_range["revision"],source_range["file"]):
        fail("PUBLIC_TEACHER_PAIR_ENCODER_UNAVAILABLE")
    relative="DeepSeek-teacher/train/"+repo+"/"+source_range["revision"]+"/"+source_range["file"]
    path=native_source_path(root,relative)
    records=read_native_teacher_pairs(path,repo=repo,revision=source_range["revision"],
         source_file=source_range["file"],expected_sha=source_range["file_sha256"],
         start=source_range["row_start"],limit=source_range["row_count"])
    if len(records)!=source_range["row_count"]:
        fail("PUBLIC_DIRECT_NATIVE_RANGE_INCOMPLETE")
    result=[]
    for record in records:
        payload=record["payload"]
        body={"dataset_version":dataset_version,"student_model":target_model,
              "source_locator":record["source_locator"],"teacher_model":payload["teacher_model"]}
        if "messages" in payload:
            body.update(schema="gace.direct-native-teacher-pair/v1",messages=payload["messages"])
        else:
            body.update(schema="gace.direct-native-teacher-trajectory/v1",
                        messages=payload["prompt"]+payload["completion"],completion_start=len(payload["prompt"]))
        result.append(body)
    return result


def register_native_teacher_range(root, source, *, repo, revision, source_file, expected_sha, start=0, limit=100):
    """Register only original locators and the existing family index in KB.

    No derived teacher-answer file or archive is created. The existing KB
    archive contains candidate metadata and the exact original question used
    for its existing prompt index; the answer is read directly at supply time.
    """
    from learning_asset_original_intake import build_generic
    from learning_asset_store import _register_raw
    if repo not in NATIVE_PAIR_LICENSES:
        fail("PUBLIC_TEACHER_PAIR_ENCODER_UNAVAILABLE")
    base = (Path(root).parent / "deep-qwen-public-datasets").resolve(strict=True)
    source = Path(source)
    if source.is_symlink() or not source.is_file():
        fail("PUBLIC_TEACHER_SOURCE_INVALID")
    # Windows may expose the same directory by its 8.3 short name. Resolve
    # both sides before checking containment; retain the exact real file.
    source = source.resolve(strict=True)
    if not source.is_relative_to(base):
        fail("PUBLIC_TEACHER_SOURCE_INVALID")
    relative_path = source.relative_to(base).as_posix()
    if native_source_path(root, relative_path) != source:
        fail("PUBLIC_TEACHER_SOURCE_INVALID")
    records = read_native_teacher_pairs(source, repo=repo, revision=revision,
        source_file=source_file, expected_sha=expected_sha, start=start, limit=limit)
    if not records:
        fail("PUBLIC_INTAKE_EMPTY_RANGE")
    url = f"https://huggingface.co/datasets/{repo}/tree/{revision}"
    license_id = NATIVE_PAIR_LICENSES[repo]
    rows = []
    for rec in records:
        locator = rec["source_locator"]
        payload = rec["payload"]
        if not re.search(r"(?:^|[/._-])deepseek(?:$|[/._-])", payload["teacher_model"], re.I):
            fail("PUBLIC_TEACHER_MODEL_NOT_DECLARED")
        rows.append({"id": "native-" + sha(encoded(locator)),
                     "instruction": payload["messages"][0]["content"], "context": "",
                     "source_urls": [url], "license": license_id, "provenance": NATIVE_PAIR_PROVENANCE,
                     "verification_status": "candidate_original_unverified", "native_source": locator,
                     "native_relative_path": relative_path, "teacher_model": payload["teacher_model"]})
    raw = b"".join(encoded(row) + b"\n" for row in rows)
    source_id = "public-native-" + sha(repo.encode())[:24]
    evidence = encoded({"source_id": source_id, "url": url, "license": license_id, "repo": repo,
                        "version": revision, "provenance": "public_dataset_card_claim",
                        "verification": "source_claim_not_rights_grant"}) + b"\n"
    members = {"train.jsonl": raw, "sources.jsonl": evidence}
    descriptors = {name: {"role": "training_sft" if name=="train.jsonl" else "sources",
                         "source_id": source_id, "sha256": sha(data), "bytes": len(data),
                         "count": len(rows) if name=="train.jsonl" else 1,
                         "lineage_sha256": [expected_sha]} for name,data in members.items()}
    version = "1.20261203." + str(int(sha(raw)[:24],16))
    archive = build_generic(version, descriptors, members)
    receipt = _register_raw(root, archive, sha(archive))
    return {"receipt": receipt, "asset_ids": [f"original-v{version}:{row['id']}" for row in rows],
            "next_index": start+len(rows), "candidate_only": True}


def read_native_registered_pairs(root, stored_rows):
    """Read selected native originals once per source; verify the exact row."""
    from collections import defaultdict
    groups = defaultdict(list)
    for aid, row in stored_rows.items():
        if row.get("provenance") != NATIVE_PAIR_PROVENANCE:
            continue
        loc = row["native_source"]
        key = (row["native_relative_path"], loc["repo"], loc["revision"], loc["file"], loc["file_sha256"])
        groups[key].append((aid, row))
    result = {}
    for (relative, repo, rev, file, digest), items in groups.items():
        wanted = sorted({row["native_source"]["row_index"] for _,row in items})
        records = read_native_teacher_pairs(native_source_path(root,relative), repo=repo, revision=rev,
                                             source_file=file, expected_sha=digest, indices=wanted)
        indexed = {r["source_locator"]["row_index"]: r for r in records}
        for aid, row in items:
            loc = row["native_source"]
            found = indexed.get(loc["row_index"])
            if (found is None or found["source_locator"] != loc or
                found["payload"].get("teacher_model") != row["teacher_model"] or
                found["payload"].get("messages",[{}])[0] != {"role":"user","content":row["instruction"]}):
                fail("PUBLIC_TEACHER_ORIGINAL_BINDING")
            result[aid] = found
    return result


def original_train_file(dataset, name):
    # All three original providers declare a single train split. Bind the
    # source-repository path rather than relabeling an arbitrary local file.
    # Only the confirmed educational config is connected here. Other configs
    # and evaluation-derived material must retain their own schema and split.
    if dataset == "opencoder-stage2" and isinstance(name,str) and re.fullmatch(r"educational_instruct/train-\d{5}-of-\d{5}\.parquet",name):
        return name
    if dataset == "toolace" and name == "data.json":
        return name
    if dataset in ("owl-sft", "context-compaction") and isinstance(name, str) and re.fullmatch(r"data/train-\d{5}-of-\d{5}\.parquet", name):
        return name
    fail("PUBLIC_INTAKE_SOURCE_TRAIN_PATH_INVALID")

def prepare(source, out, *, dataset, revision, expected_sha, source_file=None, start=0, limit=100):
    """Create an immutable, bounded v2 manifest; registration stays with KB."""
    if dataset not in SOURCES or not isinstance(revision, str) or not re.fullmatch("[a-f0-9]{40}", revision):
        fail("PUBLIC_INTAKE_SOURCE_REVISION_INVALID")
    if not isinstance(expected_sha, str) or not re.fullmatch("[a-f0-9]{64}", expected_sha):
        fail("PUBLIC_INTAKE_SOURCE_HASH_INVALID")
    if type(start) is not int or start < 0 or type(limit) is not int or not 1 <= limit <= 1000:
        fail("PUBLIC_INTAKE_RANGE_INVALID")
    source, out = Path(source), Path(out)
    source_file = original_train_file(dataset, source_file if source_file is not None else ("data/" + source.name if source.suffix.lower() == ".parquet" else source.name))
    if source.suffix.lower() != Path(source_file).suffix.lower():
        fail("PUBLIC_INTAKE_SOURCE_FORMAT_MISMATCH")
    if source.is_symlink() or not source.is_file() or source.stat().st_size == 0 or file_sha(source) != expected_sha:
        fail("PUBLIC_INTAKE_SOURCE_HASH_MISMATCH")
    rows = []
    size = 0
    for index, row in enumerate(islice(read_rows(source, start=start), limit), start):
        line = encoded(project(dataset, row, source_sha=expected_sha, revision=revision,
                               source_file=source_file, row_index=index)) + b"\n"
        if size + len(line) > MAX_BATCH_BYTES:
            if not rows:
                fail("PUBLIC_INTAKE_BATCH_LIMIT")
            # Keep the valid prefix; next_index resumes at the unconsumed row.
            # Never skip an oversized row, change its identity or grant rights.
            break
        rows.append(line)
        size += len(line)
    if not rows:
        fail("PUBLIC_INTAKE_EMPTY_RANGE")
    if file_sha(source) != expected_sha:
        fail("PUBLIC_INTAKE_SOURCE_CHANGED")
    repo, license_id, _, _ = SOURCES[dataset]
    url = f"https://huggingface.co/datasets/{repo}/tree/{revision}"
    source_id = "public-" + dataset
    origin = encoded({"source_id": source_id, "url": url, "license": license_id,
                      "repo": repo, "version": revision,
                      "provenance": "public_dataset_card_claim",
                      "verification": "source_claim_not_rights_grant"}) + b"\n"
    members = {"train.jsonl": (b"".join(rows), "training_sft", len(rows)),
               "sources.jsonl": (origin, "sources", 1)}
    version_seed = sha(encoded([dataset, revision, expected_sha, source_file, start, len(rows)]))
    version = "1.20261202." + str(int(version_seed[:24], 16))
    descriptors = {name: {"role": role, "source_id": source_id, "sha256": sha(raw),
                          "bytes": len(raw), "count": count, "lineage_sha256": [expected_sha]}
                   for name, (raw, role, count) in members.items()}
    manifest = encoded({"schema": GENERIC_SCHEMA, "version": version, "files": descriptors})
    # A repeat may reuse only identical files. Never silently replace a partial
    # or conflicting output directory, or touch the original input file.
    target = out / version
    def verify_existing():
        if target.is_symlink() or not target.is_dir() or set(p.name for p in target.iterdir()) != set(members) | {"manifest.json"}:
            fail("PUBLIC_INTAKE_OUTPUT_CONFLICT")
        for name, (raw, _, _) in members.items():
            p = target / name
            if p.is_symlink() or not p.is_file() or p.read_bytes() != raw:
                fail("PUBLIC_INTAKE_OUTPUT_CONFLICT")
        p = target / "manifest.json"
        if p.is_symlink() or not p.is_file() or p.read_bytes() != manifest:
            fail("PUBLIC_INTAKE_OUTPUT_CONFLICT")

    if target.exists() or target.is_symlink():
        verify_existing()
    else:
        # Publish only a complete batch. An interrupted write never occupies
        # the deterministic version path. Stage on the same filesystem so the
        # existing single KB writer can publish by one directory rename.
        out.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".public-intake-", dir=out) as temporary:
            stage = Path(temporary) / version
            stage.mkdir()
            for name, (raw, _, _) in members.items():
                with (stage / name).open("xb") as stream:
                    stream.write(raw)
            with (stage / "manifest.json").open("xb") as stream:
                stream.write(manifest)
            if target.exists() or target.is_symlink():
                verify_existing()
            else:
                try:
                    stage.rename(target)
                except OSError:
                    if not (target.exists() or target.is_symlink()):
                        raise
                    verify_existing()
    return {"manifest": str(target / "manifest.json"), "manifest_sha256": sha(manifest),
            "version": version, "rows": len(rows), "next_index": start + len(rows),
            "source_sha256": expected_sha, "candidate_only": True}

def register_range(source, out, kb_root, *, dataset, revision, expected_sha,
                   source_file=None, start=0, stop, batch_limit=1000):
    """Register an exact bounded source range using the existing candidate store.

    Do not declare completion if preparation, registration or readback fails.
    A rerun of the same range reuses deterministic manifests and store receipts.
    No rights, evaluation, training or original-file changes are performed.
    """
    if (type(start) is not int or type(stop) is not int or
            type(batch_limit) is not int or not 0 <= start < stop or
            not 1 <= batch_limit <= 1000):
        fail("PUBLIC_INTAKE_RANGE_INVALID")
    from learning_asset_store import register_original_manifest
    cursor = start
    batches = []
    while cursor < stop:
        batch = prepare(source, out, dataset=dataset, revision=revision,
                        expected_sha=expected_sha, source_file=source_file,
                        start=cursor, limit=min(batch_limit, stop-cursor))
        rows = batch["rows"]
        next_index = batch["next_index"]
        if (type(rows) is not int or not 0 < rows <= min(batch_limit, stop-cursor) or
                type(next_index) is not int or next_index != cursor + rows or
                batch.get("source_sha256") != expected_sha or batch.get("candidate_only") is not True):
            fail("PUBLIC_INTAKE_PREPARE_READBACK_MISMATCH")
        receipt = register_original_manifest(Path(kb_root), Path(batch["manifest"]), batch["manifest_sha256"])
        proof = receipt.get("registration_receipt") or {}
        if (receipt.get("status") not in ("REGISTERED", "ALREADY_REGISTERED") or
                receipt.get("dataset_version") != batch["version"] or
                receipt.get("records") != rows or receipt.get("verification_state") != "candidate" or
                proof.get("dataset_version") != batch["version"] or proof.get("asset_count") != rows or
                proof.get("authority") != "CANDIDATE_STORAGE_ONLY"):
            fail("PUBLIC_INTAKE_REGISTRATION_READBACK_MISMATCH")
        batches.append({"version": batch["version"], "rows": rows, "next_index": next_index,
                        "status": receipt["status"], "receipt_sha256": proof["receipt_sha256"]})
        cursor = next_index
    return {"dataset": dataset, "revision": revision, "source_sha256": expected_sha,
            "start": start, "next_index": cursor, "rows": cursor-start,
            "range_complete": True, "candidate_only": True, "batches": batches}

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--dataset", required=True, choices=sorted(SOURCES))
    parser.add_argument("--revision", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--source-file", help="Exact training file path within the pinned source repository")
    parser.add_argument("--start", type=int, default=0)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--kb-root", type=Path, help="Register an exact range using the existing candidate store")
    parser.add_argument("--stop", type=int, help="Exclusive original source row index for registration")
    a = parser.parse_args()
    if (a.kb_root is None) != (a.stop is None):
        parser.error("--kb-root and --stop must be provided together")
    args = dict(dataset=a.dataset, revision=a.revision, expected_sha=a.sha256,
                source_file=a.source_file, start=a.start)
    result = (prepare(a.source, a.out, limit=a.limit, **args) if a.kb_root is None else
              register_range(a.source, a.out, a.kb_root, stop=a.stop, batch_limit=a.limit, **args))
    print(json.dumps(result))
