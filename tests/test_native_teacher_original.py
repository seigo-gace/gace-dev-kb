"""Native original reader: no text edits or derived files."""
import csv
import gzip
import json
import pathlib
import sys
import tempfile
import unittest
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))
import learning_asset_public_intake as public
from learning_asset_contract import LearningAssetContractError


class NativeTeacherTests(unittest.TestCase):
    def test_direct_original_formats(self):
        q, a = "  問題\r\nコード\n", "\n<think>思考</think>\n答え  \n"
        model = "deepseek-original-declared"
        records = [
            {"user": q, "assistant": a, "model": model},
            {"input": q, "output": a, "conversations": [
                {"from": "user", "value": q}, {"from": "assistant", "value": a}],
             "meta": {"teacher_model": model}},
            {"split": "train", "prompt": [{"role": "user", "content": q}],
             "completion": [{"role": "assistant", "content": a,
                             "reasoning_content": "  元の思考\n",
                             "tool_calls": [{"id": "x", "function": {"arguments": "{}"}}]}],
             "teacher_model": model},
        ]
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            for (repo, (rev, file)), row in zip(public.NATIVE_TEACHER_SOURCES.items(), records):
                source = root / repo.split("/")[0] / file
                source.parent.mkdir(parents=True)
                if file.endswith(".csv"):
                    with source.open("w", encoding="utf-8", newline="") as f:
                        w = csv.DictWriter(f, fieldnames=list(row))
                        w.writeheader()
                        w.writerow(row)
                elif file.endswith(".gz"):
                    with gzip.open(source, "wt", encoding="utf-8") as f:
                        f.write(json.dumps(row, ensure_ascii=False) + "\n")
                else:
                    source.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
                before = source.read_bytes()
                kwargs = dict(repo=repo, revision=rev, source_file=file, expected_sha=public.file_sha(source))
                files_before = sorted(root.rglob("*"))
                result = public.read_native_teacher_pairs(source, **kwargs)
                self.assertEqual(result[0]["original"], row)
                self.assertEqual(result[0]["payload"]["teacher_model"], model)
                if "messages" in result[0]["payload"]:
                    self.assertEqual([m["content"] for m in result[0]["payload"]["messages"]], [q, a])
                else:
                    self.assertEqual(result[0]["payload"]["completion"], row["completion"])
                    self.assertEqual(result[0]["payload"]["prompt"], row["prompt"])
                self.assertEqual(public.read_native_teacher_pairs(source, start=1, **kwargs), [])
                self.assertEqual(source.read_bytes(), before)
                self.assertEqual(sorted(root.rglob("*")), files_before)
                with self.assertRaises(LearningAssetContractError):
                    public.read_native_teacher_pairs(source, **{**kwargs, "expected_sha": "0"*64})

    def test_conflicting_representations_are_not_rewritten(self):
        row = {"input": "q", "output": "full answer", "conversations": [
            {"from": "user", "value": "q"}, {"from": "assistant", "value": "short"}],
            "meta": {"teacher_model": "deepseek"}}
        with self.assertRaisesRegex(LearningAssetContractError, "REPRESENTATION_CONFLICT"):
            public.native_teacher_payload("Jackrong/DeepSeek-V4-Distill-8000x", row)


if __name__ == "__main__":
    unittest.main()
