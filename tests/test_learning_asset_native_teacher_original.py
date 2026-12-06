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

    def test_csv_logical_offsets_preserve_bom_quotes_multiline_and_blank_records(self):
        repo="Banaxi-Tech/Deepseek-V4-Reasoning-Code-2500"
        rev,file=public.NATIVE_TEACHER_SOURCES[repo]
        with tempfile.TemporaryDirectory() as d:
            source=pathlib.Path(d)/file
            rows=[{"user":f'  問題{i},"quoted"\n',"assistant":f'\r\n<think>思考{i}</think>\n答え  ',"model":"deepseek"} for i in range(12)]
            with source.open("w",encoding="utf-8-sig",newline="") as stream:
                writer=csv.DictWriter(stream,fieldnames=list(rows[0]));writer.writeheader()
                for i,row in enumerate(rows):
                    writer.writerow(row)
                    if i==4:stream.write("\r\n")
            before=source.read_bytes()
            with source.open("r",encoding="utf-8-sig",newline="") as stream:
                self.assertEqual(list(csv.DictReader(stream)),rows)
            args=dict(repo=repo,revision=rev,source_file=file,expected_sha=public.file_sha(source))
            public.native_csv_offsets.cache_clear()
            self.assertEqual([x["original"] for x in public.read_native_teacher_pairs(source,start=3,limit=4,**args)],rows[3:7])
            hit=public.native_csv_offsets.cache_info().hits
            chosen=public.read_native_teacher_pairs(source,indices=[11,2,6],**args)
            self.assertEqual([x["original"] for x in chosen],[rows[i] for i in (2,6,11)])
            self.assertEqual([x["source_locator"]["row_index"] for x in chosen],[2,6,11])
            self.assertEqual(public.native_csv_offsets.cache_info().hits,hit+1)
            self.assertEqual(source.read_bytes(),before)
            source.write_bytes(before.replace(b"deepseek",b"deepseEk",1))
            with self.assertRaisesRegex(LearningAssetContractError,"SOURCE_HASH_MISMATCH"):
                public.read_native_teacher_pairs(source,**args)

    def test_existing_teacher_jsonl_uses_verified_offsets_and_preserves_original(self):
        repo="Jackrong/DeepSeek-V4-Distill-8000x"
        rev,file=public.NATIVE_TEACHER_SOURCES[repo]
        with tempfile.TemporaryDirectory() as d:
            source=pathlib.Path(d)/file
            source.parent.mkdir()
            rows=[{"input":" q "+str(i),"output":"\\n<think>reason</think>\\nanswer "+str(i)+" ",
                   "conversations":[{"from":"user","value":" q "+str(i)},{"from":"assistant","value":"\\n<think>reason</think>\\nanswer "+str(i)+" "}],
                   "meta":{"teacher_model":"deepseek"}} for i in range(8)]
            source.write_bytes(b"".join(json.dumps(row,ensure_ascii=False).encode()+b"\n" for row in rows))
            before=source.read_bytes()
            args=dict(repo=repo,revision=rev,source_file=file,expected_sha=public.file_sha(source))
            public.sargedev_offsets.cache_clear()
            self.assertEqual([x["original"] for x in public.read_native_teacher_pairs(source,start=3,limit=2,**args)],rows[3:5])
            hits=public.sargedev_offsets.cache_info().hits
            self.assertEqual([x["original"] for x in public.read_native_teacher_pairs(source,indices=[7,1,4],**args)],[rows[i] for i in (1,4,7)])
            self.assertEqual(public.sargedev_offsets.cache_info().hits,hits+1)
            self.assertEqual(source.read_bytes(),before)
            source.write_bytes(before+b"\n")
            with self.assertRaisesRegex(LearningAssetContractError,"SOURCE_HASH_MISMATCH"):
                public.read_native_teacher_pairs(source,**args)

    def test_existing_kb_indexes_locator_not_teacher_answer(self):
        import learning_asset_store as store
        with tempfile.TemporaryDirectory() as d:
            root=pathlib.Path(d)/"G-ACE-KB"
            (root/"data").mkdir(parents=True)
            repo,(rev,file)=next(iter(public.NATIVE_TEACHER_SOURCES.items()))
            source=root.parent/"deep-qwen-public-datasets"/repo/rev/file
            source.parent.mkdir(parents=True)
            original={"user":"  exact question  ","assistant":"\n<think>reasoning</think>\nanswer  ","model":"deepseek-v4"}
            with source.open("w",encoding="utf-8",newline="") as f:
                w=csv.DictWriter(f,fieldnames=list(original));w.writeheader();w.writerow(original)
            before=source.read_bytes()
            kwargs=dict(repo=repo,revision=rev,source_file=file,expected_sha=public.file_sha(source))
            registered=public.register_native_teacher_range(root,source,**kwargs)
            aid=registered["asset_ids"][0]
            stored=store.get_candidate(root,aid,include_local_review_payload=True)
            pointer=stored["local_review_only"]
            self.assertNotIn(original["assistant"],json.dumps(pointer))
            self.assertEqual(pointer["instruction"],original["user"])
            native=public.read_native_registered_pairs(root,{aid:pointer})[aid]
            self.assertEqual(native["original"],original)
            review=store.get_original_review_batch(root,[aid])[0]
            self.assertEqual(review["review_input"]["instruction"],original["user"])
            self.assertEqual(review["review_input"]["context"],"")
            row={"provenance":"public_teacher_original_verified","record_kind":"NATIVE_TEACHER_PAIR",
                 "native_source":native["source_locator"],"teacher_model":original["model"],
                 "messages":native["payload"]["messages"],"assistant_targets":[1]}
            row["prompt_digest"]=store.sha(store._dump(row["messages"][:1]).encode())
            row["output_digest"]=store.sha(store._dump(row["messages"][1:]).encode())
            store._bind_native_teacher_formal_row(stored,row,native)
            model="Qwen/Qwen3.5-4B"
            binding=store.rights_readback_binding(stored["metadata"],purpose="local_learning",target_model=model)
            context={"source_binding":binding,"dataset_version":"native-v1","rights_decision_ref":"fixture"}
            projected=store.project_native_teacher_formal_row(stored,context,
                {"purpose":"G3","base_revision":"a"*40,"tokenizer_sha256":"b"*64,"template_sha256":"c"*64},
                {"evidence_sha256":"d"*64},native)
            self.assertEqual(projected["messages"],row["messages"])
            self.assertEqual(projected["teacher_model"],original["model"])
            store._bind_native_teacher_formal_row(stored,projected,native)
            with self.assertRaisesRegex(LearningAssetContractError,"ORIGINAL_BINDING"):
                store._bind_native_teacher_formal_row(stored,{**row,"messages":[row["messages"][0],{"role":"assistant","content":"short"}]},native)
            self.assertEqual(source.read_bytes(),before)
            catalog=store.read_native_training_catalog(root)
            self.assertEqual(catalog,[{"asset_id":aid,"source":native["source_locator"],
                                       "teacher_model":original["model"]}])
            import time
            def read_rights(binding):
                return {"schema":"gace.rights-confirmation.v1","binding":binding,
                        "receipt_id":"fixture-external-right","owner_id":"fixture-rights-owner",
                        "evidence_sha256":"a"*64,"issued_at":int(time.time())-1,
                        "expires_at":int(time.time())+3600,"decision":"allowed",
                        "revocation_state":"not_revoked"}
            packet=store.read_teacher_case_input(root,target_model=model,asset_id=aid,
                review_sha256=review["review_sha256"],read_rights=read_rights)
            self.assertEqual(packet["teacher_reference"]["answer"],original["assistant"])
            self.assertEqual(packet["teacher_reference"]["source"],native["source_locator"])
            self.assertNotIn(original["assistant"],json.dumps(packet["source"],ensure_ascii=False))
            self.assertFalse(packet["paid_execution_authorized"])
            self.assertFalse(packet["training_execution_authorized"])

    def test_native_plan_covers_all_pairs_and_preserves_same_model_predecessors(self):
        import learning_asset_store as store
        catalog=[{"asset_id":"pair-"+str(i)} for i in range(5)]
        models=[{"target_model":m,"dev_holdout_digest":"a"*64,"memory_reservation_bytes":24*1024**3}
                for m in ("Qwen/Qwen3.5-4B","Qwen/Qwen2.5-Coder-7B-Instruct")]
        plan=store.build_native_training_plan(catalog,models,2)
        self.assertEqual(plan,store.build_native_training_plan(catalog,models,2))
        queue=plan["queue"]
        self.assertEqual(len(queue),6)
        for model in models:
            rows=[x for x in queue if x["target_model"]==model["target_model"]]
            self.assertEqual([aid for x in rows for aid in plan["asset_ids_by_version"][x["dataset_version"]]],
                             [x["asset_id"] for x in catalog])
            self.assertIsNone(rows[0]["previous_version"])
            self.assertEqual(rows[1]["previous_version"],rows[0]["dataset_version"])
        self.assertEqual(store.next_native_training([],lambda:queue),queue[0])
        self.assertEqual(store.next_native_training([queue[0]["dataset_version"]],lambda:queue),queue[1])
        broken=[dict(x) for x in queue];broken[1]["previous_version"]=None
        with self.assertRaisesRegex(LearningAssetContractError,"PREDECESSOR_INVALID"):
            store.next_native_training([],lambda:broken)

    def test_conflicting_representations_are_not_rewritten(self):
        row = {"input": "q", "output": "full answer", "conversations": [
            {"from": "user", "value": "q"}, {"from": "assistant", "value": "short"}],
            "meta": {"teacher_model": "deepseek"}}
        with self.assertRaisesRegex(LearningAssetContractError, "REPRESENTATION_CONFLICT"):
            public.native_teacher_payload("Jackrong/DeepSeek-V4-Distill-8000x", row)


if __name__ == "__main__":
    unittest.main()
