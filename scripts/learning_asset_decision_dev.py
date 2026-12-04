"""Independent executable-gold decision DEV *candidate*, not an owner receipt.

The oracle is Python's standard library, never the student or teacher model.
No train/DEV/FINAL admission, rights grant, or activation is issued here.
Keep the generated seed/rows in the existing private evaluation-owner stage.
"""
import hashlib
import json
import random
import subprocess
import sys
from pathlib import Path
from learning_asset_original_intake import parse, sha
from learning_asset_public_intake import (
    encoded, native_source_path, source_identity, SARGEDEV_REPO,
    SARGEDEV_REVISION, SARGEDEV_TRAIN_SHA256, SARGEDEV_ROWS,
    DECIDER_REVISION, DECIDER_BLOBS,
)
from learning_asset_family_review import _shingles

def normalize(value):
    return " ".join(str(value).casefold().split())

def oracle(code):
    result=subprocess.run([sys.executable,"-I","-B","-c",code],
        check=True,capture_output=True,text=True,timeout=5)
    return json.loads(result.stdout)

def build_candidate(seed):
    if type(seed) is not int or not 0<=seed<2**64:
        raise ValueError("DECISION_DEV_SEED_INVALID")
    rng=random.Random(seed)
    a,b,c=rng.sample(range(101,999),3)
    # A distinct executable rule/family per case. Vary concrete inputs without
    # creating additional independent-family claims for the same template.
    specs=[
      ("python-slice-negative-step","choice",f"list([{a},{b},{c},9,8][::-2])",None),
      ("python-dict-merge-precedence","choice",f"({{'k':{a}}} | {{'k':{b}}})['k']",None),
      ("python-set-symmetric-difference","choice",f"sorted({{{a},{b}}} ^ {{{b},{c}}})",None),
      ("python-enumerate-start","choice",f"list(enumerate([{a},{b}], start=4))",None),
      ("python-bisect-left","choice",f"__import__('bisect').bisect_left([1,{min(a,b)},{max(a,b)},1000],{min(a,b)})",None),
      ("python-heapq-nsmallest","choice",f"__import__('heapq').nsmallest(2,[{a},{b},{c}])",None),
      ("python-negative-divmod","choice",f"list(divmod(-{a},7))",None),
      ("python-json-duplicate-key","choice",f"json.loads('{{\"k\":{a},\"k\":{b}}}')['k']",None),
      ("python-urllib-query-blank","choice",f"__import__('urllib.parse',fromlist=['parse_qs']).parse_qs('a={a}&b=',keep_blank_values=True)",None),
      ("python-date-leap-day","choice","(__import__('datetime').date(2024,2,28)+__import__('datetime').timedelta(days=1)).isoformat()",None),
      ("python-dict-get-no-insert","noul",f"'missing' in {{'known':{a}}}","missing is present"),
      ("python-set-subset","noul",f"{{{a},{b}}}.issubset({{{a},{b},{c}}})","subset holds"),
      ("python-re-fullmatch","noul",f"bool(__import__('re').fullmatch(r'[0-9]+','x{a}'))","entire input matches"),
      ("python-all-empty","noul","all([])","all([]) is true"),
      ("python-any-empty","noul","any([])","any([]) is true"),
      ("python-list-identity","noul",f"[{a}] is [{a}]","separate lists share identity"),
      ("python-str-startswith-tuple","noul",f"'task-{a}'.startswith(('job-','task-'))","prefix test succeeds"),
      ("python-pathlib-parent","noul","str(__import__('pathlib').PurePosixPath('/a/b/c').parent)=='/a/b'","parent path matches"),
      ("python-decimal-tie-even","noul","str(__import__('decimal').Decimal('2.5').quantize(__import__('decimal').Decimal('1'),rounding=__import__('decimal').ROUND_HALF_EVEN))=='3'","tie rounds to 3"),
      ("python-fnmatch-case","noul","__import__('fnmatch').fnmatchcase('Report.JSON','*.json')","case-sensitive match succeeds"),
      ("python-counter-count","score",f"__import__('collections').Counter([{a},{b},{a},{c},{a}])[{a}]",None),
      ("python-zip-truncation","score",f"len(list(zip([{a},{b},{c}],[1,2])))",None),
      ("python-groupby-runs","score",f"len(list(__import__('itertools').groupby([{a},{a},{b},{a},{c}])))",None),
      ("python-string-maxsplit","score",f"len('x:{a}:y:{b}'.split(':',1))",None),
      ("python-bytes-fromhex-length","score",f"len(bytes.fromhex('{a%256:02x} {b%256:02x} {c%256:02x}'))",None),
      ("python-range-exclusive-stop","score",f"len(range({a},{a+8},3))",None),
      ("python-dict-fromkeys-dedup","score",f"len(dict.fromkeys([{a},{b},{a},{c}]))",None),
      ("python-string-partition-size","score","len('no-delimiter'.partition(':'))",None),
      ("python-regex-findall-nonoverlap","score",f"len(__import__('re').findall(r'aa','aaaaa'))",None),
      ("python-csv-quoted-delimiter","score",f"len(next(__import__('csv').reader(['\"{a},{b}\",{c}'])))",None),
    ]
    rows=[];families=[]
    for family,kind,expression,claim in specs:
        code="import json\nprint(json.dumps("+expression+",ensure_ascii=False,sort_keys=True))"
        gold=oracle(code)
        if kind=="choice":
            answer=encoded(gold).decode()
            # Same JSON result type, with deterministic plausible wrong semantics.
            # Avoid a unique list/dict/string among integer distractors.
            alternatives={
                "python-slice-negative-step": [[a,c,8],[9,b],[8,9,c,b,a]],
                "python-dict-merge-precedence": [a,c,1000],
                "python-set-symmetric-difference": [[b],sorted([a,b,c]),sorted([a,b])],
                "python-enumerate-start": [[[0,a],[1,b]],[[1,a],[2,b]],[[5,a],[6,b]]],
                "python-bisect-left": [0,2,3],
                "python-heapq-nsmallest": [sorted([a,b,c])[1:],sorted([a,b,c],reverse=True)[:2],sorted([a,b,c])],
                "python-negative-divmod": [[-a//7+1,(-a)%7],[-a//7,(-a)%7+1],[-a//7-1,(-a)%7]],
                "python-json-duplicate-key": [a,c,1000],
                "python-urllib-query-blank": [{"a":[str(a)]},{"a":[str(a)],"b":[]},{"a":[str(a)],"b":["null"]}],
                "python-date-leap-day": ["2024-02-28","2024-03-01","2025-03-01"],
            }[family]
            candidates=[answer]
            for other in alternatives:
                value=encoded(other).decode()
                if type(other) is not type(gold) or value in candidates:
                    raise ValueError("DECISION_DEV_DISTRACTOR_INVALID")
                candidates.append(value)
            if len(candidates)!=4:
                raise ValueError("DECISION_DEV_DISTRACTOR_INVALID")
            rng.shuffle(candidates)
            question="For this exact Python execution of "+family.removeprefix("python-")+", which JSON result is printed?"
        elif kind=="noul":
            if type(gold) is not bool:raise ValueError("DECISION_DEV_ORACLE_INVALID")
            answer=gold;candidates=["false","true"]
            question="Is this assertion true for the code: "+claim+"?"
        else:
            if type(gold) is not int or not 0<=gold<=5:raise ValueError("DECISION_DEV_ORACLE_INVALID")
            answer=gold;candidates=list(map(str,range(6)))
            question="What integer result does the "+family.removeprefix("python-")+" code print?"
        query={"kind":kind,"state":code,"question":question,"options":candidates}
        messages=[{"role":"system","content":"Determine the result of the supplied deterministic Python code. Use the options in their given order."},
                  {"role":"user","content":encoded(query).decode()},
                  {"role":"assistant","content":encoded({"answer":answer}).decode()}]
        case_id="dev-"+sha(encoded([family,seed,query]))[:40]
        rows.append([case_id,sha(encoded(messages)),messages]);families.append(family)
    return {"schema":"gace.kb.decision-dev-candidate/v1","purpose":"DEV_CANDIDATE_ONLY",
            "seed":seed,"families":families,"rows":rows,"rows_sha256":sha(encoded(rows)),
            "gold_source":"EXECUTED_FIXED_PYTHON_STANDARD_LIBRARY","semantic_verified":False,
            "rights_granted":False,"execution_authorized":False}

def screen(candidate,root):
    """Stream and hash the actual pinned decision training originals once.

    Exact question/state/family checks plus lexical question-risk screening;
    not semantic equivalence proof, not final/adoption evaluation.
    """
    # Bind the screen to exact candidate rows, families and seed rather than
    # trusting a supplied digest or a separately modified family list.
    if (not isinstance(candidate,dict) or candidate.get("schema")!="gace.kb.decision-dev-candidate/v1"
            or candidate.get("purpose")!="DEV_CANDIDATE_ONLY"
            or type(candidate.get("seed")) is not int or not 0<=candidate["seed"]<2**64
            or not isinstance(candidate.get("rows"),list) or not candidate["rows"]
            or not isinstance(candidate.get("families"),list)
            or len(candidate["families"])!=len(candidate["rows"])
            or any(not isinstance(f,str) or not f for f in candidate["families"])
            or len(set(candidate["families"]))!=len(candidate["families"])
            or candidate.get("rows_sha256")!=sha(encoded(candidate["rows"]))):
        raise ValueError("DECISION_DEV_CANDIDATE_BINDING")
    seen=set()
    queries=[]
    for family,row in zip(candidate["families"],candidate["rows"]):
        if (not isinstance(row,list) or len(row)!=3 or not isinstance(row[0],str)
                or not row[0] or row[0] in seen or not isinstance(row[2],list)
                or len(row[2])!=3 or any(not isinstance(m,dict) for m in row[2])
                or [m.get("role") for m in row[2]]!=["system","user","assistant"]
                or row[1]!=sha(encoded(row[2]))):
            raise ValueError("DECISION_DEV_CANDIDATE_BINDING")
        seen.add(row[0])
        try:
            query=json.loads(row[2][1]["content"])
        except (KeyError,TypeError,ValueError) as exc:
            raise ValueError("DECISION_DEV_CANDIDATE_BINDING") from exc
        if (not isinstance(query,dict) or any(not isinstance(query.get(k),str) or not query[k]
                                             for k in ("state","question"))
                or row[0]!="dev-"+sha(encoded([family,candidate["seed"],query]))[:40]):
            raise ValueError("DECISION_DEV_CANDIDATE_BINDING")
        queries.append(query)
    # A digest of caller-provided answers is not an independent gold receipt.
    # Rebuild only the small fixed oracle candidate, never execute supplied code
    # or rescan original training data to establish this binding.
    canonical = build_candidate(candidate["seed"])
    if candidate != canonical:
        raise ValueError("DECISION_DEV_CANDIDATE_BINDING")
    qmap={normalize(q["question"]):i for i,q in enumerate(queries)}
    smap={normalize(q["state"]):i for i,q in enumerate(queries)}
    fmap={normalize(f):i for i,f in enumerate(candidate["families"])}
    features=[_shingles(q["question"]) for q in queries]
    # Index candidate trigrams once. The denominator and overlap are exact
    # for each screened question; no quadratic corpus pair enumeration.
    postings={}
    for i,fs in enumerate(features):
        for f in fs:postings.setdefault(f,[]).append(i)
    exact=set();lexical=set();counts={};sources=[]
    def observe(family,state,question):
        if isinstance(family,str) and normalize(family) in fmap:exact.add(fmap[normalize(family)])
        if isinstance(state,str) and normalize(state) in smap:exact.add(smap[normalize(state)])
        if not isinstance(question,str):return
        q=normalize(question)
        if q in qmap:exact.add(qmap[q])
        fs=_shingles(q)
        match={}
        for f in fs:
            for i in postings.get(f,()):match[i]=match.get(i,0)+1
        for i,n in match.items():
            if n>=12 and (n/(len(fs)+len(features[i])-n)>=.45 or n/min(len(fs),len(features[i]))>=.80):
                lexical.add(i)
    def scan(path,expected_sha=None,blob=None,expected_rows=None,kind=None):
        before=source_identity(path.stat());h=hashlib.sha256()
        git=hashlib.sha1() if blob is not None else None
        if git is not None:git.update(("blob "+str(blob[1])).encode()+b"\0")
        count=0
        with path.open("rb") as stream:
            fd=source_identity(__import__("os").fstat(stream.fileno()))
            for line in stream:
                h.update(line)
                if git is not None:git.update(line)
                row=parse(line);count+=1
                if not isinstance(row,dict):raise ValueError("DECISION_DEV_TRAIN_ROW_INVALID")
                if kind=="sarge":
                    observe(row.get("family"),row.get("state"),row.get("question"))
                else:
                    state=row.get("state",row.get("situation"))
                    if isinstance(row.get("questions"),list):
                        for q in row["questions"]:
                            observe(None,state,q.get("instructions") if isinstance(q,dict) else None)
                    else:observe(None,state,row.get("question"))
            if source_identity(__import__("os").fstat(stream.fileno()))!=fd:raise ValueError("DECISION_DEV_SOURCE_CHANGED")
        if source_identity(path.stat())!=before or (expected_sha and h.hexdigest()!=expected_sha) or (expected_rows is not None and count!=expected_rows) or (blob and (path.stat().st_size!=blob[1] or git.hexdigest()!=blob[0])):
            raise ValueError("DECISION_DEV_SOURCE_CHANGED")
        return {"rows":count,"sha256":h.hexdigest()}
    rel="public-decision-teacher/"+SARGEDEV_REPO+"/"+SARGEDEV_REVISION+"/train.jsonl"
    sources.append({"source":rel,**scan(native_source_path(root,rel),expected_sha=SARGEDEV_TRAIN_SHA256,expected_rows=SARGEDEV_ROWS,kind="sarge")})
    for name,blob in DECIDER_BLOBS.items():
        rel="public-decision-teacher/Mapika/decider/"+DECIDER_REVISION+"/"+name
        sources.append({"source":rel,**scan(native_source_path(root,rel),blob=blob,kind="decider")})
    return {"schema":"gace.kb.decision-dev-screen/v1","candidate_sha256":candidate["rows_sha256"],
            "sources":sources,"candidate_count":len(queries),"exact_risk_count":len(exact),
            "lexical_risk_count":len(lexical),"eligible_screened_count":len(queries)-len(exact|lexical),
            "review_indices":sorted(exact|lexical),"semantic_verified":False,
            "formal_dev_admitted":False,"execution_authorized":False}
