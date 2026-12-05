import json,pathlib,sys,unittest
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
from learning_asset_decision_dev import build_candidate, screen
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

    def test_screen_rejects_unbound_candidate_before_reading_originals(self):
        import copy
        original=build_candidate(14793)
        cases=[]
        changed=copy.deepcopy(original);changed["rows"][0][2][1]["content"]="{}";cases.append(changed)
        changed=copy.deepcopy(original);changed["families"][1]=changed["families"][0];cases.append(changed)
        changed=copy.deepcopy(original);changed["families"][1]="unrelated-family";cases.append(changed)
        changed=copy.deepcopy(original);changed["rows"][0][1]="0"*64;changed["rows_sha256"]=sha(encoded(changed["rows"]));cases.append(changed)
        changed=copy.deepcopy(original);changed["rows"][1][0]=changed["rows"][0][0];changed["rows_sha256"]=sha(encoded(changed["rows"]));cases.append(changed)
        for candidate in cases:
            with self.assertRaisesRegex(ValueError,"DECISION_DEV_CANDIDATE_BINDING"):
                screen(candidate,None)

    def test_screen_rejects_rehashed_forged_gold_before_reading_originals(self):
        candidate=build_candidate(14793)
        row=candidate["rows"][0]
        query=json.loads(row[2][1]["content"])
        answer=json.loads(row[2][2]["content"])["answer"]
        wrong=next(option for option in query["options"] if option!=answer)
        row[2][2]["content"]=encoded({"answer":wrong}).decode()
        row[1]=sha(encoded(row[2]))
        candidate["rows_sha256"]=sha(encoded(candidate["rows"]))
        with self.assertRaisesRegex(ValueError,"DECISION_DEV_CANDIDATE_BINDING"):
            screen(candidate,None)
