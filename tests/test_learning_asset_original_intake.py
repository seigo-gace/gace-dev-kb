"""Legacy original intake: deterministic packaging and no re-compression on inspect."""
import io
import json
import pathlib
import sys
import unittest
import zipfile
from unittest.mock import patch
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
import learning_asset_original_intake as intake
import learning_asset_store as store
from learning_asset_contract import LearningAssetContractError

class OriginalIntakeTests(unittest.TestCase):
    def setUp(self):
        roles={1:"training_sft",2:"training_preference",3:"training_recovery",4:"evaluation",5:"sources"}
        self.originals={i:(json.dumps({"id":f"fixture-{i}","instruction":f"unique fixture {i}"})+"\n").encode() for i in roles}
        # Synthetic fixture only. Production pins are never modified.
        self.addCleanup(patch.stopall)
        patch.object(intake,"EXPECTED",{i:(r,1,intake.sha(self.originals[i])) for i,r in roles.items()}).start()
    def test_build_deterministic_and_inspect_without_build(self):
        raw=intake.build(self.originals)
        self.assertEqual(raw,intake.build(self.originals))
        with patch.object(intake,"build",side_effect=AssertionError("unexpected recompression")):
            manifest,records=intake.inspect(raw,intake.sha(raw))
        self.assertEqual(len(records),4)
        self.assertEqual(manifest["counts"]["evaluation"],1)
    def test_recognized_original_validator_keyerror_is_not_reparsed(self):
        raw=intake.build(self.originals)
        with patch.object(intake,"inspect",side_effect=KeyError("fixture_missing_field")), patch.object(store,"_inspect_audited_bundle") as legacy:
            with self.assertRaises(KeyError) as failure:
                store.inspect_bundle(raw,intake.sha(raw))
            self.assertEqual(failure.exception.args,("fixture_missing_field",))
            legacy.assert_not_called()

    def test_recognized_original_validates_with_existing_store_entry(self):
        raw=intake.build(self.originals)
        self.assertEqual(store.inspect_bundle(raw,intake.sha(raw)),intake.inspect(raw,intake.sha(raw)))

    def test_manifest_tamper_rejected_even_with_matching_archive_hash(self):
        raw=intake.build(self.originals)
        out=io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(raw)) as z, zipfile.ZipFile(out,"w",zipfile.ZIP_DEFLATED) as dst:
            for name in z.namelist():
                content=z.read(name)
                if name=="dataset_manifest.json":
                    manifest=json.loads(content)
                    manifest["counts"]["sft"]+=1
                    content=json.dumps(manifest,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()
                dst.writestr(name,content)
        altered=out.getvalue()
        with self.assertRaisesRegex(LearningAssetContractError,"ORIGINAL_REBUILD_MISMATCH"):
            intake.inspect(altered,intake.sha(altered))

if __name__=="__main__":
    unittest.main()
