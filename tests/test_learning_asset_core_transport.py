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
