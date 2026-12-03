import sys,unittest,pathlib
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
from learning_asset_store import compose_direct_native_owner,sha,_dump
from learning_asset_public_intake import NATIVE_TEACHER_SOURCES
class DirectNativeOwnerTests(unittest.TestCase):
    def test_existing_owner_selection_from_file_ranges(self):
        model="Qwen/Qwen3.5-4B";repo,(rev,file)=next(iter(NATIVE_TEACHER_SOURCES.items()))
        rows=[["dev","a"*64,[{"role":"user","content":"dev"}]]]
        dd=sha(_dump(rows).encode())
        legacy={"read_selection":lambda r:{"legacy":True},"read_rights":lambda b:None,
                "read_independent_dev":lambda version,digest:{"dataset_version":version,"purpose":"DEV",
                    "rows_sha256":dd,"rows":rows,"evaluation_snapshot_sha256":"b"*64}}
        owner=compose_direct_native_owner(None,legacy,sources=[{"repo":repo,"revision":rev,"file":file,"file_sha256":"c"*64,"row_count":3}],
          model_plans=[{"target_model":model,"dev_holdout_digest":dd,"memory_reservation_bytes":24*1024**3}],
          batch_size=2,dev_versions={model:"old-dev"},checkpoint_manifests={model:"d"*64})
        queue=owner["read_native_training_queue"]()
        self.assertEqual(len(queue),2)
        for item in queue:
            v=item["dataset_version"];req={"dataset_version":v,"target_model":model,"dev_holdout_digest":dd}
            self.assertIn("direct_source",owner["read_selection"](req))
            self.assertEqual(owner["read_independent_dev"](v,dd)["rows"],rows)
        self.assertIs(owner["read_rights"],legacy["read_rights"])
        self.assertEqual(owner["read_selection"]({"dataset_version":"legacy"}),{"legacy":True})
