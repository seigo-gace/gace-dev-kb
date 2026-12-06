"""Use the existing Windows SSH identity and Core training-owner socket.

The ordinary search bridge stays read-only. The existing KB store owns all
batch/snapshot/consumption operations, and the existing rights and independent
verification readers remain mandatory. No new network receiver or credential.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
import types

from learning_asset_contract import LearningAssetContractError

from learning_asset_store import (create_formal_owner_readers, fail, register_teacher_candidate,
    read_case_teacher_rubric, read_native_education_source, _validate_case_teacher_verification, _case_teacher_digest)

SCHEMA = "gace.kb.owner-transport/v1"
MAX_FRAME = 16 * 1024 * 1024
MAX_SOURCE = 1024 * 1024
OPS = {
    "probe": 0, "prepare_formal_batch": 3, "read_authorized_verified_batch": 1, "read_dev_holdout": 2,
    "read_kb_consumption": 1, "record_kb_consumption": 2, "read_auto_coverage": 1,
    "read_next_formal_replay": 3,
    "read_next_native_training": 1,
    "read_next_native_training_interleaved": 1,
    "read_next_native_training_alternate": 2,
    "read_consumed_student_practice": 3,
    "read_selected_student_practice": 3,
    "register_teacher_candidate": 1,
    "read_teacher_case_input": 3,
    "read_direct_teacher_case_input": 5,
    "read_case_teacher_rubric": 1,
    "read_case_teacher_feedback": 1,
    "evaluate_case_teacher_candidate": 1,
}
CALLBACKS = ("read_selection", "read_rights", "read_verified_row",
             "read_independent_dev")


def read_frame(stream, *, allow_eof=False):
    raw = stream.readline(MAX_FRAME + 1)
    if not raw and allow_eof:
        return None
    if not 0 < len(raw) <= MAX_FRAME or not raw.endswith(b"\n"):
        fail("LEARNING_CORE_FRAME_INVALID")
    try:
        result = json.loads(raw)
    except (ValueError, UnicodeError):
        fail("LEARNING_CORE_FRAME_INVALID")
    if not isinstance(result, dict):
        fail("LEARNING_CORE_FRAME_INVALID")
    return result


# Only read operations can report a definite size rejection after composing
# a result. Mutation outcomes must not be represented as a safe denial.
READ_ONLY_SIZE_ERRORS = ("read_authorized_verified_batch", "read_dev_holdout")


def encode_frame(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode() + b"\n"


def write_encoded_frame(stream, raw):
    if len(raw) > MAX_FRAME:
        fail("LEARNING_CORE_FRAME_TOO_LARGE")
    stream.write(raw)
    stream.flush()


def write_frame(stream, value):
    write_encoded_frame(stream, encode_frame(value))


def pinned_source(root, expected):
    directory = Path(root) / "data" / "learning"
    path = directory / "authority.py"
    if not isinstance(expected, str) or not re.fullmatch("[a-f0-9]{64}", expected):
        fail("LEARNING_FORMAL_OWNER_NOT_CONNECTED")
    for p in (Path(root), directory.parent, directory, path):
        st = p.lstat()
        if p.is_symlink() or getattr(st, "st_file_attributes", 0) & 0x400:
            fail("LEARNING_CORE_AUTHORITY_PATH_INVALID")
        if p != path and not stat.S_ISDIR(st.st_mode):
            fail("LEARNING_CORE_AUTHORITY_PATH_INVALID")
        if os.name == "posix" and p in (directory, path) and (st.st_uid != os.geteuid() or st.st_mode & 0o077):
            fail("LEARNING_CORE_AUTHORITY_PATH_INVALID")
    if not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= MAX_SOURCE:
        fail("LEARNING_CORE_AUTHORITY_SOURCE_INVALID")
    with path.open("rb") as f:
        raw = f.read(MAX_SOURCE + 1)
    if len(raw) > MAX_SOURCE or hashlib.sha256(raw).hexdigest() != expected:
        fail("LEARNING_CORE_AUTHORITY_HASH_MISMATCH")
    return path, raw


def load_authority(root, expected):
    path, raw = pinned_source(root, expected)
    module = types.ModuleType("_gace_kb_formal_authority")
    module.__file__ = str(path)
    exec(compile(raw, str(path), "exec", dont_inherit=True), module.__dict__)
    def pinned(name):
        callback = getattr(module, name, None)
        if not callable(callback):
            fail("LEARNING_FORMAL_OWNER_NOT_CONNECTED")
        def read(*args):
            pinned_source(root, expected)
            result = callback(*args)
            pinned_source(root, expected)
            return result
        return read
    readers={name: pinned(name) for name in CALLBACKS}
    # Direct teaching does not depend on the legacy AUTO coverage callback.
    # The coverage operation itself still rejects without its real owner.
    if hasattr(module,"read_coverage_decision"):
        readers["read_coverage_decision"]=pinned("read_coverage_decision")
    if hasattr(module,"read_replay_queue"):
        readers["read_replay_queue"]=pinned("read_replay_queue")
    if hasattr(module,"read_native_training_queue"):
        queue_reader=pinned("read_native_training_queue")
        def read_native_queue(completed=None):
            if completed is None:return queue_reader()
            # Keep the exact pinned source check in both callback forms.
            import inspect
            try:
                inspect.signature(module.read_native_training_queue).bind(completed)
            except (TypeError,ValueError):
                return queue_reader()
            return queue_reader(completed)
        readers["read_native_training_queue"]=read_native_queue
    if hasattr(module,"read_case_verification"):
        readers["read_case_verification"]=pinned("read_case_verification")
    if hasattr(module,"read_case_rubric"):
        readers["read_case_rubric"]=pinned("read_case_rubric")
    return readers


def _read_dq_case_result(packet,rubric,*,mode,runner=subprocess.run):
    """Read an already executed evaluation from the existing DQ runtime.

    The configured KB owner uses the existing authenticated private SSH
    identity. No new remote listener, credentials, arbitrary shell or paid
    inference. The fixed read mode never starts a missing evaluation.
    """
    if mode not in ("read","read-failure","evaluate"):
        fail("LEARNING_CASE_TEACHER_VERIFICATION_MODE_INVALID")
    if os.name!="nt":
        fail("LEARNING_CASE_TEACHER_WINDOWS_OWNER_REQUIRED")
    ssh=Path(os.environ["WINDIR"])/"System32"/"OpenSSH"/"ssh.exe"
    if not ssh.is_file():fail("LEARNING_CORE_EXISTING_SSH_UNAVAILABLE")
    payload=json.dumps({"packet":packet,"rubric":rubric},ensure_ascii=False,
                       sort_keys=True,separators=(",",":"),allow_nan=False).encode()
    if len(payload)>MAX_FRAME:fail("LEARNING_CORE_FRAME_TOO_LARGE")
    command=[str(ssh),"-T","-o","BatchMode=yes","-o","StrictHostKeyChecking=yes",
             "-o","ConnectTimeout=8","contabo","docker","exec","-i",
             "independent-chat-20261128-debug-ai-1","node",
             "/app/server/command-module/teaching-case-evaluation.cjs",mode]
    try:
        result=runner(command,input=payload,capture_output=True,timeout=100 if mode=="evaluate" else 45,check=False)
        if mode=="evaluate" and result.returncode==1 and not result.stdout:
            # Only exact bounded pre-inference states are case-local.
            for code in ("CASE_EVAL_USER_WORK_ACTIVE","CASE_EVAL_INDEPENDENT_REVIEWER_UNAVAILABLE"):
                if result.stderr in (code.encode()+b"\n",code.encode()+b"\r\n"):
                    fail(code)
        if result.returncode!=0 or not 0<len(result.stdout)<=(256*1024 if mode=="read-failure" else 16384):
            fail("LEARNING_CASE_TEACHER_VERIFICATION_NOT_AVAILABLE")
        proof=json.loads(result.stdout)
    except (OSError,ValueError,subprocess.TimeoutExpired):
        fail("LEARNING_CASE_TEACHER_VERIFICATION_NOT_AVAILABLE")
    return proof


def read_dq_case_verification(packet,rubric,*,runner=subprocess.run):
    proof=_read_dq_case_result(packet,rubric,mode="read",runner=runner)
    _validate_case_teacher_verification(packet,proof)
    if (proof["owner_id"]!=rubric["owner_id"] or proof["test_digest"]!=rubric["rubric_digest"]
            or proof["method"]!=rubric["method"]):
        fail("LEARNING_CASE_TEACHER_RUBRIC_CHANGED")
    return proof


def _validate_dq_case_feedback(packet,rubric,value):
    fields={"schema","proof","reviewer_verdict","reviewer_decision","criteria","data_class",
            "paid_execution_authorized","training_execution_authorized","external_transmission_authorized","feedback_digest"}
    if (not isinstance(value,dict) or set(value)!=fields
            or value["schema"]!="gace.dq.case-revision-feedback/v1" or value["data_class"]!="LOCAL_ONLY"
            or any(value[k] is not False for k in ("paid_execution_authorized","training_execution_authorized","external_transmission_authorized"))
            or value["feedback_digest"]!=_case_teacher_digest({k:v for k,v in value.items() if k!="feedback_digest"})
            or not all(isinstance(value[k],str) and 0<len(value[k])<=80 for k in ("reviewer_verdict","reviewer_decision"))
            or not isinstance(value["criteria"],list) or len(value["criteria"])!=len(rubric["criteria"])):
        fail("LEARNING_CASE_TEACHER_FEEDBACK_INVALID")
    proof=value["proof"]
    _validate_case_teacher_verification(packet,proof,expected_decision="FAIL")
    if (proof["owner_id"]!=rubric["owner_id"] or proof["test_digest"]!=rubric["rubric_digest"]
            or proof["method"]!=rubric["method"]):
        fail("LEARNING_CASE_TEACHER_RUBRIC_CHANGED")
    for actual,expected in zip(value["criteria"],rubric["criteria"]):
        if (not isinstance(actual,dict) or set(actual)!={"id","requirement","status"}
                or actual["id"]!=expected["id"] or actual["requirement"]!=expected["requirement"]
                or actual["status"] not in ("PASS","FAIL","UNKNOWN")):
            fail("LEARNING_CASE_TEACHER_FEEDBACK_INVALID")
    return value


def evaluate_dq_case_candidate(packet,rubric,*,runner=subprocess.run):
    """Invoke only the existing independent local DQ reviewer.
    This is not the KB's quality decision or an external teaching grant.
    """
    proof=_read_dq_case_result(packet,rubric,mode="evaluate",runner=runner)
    decision=proof.get("decision") if isinstance(proof,dict) else None
    _validate_case_teacher_verification(packet,proof,expected_decision=decision)
    if (proof["owner_id"]!=rubric["owner_id"] or proof["test_digest"]!=rubric["rubric_digest"]
            or proof["method"]!=rubric["method"]):
        fail("LEARNING_CASE_TEACHER_RUBRIC_CHANGED")
    return proof


def read_dq_case_feedback(packet,rubric,*,runner=subprocess.run):
    """Read only the immutable independent FAIL, never re-run inference."""
    value=_read_dq_case_result(packet,rubric,mode="read-failure",runner=runner)
    return _validate_dq_case_feedback(packet,rubric,value)


class CoreSession:
    def __init__(self, root, authority=None, *, teacher_only=False):
        self.receipt = None
        self.readers = None
        self.normalizer = None
        if authority is not None:
            def read_core(binding):
                if self.receipt is None or self.receipt.get("binding") != binding:
                    fail("LEARNING_FORMAL_CONSUMPTION_BINDING")
                return json.loads(json.dumps(self.receipt, allow_nan=False))
            callbacks = dict(authority)
            case_verifier=callbacks.pop("read_case_verification",None)
            configured_case_verifier=case_verifier
            rubric_reader=callbacks.pop("read_case_rubric",None)
            callbacks["normalize_rows"] = self.normalize_rows
            self.readers = create_formal_owner_readers(root, read_owner_consumption=read_core,
                                                       teacher_only=teacher_only, **callbacks)
            native_queue=callbacks.get("read_native_training_queue")
            native_source=(lambda source,model:read_native_education_source(root,source,model,
                read_selection=callbacks["read_selection"],read_rights=callbacks["read_rights"],
                read_queue=native_queue)) if native_queue is not None else None
            if rubric_reader is not None:
                def read_rubric(packet):
                    return read_case_teacher_rubric(root,packet,read_rights=callbacks["read_rights"],
                                                   read_case_rubric=rubric_reader,read_native_source=native_source)
                self.readers["read_case_teacher_rubric"]=read_rubric
                def read_feedback(packet):
                    rubric=read_rubric(packet)
                    value=read_dq_case_feedback(packet,rubric)
                    _validate_dq_case_feedback(packet,rubric,value)
                    if read_rubric(packet)!=rubric:fail("LEARNING_CASE_TEACHER_RUBRIC_CHANGED")
                    return value
                self.readers["read_case_teacher_feedback"]=read_feedback
                def evaluate_candidate(packet):
                    rubric=read_rubric(packet)
                    # Reuse the explicitly configured independent owner. The
                    # same owner already supplies registration proof. A failed
                    # owner read must not fall through to another evaluator.
                    proof=(configured_case_verifier(packet) if configured_case_verifier is not None
                           else evaluate_dq_case_candidate(packet,rubric))
                    decision=proof.get("decision") if isinstance(proof,dict) else None
                    _validate_case_teacher_verification(packet,proof,expected_decision=decision)
                    if (proof["owner_id"]!=rubric["owner_id"] or proof["test_digest"]!=rubric["rubric_digest"]
                            or proof["method"]!=rubric["method"] or read_rubric(packet)!=rubric):
                        fail("LEARNING_CASE_TEACHER_RUBRIC_CHANGED")
                    return proof
                self.readers["evaluate_case_teacher_candidate"]=evaluate_candidate
                def case_verifier(packet):
                    rubric=read_rubric(packet)
                    proof=(configured_case_verifier(packet) if configured_case_verifier is not None
                           else read_dq_case_verification(packet,rubric))
                    _validate_case_teacher_verification(packet,proof)
                    if (proof["owner_id"]!=rubric["owner_id"] or proof["test_digest"]!=rubric["rubric_digest"]
                            or proof["method"]!=rubric["method"] or read_rubric(packet)!=rubric):
                        fail("LEARNING_CASE_TEACHER_RUBRIC_CHANGED")
                    return proof
            self.readers["register_teacher_candidate"] = lambda packet: register_teacher_candidate(
                root,packet,read_rights=callbacks.get("read_rights"),read_case_verification=case_verifier,
                read_native_source=native_source)

    def normalize_rows(self, rows, model):
        if self.normalizer is None:
            fail("LEARNING_CORE_NORMALIZER_NOT_CONNECTED")
        return self.normalizer(rows, model)

    def call(self, op, args):
        if not isinstance(op, str) or op not in OPS or not isinstance(args, list) or len(args) != OPS[op]:
            fail("LEARNING_CORE_OPERATION_INVALID")
        if op == "probe":
            return {"schema": SCHEMA,
                    "state": "OWNER_READERS_CONFIGURED" if self.readers is not None else "OWNER_NOT_CONFIGURED",
                    "operations": sorted(self.readers) if self.readers is not None else []}
        if self.readers is None:
            fail("LEARNING_FORMAL_OWNER_NOT_CONNECTED")
        if op == "record_kb_consumption":
            binding, receipt = args
            if (not isinstance(binding, dict) or not isinstance(receipt, dict)
                    or receipt.get("binding") != binding
                    or receipt.get("stage") != "TRAINED"
                    or receipt.get("schema") != "gace.ai-core.training-consumption/v1"):
                fail("LEARNING_FORMAL_CONSUMPTION_BINDING")
            # Receipt arrives only over the existing authenticated Core owner
            # session. The KB store independently checks the complete receipt,
            # snapshot, digest, model and idempotent consumption transaction.
            self.receipt = receipt
            try:
                return self.readers[op](binding)
            finally:
                self.receipt = None
        if op not in self.readers:fail("LEARNING_FORMAL_OWNER_NOT_CONNECTED")
        return self.readers[op](*args)

    def serve(self, source, sink):
        ready=read_frame(source, allow_eof=True)
        if isinstance(ready,dict) and set(ready)=={"schema","state","error"} and ready["schema"]==SCHEMA and ready["state"]=="REJECTED":
            if ready["error"] == "TRAINING_KB_SESSION_UNAVAILABLE":
                fail("TRAINING_KB_SESSION_UNAVAILABLE")
            if ready["error"] in ("TRAINING_KB_SESSION_ALREADY_CONNECTED","TRAINING_KB_SESSION_NOT_CONFIGURED",
                                  "TRAINING_OWNER_PEER_INVALID","TRAINING_OWNER_PROTOCOL_INVALID"):
                fail(ready["error"])
        if ready != {"schema": SCHEMA, "state": "READY"}:
            fail("LEARNING_CORE_SESSION_NOT_READY")
        print(json.dumps({"event":"KB_SESSION_READY"},sort_keys=True),file=sys.stderr,flush=True)
        while True:
            request = read_frame(source, allow_eof=True)
            if request is None:
                return
            ident = request.get("id")
            if (set(request) != {"schema", "id", "op", "args"} or request.get("schema") != SCHEMA
                    or not isinstance(ident, str) or not re.fullmatch("[a-f0-9]{32}", ident)):
                fail("LEARNING_CORE_REQUEST_INVALID")
            used = False
            def normalize(rows, model):
                nonlocal used
                if used or request["op"] not in ("prepare_formal_batch", "read_authorized_verified_batch"):
                    fail("LEARNING_CORE_NORMALIZER_INVALID")
                used = True
                write_frame(sink, {"schema": SCHEMA, "id": ident,
                                   "kind": "normalize_rows", "args": [rows, model]})
                response = read_frame(source)
                if (set(response) != {"schema", "id", "kind", "ok", "result"}
                        or response["schema"] != SCHEMA or response["id"] != ident
                        or response["kind"] != "normalize_result" or response["ok"] is not True):
                    fail("LEARNING_CORE_NORMALIZATION_DENIED")
                return response["result"]
            self.normalizer = normalize
            try:
                result = self.call(request["op"], request["args"])
                reply = {"schema": SCHEMA, "id": ident, "ok": True, "result": result}
                # Serialize the exact wire envelope once. A size rejection
                # on a read is definite and leaves the peer usable; an
                # oversized mutation reply retains the old unknown outcome.
                raw = encode_frame(reply)
                if len(raw) > MAX_FRAME and request["op"] in READ_ONLY_SIZE_ERRORS:
                    fail("LEARNING_CORE_FRAME_TOO_LARGE")
            except Exception as exc:
                # Keep only stable diagnostic codes, never row content or credentials.
                code=str(exc) if isinstance(exc, LearningAssetContractError) else type(exc).__name__
                if not re.fullmatch(r"[A-Za-z0-9_]{1,100}",code):code="OWNER_DENIED"
                print(json.dumps({"event":"KB_OWNER_DENIED","operation":request["op"],"code":code},sort_keys=True),file=sys.stderr,flush=True)
                busy = isinstance(exc, LearningAssetContractError) and (
                    (request["op"] == "evaluate_case_teacher_candidate"
                     and code in ("CASE_EVAL_USER_WORK_ACTIVE","CASE_EVAL_INDEPENDENT_REVIEWER_UNAVAILABLE"))
                    or (request["op"] in ("read_case_teacher_rubric","evaluate_case_teacher_candidate")
                        and code == "CASE_EVAL_RUBRIC_NOT_AVAILABLE"))
                capacity = (isinstance(exc, LearningAssetContractError)
                            and code == "LEARNING_CORE_FRAME_TOO_LARGE"
                            and request["op"] in READ_ONLY_SIZE_ERRORS)
                reply = {"schema": SCHEMA, "id": ident, "ok": False,
                         "error": "FRAME_TOO_LARGE" if capacity else code if busy else "OWNER_DENIED"}
                raw = encode_frame(reply)
            finally:
                self.normalizer = None
            write_encoded_frame(sink, raw)


def connect(root, *, authority_sha256=None, probe=False):
    if os.name != "nt":
        fail("LEARNING_CORE_WINDOWS_OWNER_REQUIRED")
    if not probe and not authority_sha256:
        fail("LEARNING_FORMAL_OWNER_NOT_CONNECTED")
    authority = None if authority_sha256 is None else load_authority(root, authority_sha256)
    session = CoreSession(root, authority, teacher_only=True)
    ssh = Path(os.environ["WINDIR"]) / "System32" / "OpenSSH" / "ssh.exe"
    if not ssh.is_file():
        fail("LEARNING_CORE_EXISTING_SSH_UNAVAILABLE")
    # Exact existing SSH alias and fixed remote entrypoint. No caller supplied
    # host, remote command, identity file, key, shell or data path.
    command = ["docker", "exec", "-i", "ai-core-training-owner", "python3", "-B",
               "-m", "runtime.training_kb_transport"]
    if probe:
        command.append("--probe")
    process = subprocess.Popen([str(ssh), "-T", "-o", "BatchMode=yes",
                                "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=8",
                                "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
                                "contabo", *command],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        session.serve(process.stdout, process.stdin)
        process.stdin.close()
        code = process.wait(timeout=20)
        if code or not probe:
            print(json.dumps({"event":"KB_SESSION_EXIT","ssh_exit_code":code},sort_keys=True),file=sys.stderr,flush=True)
            fail("LEARNING_CORE_SESSION_CLOSED" if not code else "LEARNING_CORE_TRANSPORT_FAILED")
        return {"schema": SCHEMA, "probe": "PASS",
                "owner_readers_configured": authority is not None}
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
        if not process.stdin.closed:
            process.stdin.close()
        process.stdout.close()


RECONNECT_CODES = {"LEARNING_CORE_SESSION_CLOSED", "LEARNING_CORE_TRANSPORT_FAILED",
                   "TRAINING_KB_SESSION_UNAVAILABLE",
                   "LEARNING_CORE_SESSION_NOT_READY", "LEARNING_CORE_FRAME_INVALID"}


def supervise(root, authority_sha256, *, connect_once=connect, sleep=time.sleep, clock=time.monotonic):
    """Reconnect a transport only. Never replay an RPC or issue a new job.
    Each connection reloads the pinned authority. A changed authority or
    owner configuration error is terminal, not a reason to keep retrying.
    """
    if not authority_sha256:
        fail("LEARNING_FORMAL_OWNER_NOT_CONNECTED")
    delay = 2
    short_failures = 0
    while True:
        started = clock()
        try:
            connect_once(root, authority_sha256=authority_sha256)
            fail("LEARNING_CORE_SESSION_CLOSED")
        except LearningAssetContractError as exc:
            if str(exc) not in RECONNECT_CODES:
                raise
            code = str(exc)
        except (OSError, subprocess.TimeoutExpired) as exc:
            code = type(exc).__name__
        if clock() - started >= 60:
            delay = 2
            short_failures = 0
        else:
            short_failures += 1
        if short_failures >= 5:
            print(json.dumps({"event":"KB_SESSION_RECONNECT_STOPPED","code":code,
                              "consecutive_short_failures":short_failures},sort_keys=True),file=sys.stderr,flush=True)
            fail("LEARNING_CORE_RECONNECT_EXHAUSTED")
        print(json.dumps({"event":"KB_SESSION_RECONNECT","code":code,"delay_seconds":delay},
                         sort_keys=True),file=sys.stderr,flush=True)
        sleep(delay)
        delay = min(delay*2,30)


def main():
    parser = argparse.ArgumentParser(description="Existing KB owner to Core private SSH session")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--authority-sha256")
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--supervise", action="store_true")
    args = parser.parse_args()
    if args.supervise:
        if args.probe:fail("LEARNING_CORE_OPERATION_INVALID")
        supervise(args.root,args.authority_sha256)
        return
    value = connect(args.root, authority_sha256=args.authority_sha256, probe=args.probe)
    print(json.dumps(value, sort_keys=True))


if __name__ == "__main__":
    main()
