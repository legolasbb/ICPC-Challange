import random
import unittest

from challenge_lab.toy import ToyInstance, brute_force_oracle, generate_instance, score_selection


class ToyTests(unittest.TestCase):
    def test_seed_is_reproducible_without_global_randomness(self) -> None:
        before = random.getstate()
        first = generate_instance(seed=42, size=5, count_limit=2)
        again = generate_instance(seed=42, size=5, count_limit=2)
        self.assertEqual(random.getstate(), before)
        self.assertEqual(first.values, (82, 15, 4, 95, 36))
        self.assertEqual(first.case_id, again.case_id)
        self.assertTrue(first.case_id.startswith("toy:"))
        different = generate_instance(seed=43, size=5, count_limit=2)
        self.assertNotEqual(first.case_id, different.case_id)

    def test_oracle_maximizes_score_and_breaks_ties_by_index(self) -> None:
        instance = ToyInstance((12, 150, 21, 150, 21), 3)
        indices = brute_force_oracle(instance)
        self.assertEqual(indices, (1, 2, 3))
        self.assertEqual(score_selection(instance, indices), 321)
        self.assertEqual(score_selection(instance, (3,)), 150)

    def test_oracle_handles_empty_selection(self) -> None:
        for instance in (ToyInstance((), 0), ToyInstance((1, 2), 0)):
            with self.subTest(instance=instance):
                self.assertEqual(brute_force_oracle(instance), ())
                self.assertEqual(score_selection(instance, ()), 0)

    def test_rejects_invalid_instances_and_selections(self) -> None:
        for values, limit in (((0,), 1), ((True,), 1), ((1,), -1), ((1,), 2)):
            with self.subTest(values=values, limit=limit), self.assertRaises(ValueError):
                ToyInstance(values, limit)

        instance = ToyInstance((1, 2, 3), 2)
        for indices in ((0, 0), (-1,), (3,), (True,), (0, 1, 2)):
            with self.subTest(indices=indices), self.assertRaises(ValueError):
                score_selection(instance, indices)

        with self.assertRaisesRegex(ValueError, "oracle supports at most"):
            brute_force_oracle(ToyInstance((1,) * 17, 1))
