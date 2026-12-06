"""Regression: only the existing KB store/owner methods are exposed."""
import io
import pathlib
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
import learning_asset_core_transport as transport
from learning_asset_contract import LearningAssetContractError


class CoreTransportTests(unittest.TestCase):
    def test_read_capacity_rejection_preserves_session_and_mutation_stays_unknown(self):
        def run(op, args, *, expect_disconnect=False):
            source, sink = io.BytesIO(), io.BytesIO()
            transport.write_frame(source, {"schema": transport.SCHEMA, "state": "READY"})
            transport.write_frame(source, {"schema": transport.SCHEMA, "id": "a"*32,
                                           "op": op, "args": args})
            transport.write_frame(source, {"schema": transport.SCHEMA, "id": "b"*32,
                                           "op": "probe", "args": []})
            source.seek(0)
            session = transport.CoreSession(pathlib.Path("."))
            with patch.object(transport, "MAX_FRAME", 512), patch.object(session, "call",
                    side_effect=[{"rows": ["日本語"*300]}, {"state": "READY"}]):
                if expect_disconnect:
                    with self.assertRaisesRegex(LearningAssetContractError, "FRAME_TOO_LARGE"):
                        session.serve(source, sink)
                    self.assertEqual(sink.getvalue(), b"")
                else:
                    session.serve(source, sink)
                    sink.seek(0)
                    self.assertEqual(transport.read_frame(sink), {"schema": transport.SCHEMA,
                        "id": "a"*32, "ok": False, "error": "FRAME_TOO_LARGE"})
                    self.assertEqual(transport.read_frame(sink)["result"], {"state": "READY"})
            self.assertIsNone(session.normalizer)
        run("read_authorized_verified_batch", [{}])
        run("read_dev_holdout", ["v", "digest"])
        run("record_kb_consumption", [{}, {}], expect_disconnect=True)

    def test_encoded_wire_is_exact_utf8_and_includes_envelope(self):
        value = {"z": ["日本語"], "a": 1}
        raw = transport.encode_frame(value)
        self.assertEqual(raw, '{"a":1,"z":["日本語"]}\n'.encode())
        with patch.object(transport, "MAX_FRAME", len(raw)-1):
            with self.assertRaisesRegex(LearningAssetContractError, "FRAME_TOO_LARGE"):
                transport.write_frame(io.BytesIO(), value)
        with patch.object(transport, "MAX_FRAME", len(raw)):
            sink = io.BytesIO(); transport.write_frame(sink, value)
            self.assertEqual(sink.getvalue(), raw)

    def test_direct_teacher_owner_does_not_require_legacy_coverage_callback(self):
        source=b"def read_selection(*a): return None\ndef read_rights(*a): return None\ndef read_verified_row(*a): return None\ndef read_independent_dev(*a): return None\n"
        with patch.object(transport,"pinned_source",return_value=(pathlib.Path("authority.py"),source)):
            readers=transport.load_authority(pathlib.Path("."),"a"*64)
            self.assertNotIn("read_coverage_decision",readers)
            session=transport.CoreSession(pathlib.Path("."),readers,teacher_only=True)
            self.assertIn("read_teacher_case_input",session.call("probe",[])["operations"])
            with self.assertRaisesRegex(LearningAssetContractError,"LEARNING_AUTO_COVERAGE_OWNER_REQUIRED"):
                session.call("read_auto_coverage",["b"*64])
        with patch.object(transport,"pinned_source",return_value=(pathlib.Path("."),b"def read_selection(*a): return None\n")):
            with self.assertRaisesRegex(LearningAssetContractError,"LEARNING_FORMAL_OWNER_NOT_CONNECTED"):
                transport.load_authority(pathlib.Path("."),"a"*64)

    def test_unconfigured_peer_only_reports_status(self):
        session=transport.CoreSession(pathlib.Path("."))
        self.assertEqual(session.call("probe",[])["operations"],[])
        for op,args in (("read_authorized_verified_batch",[{}]),("read_dev_holdout",["v","x"]),
                        ("record_kb_consumption",[{},{}]),("execute",[])):
            with self.assertRaises(LearningAssetContractError):
                session.call(op,args)

    def test_existing_store_receipt_readback_and_clear(self):
        binding={"run_id":"run-1"}
        receipt={"schema":"gace.ai-core.training-consumption/v1","stage":"TRAINED","binding":binding}
        seen=[]
        def compose(root,*,read_owner_consumption,**callbacks):
            def record(value):
                seen.append(read_owner_consumption(value))
                return {"binding":value}
            return {"record_kb_consumption":record}
        with patch.object(transport,"create_formal_owner_readers",side_effect=compose):
            session=transport.CoreSession(pathlib.Path("."),{})
            self.assertEqual(session.call("record_kb_consumption",[binding,receipt]),{"binding":binding})
            self.assertEqual(seen,[receipt])
            self.assertIsNone(session.receipt)
            with self.assertRaises(LearningAssetContractError):
                session.call("record_kb_consumption",[binding,{**receipt,"stage":"PROMOTED"}])

    def test_normalization_uses_same_core_session(self):
        source=io.BytesIO()
        ident="a"*32
        transport.write_frame(source,{"schema":transport.SCHEMA,"state":"READY"})
        transport.write_frame(source,{"schema":transport.SCHEMA,"id":ident,"op":"prepare_formal_batch","args":["v","model","digest"]})
        transport.write_frame(source,{"schema":transport.SCHEMA,"id":ident,"kind":"normalize_result","ok":True,"result":[["case","digest",[],{}]]})
        source.seek(0);sink=io.BytesIO()
        def compose(root,*,read_owner_consumption,normalize_rows,**callbacks):
            return {"prepare_formal_batch":lambda *_:normalize_rows([{"row":1}],"model")}
        with patch.object(transport,"create_formal_owner_readers",side_effect=compose):
            session=transport.CoreSession(pathlib.Path("."),{})
            session.serve(source,sink)
        sink.seek(0)
        self.assertEqual(transport.read_frame(sink),{"schema":transport.SCHEMA,"id":ident,"kind":"normalize_rows","args":[[{"row":1}],"model"]})
        self.assertEqual(transport.read_frame(sink)["result"],[["case","digest",[],{}]])
        self.assertIsNone(session.normalizer)

    def test_exact_evaluation_busy_is_distinct_from_denial(self):
        import subprocess
        from unittest.mock import Mock
        runner=Mock(return_value=subprocess.CompletedProcess([],1,b"",b"CASE_EVAL_USER_WORK_ACTIVE\n"))
        # Keep platform and fixed executable checks while avoiding real SSH.
        class FakePath:
            def __truediv__(self,part):return self
            def is_file(self):return True
            def __str__(self):return "fixture-ssh"
        fake_os=Mock(name="fixture_os")
        fake_os.name="nt"
        fake_os.environ={"WINDIR":"fixture"}
        with patch.object(transport,"os",fake_os),patch.object(transport,"Path",return_value=FakePath()):
            with self.assertRaisesRegex(LearningAssetContractError,"^CASE_EVAL_USER_WORK_ACTIVE$"):
                transport._read_dq_case_result({}, {},mode="evaluate",runner=runner)
            with self.assertRaisesRegex(LearningAssetContractError,"VERIFICATION_NOT_AVAILABLE"):
                transport._read_dq_case_result({}, {},mode="read",runner=runner)
            runner.return_value=subprocess.CompletedProcess([],1,b"",b"prefix CASE_EVAL_USER_WORK_ACTIVE\n")
            with self.assertRaisesRegex(LearningAssetContractError,"VERIFICATION_NOT_AVAILABLE"):
                transport._read_dq_case_result({}, {},mode="evaluate",runner=runner)
        source,sink=io.BytesIO(),io.BytesIO()
        transport.write_frame(source,{"schema":transport.SCHEMA,"state":"READY"})
        for op,args in (("evaluate_case_teacher_candidate",[{}]),("read_teacher_case_input",["m","a","d"])):
            transport.write_frame(source,{"schema":transport.SCHEMA,"id":"a"*32,"op":op,"args":args})
        source.seek(0)
        session=transport.CoreSession(pathlib.Path("."))
        with patch.object(session,"call",side_effect=LearningAssetContractError("CASE_EVAL_USER_WORK_ACTIVE")):
            session.serve(source,sink)
        sink.seek(0)
        self.assertEqual(transport.read_frame(sink)["error"],"CASE_EVAL_USER_WORK_ACTIVE")
        self.assertEqual(transport.read_frame(sink)["error"],"OWNER_DENIED")

    def test_exact_independent_reviewer_unavailable_is_distinct_from_denial(self):
        import subprocess
        from unittest.mock import Mock
        runner=Mock(return_value=subprocess.CompletedProcess([],1,b"",b"CASE_EVAL_INDEPENDENT_REVIEWER_UNAVAILABLE\n"))
        # Keep platform and fixed executable checks while avoiding real SSH.
        class FakePath:
            def __truediv__(self,part):return self
            def is_file(self):return True
            def __str__(self):return "fixture-ssh"
        fake_os=Mock(name="fixture_os")
        fake_os.name="nt"
        fake_os.environ={"WINDIR":"fixture"}
        with patch.object(transport,"os",fake_os),patch.object(transport,"Path",return_value=FakePath()):
            with self.assertRaisesRegex(LearningAssetContractError,"^CASE_EVAL_INDEPENDENT_REVIEWER_UNAVAILABLE$"):
                transport._read_dq_case_result({}, {},mode="evaluate",runner=runner)
            with self.assertRaisesRegex(LearningAssetContractError,"VERIFICATION_NOT_AVAILABLE"):
                transport._read_dq_case_result({}, {},mode="read",runner=runner)
            runner.return_value=subprocess.CompletedProcess([],1,b"",b"prefix CASE_EVAL_INDEPENDENT_REVIEWER_UNAVAILABLE\n")
            with self.assertRaisesRegex(LearningAssetContractError,"VERIFICATION_NOT_AVAILABLE"):
                transport._read_dq_case_result({}, {},mode="evaluate",runner=runner)
        source,sink=io.BytesIO(),io.BytesIO()
        transport.write_frame(source,{"schema":transport.SCHEMA,"state":"READY"})
        for op,args in (("evaluate_case_teacher_candidate",[{}]),("read_teacher_case_input",["m","a","d"])):
            transport.write_frame(source,{"schema":transport.SCHEMA,"id":"a"*32,"op":op,"args":args})
        source.seek(0)
        session=transport.CoreSession(pathlib.Path("."))
        with patch.object(session,"call",side_effect=LearningAssetContractError("CASE_EVAL_INDEPENDENT_REVIEWER_UNAVAILABLE")):
            session.serve(source,sink)
        sink.seek(0)
        self.assertEqual(transport.read_frame(sink)["error"],"CASE_EVAL_INDEPENDENT_REVIEWER_UNAVAILABLE")
        self.assertEqual(transport.read_frame(sink)["error"],"OWNER_DENIED")

    def test_explicit_missing_rubric_is_case_local(self):
        source,sink=io.BytesIO(),io.BytesIO()
        transport.write_frame(source,{"schema":transport.SCHEMA,"state":"READY"})
        for op,args in (("read_case_teacher_rubric",[{}]),("evaluate_case_teacher_candidate",[{}]),
                        ("register_teacher_candidate",[{}]),("read_teacher_case_input",["m","a","d"])):
            transport.write_frame(source,{"schema":transport.SCHEMA,"id":"a"*32,"op":op,"args":args})
        source.seek(0)
        session=transport.CoreSession(pathlib.Path("."))
        with patch.object(session,"call",side_effect=LearningAssetContractError("CASE_EVAL_RUBRIC_NOT_AVAILABLE")):
            session.serve(source,sink)
        sink.seek(0)
        self.assertEqual([transport.read_frame(sink)["error"] for _ in range(4)],
                         ["CASE_EVAL_RUBRIC_NOT_AVAILABLE"]*2+["OWNER_DENIED"]*2)

    def test_supervisor_reconnects_without_replaying_requests(self):
        from unittest.mock import Mock
        attempts=Mock(side_effect=[LearningAssetContractError("LEARNING_CORE_TRANSPORT_FAILED"),
                                   LearningAssetContractError("LEARNING_CORE_SESSION_CLOSED"),
                                   LearningAssetContractError("LEARNING_CORE_AUTHORITY_HASH_MISMATCH")])
        sleeps=[]
        with self.assertRaisesRegex(LearningAssetContractError,"AUTHORITY_HASH_MISMATCH"):
            transport.supervise(pathlib.Path("."),"a"*64,connect_once=attempts,
                                sleep=sleeps.append,clock=lambda:0)
        self.assertEqual(sleeps,[2,4])
        self.assertEqual(attempts.call_count,3)
        for call in attempts.call_args_list:
            self.assertEqual(call.args,(pathlib.Path("."),))
            self.assertEqual(call.kwargs,{"authority_sha256":"a"*64})

    def test_teacher_candidate_return_registers_only_candidate_and_is_idempotent(self):
        import hashlib,json,tempfile
        from learning_asset_store import register_teacher_candidate,get_original_review_batch
        h=lambda s:hashlib.sha256(s.encode()).hexdigest()
        rid="11111111-1111-1111-1111-111111111111"
        case="itc-javascript-"+rid;code="module.exports=(n,a,b)=>Math.max(a,Math.min(n,b));"
        unit={"candidate_sha256":h(code),"test_sha256":"b"*64}
        binding={"execution_unit":unit,"execution_unit_digest":"a"*64,**unit}
        receipt={**unit,"execution_unit_digest":"a"*64,"pass":True,"code":0,"timed_out":False,
                 "assertion_count":9,"verified_assertion_count":9}
        record={"schema":"debugai.interactive-teaching-kb-candidate/v1","id":rid,"topic":"javascript",
                "training_eligible":True,"verdict":"TEACHER_PASS","verification":"SANDBOX_PASS",
                "digest":"c"*64,"student_answer":{"code":code},"evidence_binding":binding,"sandbox_evidence":receipt}
        row={"schema":"debugai.teacher-training-candidate/v1","source_schema":record["schema"],
             "source_id":rid,"source_digest":record["digest"],"teacher_model":"deepseek/deepseek-v4.1-flash-1017",
             "student_model":"Qwen/Qwen3.5-4B","dataset_split":"sft","interactive_topic":"javascript",
             "interactive_verdict":"TEACHER_PASS","interactive_verification":"SANDBOX_PASS",
             "training_execution_allowed":False,"execution_authority":"NONE","provenance":"interactive_teaching_kb",
             "independent_check":"SANDBOX_BOUND","verification_status":"interactive_teaching_sandbox_pass",
             "case_id":case,"scenario_group":case,"scenario_family":"interactive:javascript",
             "execution_unit_digest":"a"*64,"student_execution_unit":unit,
             "messages":[{"role":"system","content":"fixture"},{"role":"user","content":json.dumps({"task":{"case_id":case,"instruction":"Implement a bounded function.","data_class":"SYNTHETIC_QUALIFICATION"}})},
                         {"role":"assistant","content":json.dumps({"correction":code})}]}
        raw=json.dumps(record);packet={"schema":"gace.dq.teacher-candidate-return/v1","record_json":raw,"record_sha256":h(raw),"row":row}
        with tempfile.TemporaryDirectory() as td:
            root=pathlib.Path(td)
            (root/"data").mkdir()
            first=register_teacher_candidate(root,packet)
            self.assertEqual(first["status"],"REGISTERED")
            self.assertFalse(first["training_execution_authorized"])
            second=register_teacher_candidate(root,packet)
            self.assertEqual(second["status"],"ALREADY_REGISTERED")
            self.assertEqual(first["asset_id"],second["asset_id"])
            review=get_original_review_batch(root,[first["asset_id"]])[0]
            self.assertEqual(set(review["review_input"]),{"instruction","context"})
            self.assertNotIn(code,str(review))
            # Source input authorization is purpose-specific; a candidate or a
            # local-only grant never supplies external teacher admission.
            from learning_asset_store import create_formal_owner_readers
            import time
            calls=[]
            now=int(time.time())
            def rights(binding):
                calls.append(binding)
                return {"schema":"gace.rights-confirmation.v1","binding":binding,
                        "receipt_id":"fixture-right","owner_id":"fixture-owner",
                        "evidence_sha256":"e"*64,"issued_at":now-10,
                        "expires_at":now+1000,"revocation_state":"not_revoked",
                        "decision":"allowed"}
            callbacks=dict(read_selection=lambda *_:None,read_rights=rights,
                read_verified_row=lambda *_:None,read_independent_dev=lambda *_:None,
                read_coverage_decision=lambda *_:None)
            session=transport.CoreSession(root,callbacks)
            model="Qwen/Qwen3.5-4B"
            args=[model,first["asset_id"],review["review_sha256"]]
            result=session.call("read_teacher_case_input",args)
            self.assertEqual(result["source"],review)
            self.assertEqual(len(calls),2)
            self.assertEqual(calls[0],calls[1])
            self.assertEqual(calls[0]["purpose"],"external_teacher_transmission")
            self.assertEqual(calls[0]["provider"],row["teacher_model"])
            self.assertFalse(result["paid_execution_authorized"])
            self.assertFalse(result["training_execution_authorized"])
            self.assertNotIn(code,str(result))
            from learning_asset_store import _dump,sha
            self.assertEqual(result["input_digest"],sha(_dump({k:v for k,v in result.items() if k!="input_digest"}).encode()))
            with self.assertRaisesRegex(LearningAssetContractError,"INPUT_SOURCE_CHANGED"):
                session.call("read_teacher_case_input",[model,first["asset_id"],"0"*64])
            def missing(binding):
                raise KeyError(binding["asset_id"])
            with self.assertRaisesRegex(LearningAssetContractError,"TRANSMISSION_RIGHT_NOT_FOUND"):
                transport.CoreSession(root,{**callbacks,"read_rights":missing}).call("read_teacher_case_input",args)
            def local_only(binding):
                result=rights(binding)
                result["binding"]={**binding,"purpose":"local_learning","provider":None}
                return result
            with self.assertRaisesRegex(LearningAssetContractError,"LEARNING_RIGHTS_BINDING_MISMATCH"):
                transport.CoreSession(root,{**callbacks,"read_rights":local_only}).call("read_teacher_case_input",args)
            n=[0]
            def revoked(binding):
                result=rights(binding);n[0]+=1
                if n[0]==2:result["revocation_state"]="revoked"
                return result
            with self.assertRaisesRegex(LearningAssetContractError,"INPUT_RIGHT_CHANGED"):
                transport.CoreSession(root,{**callbacks,"read_rights":revoked}).call("read_teacher_case_input",args)
            with self.assertRaisesRegex(LearningAssetContractError,"ROW_BINDING"):
                register_teacher_candidate(root,{**packet,"row":{**row,"training_execution_allowed":True}})
            with self.assertRaisesRegex(LearningAssetContractError,"SOURCE_HASH"):
                register_teacher_candidate(root,{**packet,"record_sha256":"0"*64})
            with patch.object(transport,"create_formal_owner_readers",return_value={}):
                session=transport.CoreSession(root,{})
                self.assertEqual(session.call("register_teacher_candidate",[packet])["status"],"ALREADY_REGISTERED")

    def test_general_case_teacher_return_requires_independent_owner_and_binds_formal_target(self):
        import tempfile,time,json
        from learning_asset_store import (_register_raw, _dump, sha, get_original_review_batch,
            _bind_case_teacher_formal_row, get_candidate)
        from learning_asset_original_intake import build_generic
        digest=lambda v:sha(_dump(v).encode())
        def hashed(v,k):return {**v,k:digest(v)}
        with tempfile.TemporaryDirectory() as td:
            root=pathlib.Path(td);(root/"data").mkdir()
            name="candidates/source.jsonl"
            raw=(_dump({"id":"efficiency-fixture","instruction":"Find the redundant operation in this example.",
                        "context":"An unrelated deterministic local fixture."})+"\n").encode()
            desc={name:{"role":"training_sft","source_id":"fixture-source","sha256":sha(raw),
                        "bytes":len(raw),"count":1,"lineage_sha256":[]}}
            bundle=build_generic("9.123",desc,{name:raw});_register_raw(root,bundle,sha(bundle))
            source=get_original_review_batch(root,["original-v9.123:efficiency-fixture"])[0]
            model="Qwen/Qwen3.5-4B"
            base={"asset_id":source["asset_id"],"case_id":source["case_id"],"review_sha256":source["review_sha256"],
                  "target_model":model,"prompt_sha256":"a"*64,"run_id":"fixture-run"}
            common={"data_class":"LOCAL_ONLY","teacher_called":False,"quality_status":"NOT_INDEPENDENTLY_VERIFIED",
                    "training_execution_authorized":False,"finish_reason":"stop",
                    "weight_identity":{"gate_model":"qwen35","status":"NOT_VERIFIED"}}
            initial=hashed({**common,"schema":"gace.ai-core.student-practice-result/v1","binding":base,
                            "answer":"Initial wrong answer"},"result_digest")
            guidance={"feedback":"The repeated action is unnecessary.","correction":"Remove the redundant operation.",
                      "verification_criteria":"Compare independent outputs."}
            rev={**base,"prompt_sha256":"b"*64,"baseline_result_digest":initial["result_digest"],
                 "case_teacher_effect_id":"case-teacher-"+digest(["case-guidance-v1",initial["result_digest"]]),
                 "case_teacher_guidance_digest":digest(guidance),"teacher_receipt_digest":"c"*64}
            revision=hashed({**common,"schema":"gace.ai-core.guided-student-practice/v1","binding":rev,
                             "case_specific_teacher_review":True,"answer":"Verified revised fixture answer"},"result_digest")
            packet=hashed({"schema":"gace.dq.teacher-candidate-return/v2","source":source,"initial":initial,
                           "teacher_guidance":guidance,"revision":revision,"data_class":"LOCAL_ONLY",
                           "training_execution_authorized":False,"external_transmission_authorized":False},"candidate_digest")
            now=int(time.time())
            def rights(binding):
                return {"schema":"gace.rights-confirmation.v1","binding":binding,"receipt_id":"fixture-local-right",
                        "owner_id":"fixture-owner","evidence_sha256":"d"*64,"issued_at":now-10,
                        "expires_at":now+1000,"revocation_state":"not_revoked","decision":"allowed"}
            proof=hashed({"schema":"gace.kb.case-teacher-verification/v1","candidate_digest":packet["candidate_digest"],
                          "source_review_sha256":source["review_sha256"],"revision_result_digest":revision["result_digest"],
                          "owner_id":"fixture-independent","method":"INDEPENDENT_EVALUATION","test_digest":"e"*64,
                          "evidence_sha256":"f"*64,"decision":"PASS"},"receipt_sha256")
            callbacks=dict(read_selection=lambda *_:None,read_rights=rights,read_verified_row=lambda *_:None,
                           read_independent_dev=lambda *_:None)
            with self.assertRaisesRegex(LearningAssetContractError,"VERIFIER_NOT_CONNECTED"):
                transport.CoreSession(root,callbacks).call("register_teacher_candidate",[packet])
            def verifier(value):
                self.assertEqual(value,packet)
                return proof
            session=transport.CoreSession(root,{**callbacks,"read_case_verification":verifier})
            with self.assertRaisesRegex(LearningAssetContractError,"PACKET_INVALID"):
                session.call("register_teacher_candidate",[{**packet,"teacher_guidance":{}}])
            denied=hashed({**{k:v for k,v in proof.items() if k!="receipt_sha256"},"decision":"FAIL"},"receipt_sha256")
            with self.assertRaisesRegex(LearningAssetContractError,"VERIFICATION_INVALID"):
                transport.CoreSession(root,{**callbacks,"read_case_verification":lambda _:denied}).call("register_teacher_candidate",[packet])
            self_proof=hashed({**{k:v for k,v in proof.items() if k!="receipt_sha256"},"owner_id":"deepseek"},"receipt_sha256")
            with self.assertRaisesRegex(LearningAssetContractError,"VERIFIER_NOT_INDEPENDENT"):
                transport.CoreSession(root,{**callbacks,"read_case_verification":lambda _:self_proof}).call("register_teacher_candidate",[packet])
            rubric=hashed({"schema":"gace.kb.case-evaluation-rubric/v1","source_review_sha256":source["review_sha256"],
                           "owner_id":proof["owner_id"],"method":"INDEPENDENT_EVALUATION","scope":"TEXT_ONLY",
                           "criteria":[{"id":"check","requirement":"Explain the redundant operation."}]},"rubric_digest")
            dq_proof=hashed({**{k:v for k,v in proof.items() if k!="receipt_sha256"},
                             "test_digest":rubric["rubric_digest"]},"receipt_sha256")
            connected=transport.CoreSession(root,{**callbacks,"read_case_rubric":lambda _:rubric})
            self.assertEqual(connected.call("read_case_teacher_rubric",[packet]),rubric)
            source_lookup={"schema":"gace.kb.case-rubric-source/v1","asset_id":source["asset_id"],
                           "target_model":model,"source_review_sha256":source["review_sha256"]}
            self.assertEqual(connected.call("read_case_teacher_rubric",[source_lookup]),rubric)
            absent=transport.CoreSession(root,{**callbacks,"read_case_rubric":lambda _:None})
            with self.assertRaisesRegex(LearningAssetContractError,"CASE_EVAL_RUBRIC_NOT_AVAILABLE"):
                absent.call("read_case_teacher_rubric",[source_lookup])
            with patch.object(transport,"evaluate_dq_case_candidate") as unused:
                with self.assertRaisesRegex(LearningAssetContractError,"CASE_EVAL_RUBRIC_NOT_AVAILABLE"):
                    absent.call("evaluate_case_teacher_candidate",[packet])
                unused.assert_not_called()
            exact=hashed({**{k:v for k,v in rubric.items() if k!="rubric_digest"},
                "criteria":[{"id":"exact_answer_sha256","requirement":"canonical-json-sha256:"+digest("Reference answer")}]},
                "rubric_digest")
            exact_session=transport.CoreSession(root,{**callbacks,"read_case_rubric":lambda _:exact})
            self.assertEqual(exact_session.call("read_case_teacher_rubric",[packet]),exact)
            for criteria in ([{"id":"exact_answer_sha256","requirement":"not a digest"}],
                             exact["criteria"]+rubric["criteria"]):
                malformed=hashed({**{k:v for k,v in rubric.items() if k!="rubric_digest"},
                    "criteria":criteria},"rubric_digest")
                with self.assertRaisesRegex(LearningAssetContractError,"RUBRIC_INVALID"):
                    transport.CoreSession(root,{**callbacks,"read_case_rubric":lambda _:malformed}).call(
                        "read_case_teacher_rubric",[packet])
            for invalid in ({**source_lookup,"source_review_sha256":"0"*64},
                            {**source_lookup,"training_execution_authorized":True}):
                with self.assertRaises(LearningAssetContractError):
                    connected.call("read_case_teacher_rubric",[invalid])
            with self.assertRaisesRegex(LearningAssetContractError,"RIGHTS"):
                transport.CoreSession(root,{**callbacks,"read_rights":lambda b:{**rights(b),"decision":"denied"},
                    "read_case_rubric":lambda _:rubric}).call("read_case_teacher_rubric",[source_lookup])
            # Source lookup must never be accepted as an independently
            # verified candidate or an instruction to register one.
            with self.assertRaisesRegex(LearningAssetContractError,"RETURN_INVALID"):
                connected.call("register_teacher_candidate",[source_lookup])
            rejected=hashed({**{k:v for k,v in dq_proof.items() if k!="receipt_sha256"},
                             "decision":"FAIL"},"receipt_sha256")
            feedback=hashed({"schema":"gace.dq.case-revision-feedback/v1","proof":rejected,
                "reviewer_verdict":"REJECT","reviewer_decision":"REVISE",
                "criteria":[{**rubric["criteria"][0],"status":"FAIL"}],
                "data_class":"LOCAL_ONLY","paid_execution_authorized":False,
                "training_execution_authorized":False,"external_transmission_authorized":False},"feedback_digest")
            for outcome in (dq_proof,rejected):
                with patch.object(transport,"evaluate_dq_case_candidate",return_value=outcome) as dq:
                    self.assertEqual(connected.call("evaluate_case_teacher_candidate",[packet]),outcome)
                    dq.assert_called_once_with(packet,rubric)
            # An explicit independent owner's saved evidence is the same
            # source at evaluation and registration. No model invocation.
            from unittest.mock import Mock
            independent=Mock(return_value=dq_proof)
            pinned=transport.CoreSession(root,{**callbacks,"read_case_rubric":lambda _:rubric,
                                             "read_case_verification":independent})
            with patch.object(transport,"evaluate_dq_case_candidate") as unused:
                self.assertEqual(pinned.call("evaluate_case_teacher_candidate",[packet]),dq_proof)
                independent.assert_called_once_with(packet)
                independent.return_value=rejected
                self.assertEqual(pinned.call("evaluate_case_teacher_candidate",[packet]),rejected)
                independent.return_value=proof
                with self.assertRaisesRegex(LearningAssetContractError,"RUBRIC_CHANGED"):
                    pinned.call("evaluate_case_teacher_candidate",[packet])
                # Registration must bind the same configured rubric as evaluation.
                with self.assertRaisesRegex(LearningAssetContractError,"RUBRIC_CHANGED"):
                    pinned.call("register_teacher_candidate",[packet])
                independent.return_value=dq_proof
                changed_rubric=Mock(side_effect=[rubric,exact])
                changed=transport.CoreSession(root,{**callbacks,"read_case_rubric":changed_rubric,
                                                  "read_case_verification":independent})
                with self.assertRaisesRegex(LearningAssetContractError,"RUBRIC_CHANGED"):
                    changed.call("register_teacher_candidate",[packet])
                independent.return_value={"decision":"PASS"}
                with self.assertRaises(LearningAssetContractError):
                    pinned.call("evaluate_case_teacher_candidate",[packet])
                independent.side_effect=LearningAssetContractError("VERIFICATION_NOT_AVAILABLE")
                with self.assertRaisesRegex(LearningAssetContractError,"VERIFICATION_NOT_AVAILABLE"):
                    pinned.call("evaluate_case_teacher_candidate",[packet])
                unused.assert_not_called()
            with patch.object(transport,"evaluate_dq_case_candidate",return_value={"decision":"PASS"}):
                with self.assertRaises(LearningAssetContractError):
                    connected.call("evaluate_case_teacher_candidate",[packet])
            with patch.object(transport,"read_dq_case_feedback",return_value=feedback) as dq:
                self.assertEqual(connected.call("read_case_teacher_feedback",[packet]),feedback)
                dq.assert_called_once_with(packet,rubric)
            def modify(**kw):
                return hashed({**{k:v for k,v in feedback.items() if k!="feedback_digest"},**kw},"feedback_digest")
            for wrong in (modify(proof=dq_proof),modify(paid_execution_authorized=True),
                          modify(criteria=[{**feedback["criteria"][0],"requirement":"Different requirement."}]),
                          modify(proof=hashed({**{k:v for k,v in rejected.items() if k!="receipt_sha256"},
                                                 "candidate_digest":"0"*64},"receipt_sha256"))):
                with patch.object(transport,"read_dq_case_feedback",return_value=wrong):
                    with self.assertRaises(LearningAssetContractError):
                        connected.call("read_case_teacher_feedback",[packet])
            # FAIL may guide correction but must never register as training evidence.
            with patch.object(transport,"read_dq_case_verification",return_value=rejected):
                with self.assertRaisesRegex(LearningAssetContractError,"VERIFICATION_INVALID"):
                    connected.call("register_teacher_candidate",[packet])
            with patch.object(transport,"read_dq_case_verification",return_value=dq_proof) as dq:
                returned=connected.call("register_teacher_candidate",[packet])
                dq.assert_called_once_with(packet,rubric)
            self.assertEqual(returned["verification_receipt_sha256"],dq_proof["receipt_sha256"])
            # Matching pinned-owner proof is reusable for registration as well.
            independent.side_effect=None
            independent.return_value=dq_proof
            self.assertEqual(pinned.call("register_teacher_candidate",[packet])["status"],"ALREADY_REGISTERED")
            # Same candidate cannot silently change its independent proof.
            with self.assertRaisesRegex(LearningAssetContractError,"VERSION_CONFLICT"):
                session.call("register_teacher_candidate",[packet])
            session=connected;proof=dq_proof
            with patch.object(transport,"read_dq_case_verification",return_value=proof):
                first=session.call("register_teacher_candidate",[packet])
            self.assertEqual(first["status"],"ALREADY_REGISTERED")
            self.assertEqual(first["verification_receipt_sha256"],proof["receipt_sha256"])
            self.assertFalse(first["training_execution_authorized"])
            with patch.object(transport,"read_dq_case_verification",return_value=proof):
                again=session.call("register_teacher_candidate",[packet])
            self.assertEqual(again["status"],"ALREADY_REGISTERED")
            self.assertEqual(first["asset_id"],again["asset_id"])
            review=get_original_review_batch(root,[first["asset_id"]])[0]
            self.assertEqual(review["review_input"],source["review_input"])
            self.assertNotIn(revision["answer"],str(review))
            stored=get_candidate(root,first["asset_id"],include_local_review_payload=True)
            row={"record_kind":"NATURAL_DIALOGUE","teacher_model":"deepseek/deepseek-v4.1-flash-1017","student_model":model,
                 "attempt_digest":revision["result_digest"],"candidate_digest":packet["candidate_digest"],
                 "test_digest":proof["test_digest"],"evidence_digest":proof["evidence_sha256"],
                 "messages":[{"role":"system","content":"Solve the problem"},
                             {"role":"user","content":_dump(source["review_input"])},
                             {"role":"assistant","content":revision["answer"]}],"assistant_targets":[2]}
            _bind_case_teacher_formal_row(stored,row)
            from learning_asset_store import project_case_teacher_formal_row, read_authorized_verified_batch
            from learning_asset_contract import rights_readback_binding
            metadata=stored["metadata"]
            binding=rights_readback_binding(metadata,purpose="local_learning",target_model=model)
            context={"source_binding":binding,"review_sha256":review["review_sha256"],
                     "dataset_version":"teacher-fixture-v1","policy_revision":"fixture-policy",
                     "evaluation_snapshot_sha256":"a"*64,"rights_decision_ref":"fixture-local-right"}
            fmt={"record_kind":"NATURAL_DIALOGUE","system":"Solve the problem","purpose":"G1",
                 "base_revision":"a"*40,"tokenizer_sha256":"b"*64,"template_sha256":"c"*64}
            projected=project_case_teacher_formal_row(stored,context,fmt)
            self.assertEqual(projected["messages"],row["messages"])
            self.assertEqual(projected["assistant_targets"],[2])
            self.assertEqual(projected["example_digest"],digest({k:v for k,v in projected.items() if k!="example_digest"}))
            _bind_case_teacher_formal_row(stored,projected)
            formal_proof=hashed({"schema":"gace.kb.independent-training-readback.v1","binding":context,
                 "owner_id":proof["owner_id"],"family_id":"teacher-fixture-family","example_digest":projected["example_digest"],
                 "evidence_sha256":proof["evidence_sha256"],"decision":"PASS"},"receipt_sha256")
            def normalize(rows,target):
                self.assertEqual(rows,[projected]);self.assertEqual(target,model)
                return [[projected["case_id"],projected["example_digest"],projected["messages"],{"targets":[2]}]]
            def formal(result):
                return read_authorized_verified_batch(root,dataset_version=context["dataset_version"],
                    asset_ids=[first["asset_id"]],target_model=model,
                    evaluation_snapshot_sha256=context["evaluation_snapshot_sha256"],policy_revision=context["policy_revision"],
                    read_rights=rights,read_verified_row=lambda c,r:result,normalize_rows=normalize,teacher_only=True)
            with self.assertRaisesRegex(LearningAssetContractError,"TRAINER_BINDING_MISMATCH"):
                formal({"model_format":{**fmt,"system":"Changed task format"},"receipt":formal_proof})
            with self.assertRaisesRegex(LearningAssetContractError,"VERIFICATION_INVALID"):
                formal({"model_format":fmt,"receipt":{**formal_proof,"decision":"FAIL"}})
            self.assertEqual(formal({"model_format":fmt,"receipt":formal_proof})["rows"],[projected])
            self.assertEqual(formal({"row":projected,"receipt":formal_proof})["rows"],[projected])
            with self.assertRaisesRegex(LearningAssetContractError,"FORMAL_BINDING"):
                _bind_case_teacher_formal_row(stored,{**row,"record_kind":"MULTI_TURN","messages":[*row["messages"][:2],{"role":"assistant","content":"Unverified answer"},{"role":"user","content":"Unrelated guidance"},row["messages"][-1]],"assistant_targets":[4]})
            # A later verified round keeps the original task and initial
            # answer, but has its own settled effect and immutable identity.
            lineage={"parent_effect_id":rev["case_teacher_effect_id"],"parent_receipt_digest":rev["teacher_receipt_digest"],
                     "parent_candidate_digest":packet["candidate_digest"],"parent_revision_result_digest":revision["result_digest"],
                     "feedback_digest":feedback["feedback_digest"]}
            rev2={**rev,"recoach":lineage,"case_teacher_effect_id":"case-teacher-"+digest(["case-guidance-v2",initial["result_digest"],lineage]),
                  "teacher_receipt_digest":"1"*64}
            revision2=hashed({**{k:v for k,v in revision.items() if k!="result_digest"},"binding":rev2,
                             "answer":"Verified second-round answer"},"result_digest")
            packet2=hashed({**{k:v for k,v in packet.items() if k!="candidate_digest"},"revision":revision2},"candidate_digest")
            proof2=hashed({**{k:v for k,v in proof.items() if k!="receipt_sha256"},
                         "candidate_digest":packet2["candidate_digest"],"revision_result_digest":revision2["result_digest"]},"receipt_sha256")
            self.assertEqual(connected.call("read_case_teacher_rubric",[packet2]),rubric)
            with patch.object(transport,"read_dq_case_verification",return_value=proof2):
                returned2=connected.call("register_teacher_candidate",[packet2])
            self.assertNotEqual(returned2["asset_id"],first["asset_id"])
            self.assertFalse(returned2["training_execution_authorized"])
            # Formal replay can retain both teacher candidates. Its teaching
            # view must contain the actual original exercise only.
            from learning_asset_store import _read_rights_bound_practice
            ids=[source["asset_id"],first["asset_id"],returned2["asset_id"]]
            originals,_=_read_rights_bound_practice(root,ids,model,rights,original_exercises_only=True)
            self.assertEqual(originals,[source])
            self.assertEqual(len(_read_rights_bound_practice(root,ids,model,rights)[0]),3)
            self.assertIsNotNone(get_candidate(root,first["asset_id"]))
            self.assertIsNotNone(get_candidate(root,returned2["asset_id"]))
            wrong2=hashed({**{k:v for k,v in revision2.items() if k!="result_digest"},
                           "binding":{**rev2,"recoach":{**lineage,"feedback_digest":"0"*64}}},"result_digest")
            with self.assertRaisesRegex(LearningAssetContractError,"TRAJECTORY_BINDING"):
                connected.call("read_case_teacher_rubric",[hashed({**{k:v for k,v in packet2.items() if k!="candidate_digest"},
                                                                 "revision":wrong2},"candidate_digest")])
            with self.assertRaisesRegex(LearningAssetContractError,"FORMAL_BINDING"):
                _bind_case_teacher_formal_row(stored,{**row,"teacher_model":None})
            with self.assertRaisesRegex(LearningAssetContractError,"FORMAL_BINDING"):
                _bind_case_teacher_formal_row(stored,{**row,"messages":[*row["messages"][:2],
                                                {"role":"assistant","content":initial["answer"]}]})

    def test_supervisor_stops_after_five_short_failures(self):
        from unittest.mock import Mock
        attempts=Mock(side_effect=LearningAssetContractError("LEARNING_CORE_SESSION_NOT_READY"))
        sleeps=[]
        with self.assertRaisesRegex(LearningAssetContractError,"RECONNECT_EXHAUSTED"):
            transport.supervise(pathlib.Path("."),"a"*64,connect_once=attempts,sleep=sleeps.append,clock=lambda:0)
        self.assertEqual(attempts.call_count,5)
        self.assertEqual(sleeps,[2,4,8,16])

    def test_owner_startup_unavailable_reconnects_without_rpc(self):
        from unittest.mock import Mock
        code = "TRAINING_KB_SESSION_UNAVAILABLE"
        source, sink = io.BytesIO(), io.BytesIO()
        transport.write_frame(source, {"schema": transport.SCHEMA,
            "state": "REJECTED", "error": code})
        source.seek(0)
        session = transport.CoreSession(pathlib.Path("."))
        with patch.object(session, "call") as rpc:
            with self.assertRaisesRegex(LearningAssetContractError, "^"+code+"$"):
                session.serve(source, sink)
            rpc.assert_not_called()
        self.assertEqual(sink.getvalue(), b"")
        attempts = Mock(side_effect=[LearningAssetContractError(code),
                                     LearningAssetContractError("LEARNING_CORE_AUTHORITY_HASH_MISMATCH")])
        sleeps = []
        with self.assertRaisesRegex(LearningAssetContractError, "AUTHORITY_HASH_MISMATCH"):
            transport.supervise(pathlib.Path("."), "a"*64, connect_once=attempts,
                                sleep=sleeps.append, clock=lambda:0)
        self.assertEqual(sleeps, [2])
        self.assertEqual(attempts.call_count, 2)
        for call in attempts.call_args_list:
            self.assertEqual(call.kwargs, {"authority_sha256": "a"*64})

    def test_owner_rejection_does_not_trigger_retry(self):
        from unittest.mock import Mock
        for code in ("TRAINING_KB_SESSION_ALREADY_CONNECTED","TRAINING_KB_SESSION_NOT_CONFIGURED",
                     "TRAINING_OWNER_PEER_INVALID","TRAINING_OWNER_PROTOCOL_INVALID"):
            source=io.BytesIO()
            transport.write_frame(source,{"schema":transport.SCHEMA,"state":"REJECTED","error":code})
            source.seek(0)
            with self.assertRaisesRegex(LearningAssetContractError,code):
                transport.CoreSession(pathlib.Path(".")).serve(source,io.BytesIO())
            attempts=Mock(side_effect=LearningAssetContractError(code))
            sleeps=[]
            with self.assertRaisesRegex(LearningAssetContractError,code):
                transport.supervise(pathlib.Path("."),"a"*64,connect_once=attempts,sleep=sleeps.append,clock=lambda:0)
            self.assertEqual(attempts.call_count,1)
            self.assertEqual(sleeps,[])

    def test_eof_before_ready_is_reconnectable(self):
        with self.assertRaisesRegex(LearningAssetContractError,"SESSION_NOT_READY"):
            transport.CoreSession(pathlib.Path(".")).serve(io.BytesIO(),io.BytesIO())

    def test_frame_roundtrip_and_denial(self):
        source=io.BytesIO()
        transport.write_frame(source,{"schema":transport.SCHEMA,"state":"READY"})
        for op,args,ident in (("probe",[],"1"*32),("read_kb_consumption",[{}],"2"*32)):
            transport.write_frame(source,{"schema":transport.SCHEMA,"id":ident,"op":op,"args":args})
        source.seek(0);sink=io.BytesIO()
        transport.CoreSession(pathlib.Path(".")).serve(source,sink)
        sink.seek(0)
        self.assertTrue(transport.read_frame(sink)["ok"])
        self.assertEqual(transport.read_frame(sink)["error"],"OWNER_DENIED")


if __name__=="__main__":unittest.main()
