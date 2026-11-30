"""Formal snapshot preparation uses exactly the existing owner verification path."""
import pathlib,sys,unittest
from unittest.mock import patch
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
import learning_asset_store as s
from learning_asset_contract import LearningAssetContractError

class PrepareTests(unittest.TestCase):
    def test_prepare_uses_owner_selected_snapshot_before_job_digest_exists(self):
        version="formal-v1"; model="Qwen/Qwen3.5-4B"; rows=[["case-eval","a"*64,[]]]
        dev_digest=s.sha(s._dump(rows).encode())
        # Actual DEV validation rejects bad row digests; use valid fixture structure.
        rows=[["case-eval",s.sha(s._dump([]).encode()),[]]]
        dev_digest=s.sha(s._dump(rows).encode())
        selection={"dataset_version":version,"asset_ids":["id1"],"target_model":model,
                   "evaluation_snapshot_sha256":"b"*64,"policy_revision":"current"}
        receipt={"schema":"gace.kb.independent-dev/v1","purpose":"DEV","dataset_version":version,
                 "evaluation_snapshot_sha256":"b"*64,"rows_sha256":dev_digest,"rows":rows,"owner_id":"independent"}
        batch={"dataset_version":version,"dataset_digest":"c"*64,"rights_receipt_sha256":"d"*64,"rows":[{}]}
        calls=[]
        def select(req):
            calls.append(req)
            return selection
        readers=s.create_formal_owner_readers(pathlib.Path("."),read_selection=select,
            read_rights=lambda *_:None,read_verified_row=lambda *_:None,normalize_rows=lambda *_:None,
            read_owner_consumption=lambda *_:None,read_independent_dev=lambda *_:receipt)
        with patch.object(s,"read_authorized_verified_batch",return_value=batch) as verified, \
             patch.object(s,"_connect") as db,patch.object(s,"_formal_snapshot",return_value={"evaluation_snapshot_sha256":"b"*64,"dev_holdout_digest":dev_digest}):
            result=readers["prepare_formal_batch"](version,model,dev_digest)
            self.assertEqual(result,{"batch":batch,"dev_rows":rows})
            self.assertEqual(verified.call_count,1)
            self.assertEqual(verified.call_args.kwargs["dev_holdout_digest"],dev_digest)
            # A mismatched DEV digest must fail before creating a snapshot.
            verified.reset_mock()
            with self.assertRaisesRegex(LearningAssetContractError,"DEV_BINDING"):
                readers["prepare_formal_batch"](version,model,"e"*64)
            verified.assert_not_called()
            self.assertEqual(calls[:2],[{"dataset_version":version,"target_model":model,"dev_holdout_digest":dev_digest}]*2)
            job={"packet_digest":"a"*64,"binding_sha256":"a"*64,"dataset_version":version,
                 "dataset_digest":"c"*64,"dev_holdout_digest":"e"*64,"checkpoint_manifest_sha256":"a"*64,
                 "memory_reservation_bytes":1,"params":{},"rights_receipt_sha256":"d"*64}
            selection["packet_digest"]=job["packet_digest"]
            with self.assertRaisesRegex(LearningAssetContractError,"DEV_BINDING"):
                readers["read_authorized_verified_batch"](job)
            verified.assert_not_called()
            job["dev_holdout_digest"]=dev_digest
            self.assertEqual(readers["read_authorized_verified_batch"](job),batch)
            selection.pop("packet_digest")
        selection["target_model"]="other"
        with self.assertRaisesRegex(LearningAssetContractError,"SELECTION_MISMATCH"):
            readers["prepare_formal_batch"](version,model,dev_digest)

if __name__=="__main__":unittest.main()
