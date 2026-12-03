import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from learning_asset_store import next_native_training
from learning_asset_contract import LearningAssetContractError


class NativeTrainingQueueTests(unittest.TestCase):
    def test_first_and_next_model_and_exhaustion(self):
        queue=[{"dataset_version":"native-first","target_model":"Qwen/Qwen3.5-4B",
                "dev_holdout_digest":"a"*64,"memory_reservation_bytes":24*1024**3},
               {"dataset_version":"native-coder","target_model":"Qwen/Qwen2.5-Coder-7B-Instruct",
                "dev_holdout_digest":"b"*64,"memory_reservation_bytes":32*1024**3}]
        self.assertEqual(next_native_training([],lambda:queue),queue[0])
        self.assertEqual(next_native_training(["native-first"],lambda:queue),queue[1])
        self.assertIsNone(next_native_training(["native-first","native-coder"],lambda:queue))
        with self.assertRaises(LearningAssetContractError):
            next_native_training([],lambda:queue+queue)
        with self.assertRaises(LearningAssetContractError):
            next_native_training([],lambda:[{**queue[0],"memory_reservation_bytes":34*1024**3}])

    def test_mutated_queue_rejected(self):
        queue=[{"dataset_version":"native-first","target_model":"Qwen/Qwen3.5-4B",
                "dev_holdout_digest":"a"*64,"memory_reservation_bytes":24*1024**3}]
        values=iter([queue,[]])
        with self.assertRaises(LearningAssetContractError):
            next_native_training([],lambda:next(values))
