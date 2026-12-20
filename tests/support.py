import os
import tempfile
import unittest
from multiprocessing import get_context
from pathlib import Path
from unittest.mock import patch


class IsolatedTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = patch.dict(os.environ, AH_STATE_DIR=str(self.root))
        env.start()
        self.addCleanup(env.stop)

    def race(self, worker):
        ctx = get_context("spawn")
        barrier = ctx.Barrier(2, timeout=15)
        processes = [ctx.Process(target=worker, args=(barrier, i)) for i in range(2)]
        for p in processes:
            p.start()
        for p in processes:
            p.join(30)
            if p.is_alive():
                p.terminate()
                p.join()
        self.assertEqual([p.exitcode for p in processes], [0, 0])
