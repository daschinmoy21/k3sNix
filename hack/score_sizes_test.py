#!/usr/bin/env python3
"""python3 -I hack/score_sizes_test.py"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import score_sizes  # noqa: E402


class Compare(unittest.TestCase):
    # t needs a and b; one node holds a, another b, others both or neither.
    CLOSURES = {"t": {"a": 60, "b": 40}, "a": {"a": 60}, "b": {"b": 40}}

    def test_even_compression_keeps_the_order(self):
        pairs, reversed_, rescored = score_sizes.compare(self.CLOSURES, {"a": 30, "b": 20})
        self.assertEqual((pairs, reversed_, rescored), (8, 0, 0))  # t: 4 nodes; a and b: 2 each

    def test_uneven_compression_is_caught(self):
        # a is the larger NAR but the smaller download.
        _, reversed_, rescored = score_sizes.compare(self.CLOSURES, {"a": 5, "b": 40})
        self.assertEqual((reversed_, rescored), (1, 1))


if __name__ == "__main__":
    unittest.main()
