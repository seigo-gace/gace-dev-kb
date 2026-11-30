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
