import json,pathlib,sys,unittest
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
from learning_asset_decision_dev import build_candidate
from learning_asset_public_intake import encoded
from learning_asset_original_intake import sha

class DecisionDevCandidateTests(unittest.TestCase):
    def test_independent_executable_gold_and_private_candidate_contract(self):
        candidate=build_candidate(14793)
        self.assertEqual(len(candidate["rows"]),30)
        self.assertEqual(len(set(candidate["families"])),30)
        self.assertEqual(candidate["rows_sha256"],sha(encoded(candidate["rows"])))
        kinds={}
        for case,identity,messages in candidate["rows"]:
            self.assertEqual(identity,sha(encoded(messages)))
            self.assertEqual([m["role"] for m in messages],["system","user","assistant"])
            q=json.loads(messages[1]["content"]);a=json.loads(messages[2]["content"])["answer"]
            kinds[q["kind"]]=kinds.get(q["kind"],0)+1
            value=("true" if a else "false") if type(a) is bool else str(a)
            self.assertIn(value,q["options"])
            if q["kind"]=="choice":
                self.assertEqual(len(q["options"]),4)
                decoded=[json.loads(option) for option in q["options"]]
                self.assertEqual(len(set(q["options"])),4)
                self.assertTrue(all(type(option) is type(json.loads(a)) for option in decoded))
        self.assertEqual(kinds,{"choice":10,"noul":10,"score":10})
        self.assertFalse(candidate["semantic_verified"])
        self.assertFalse(candidate["rights_granted"])
        self.assertFalse(candidate["execution_authorized"])
