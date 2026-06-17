"""Auth tests: env-secret loading with fail-fast, and constant-time bearer matching.
Pure over an injected env mapping — no real environment is touched."""

import unittest

from lease.auth import load_tokens, seat_for_token


class TestLoadTokens(unittest.TestCase):
    def test_parses_seat_token_pairs(self):
        tokens = load_tokens({"LEASE_TOKENS": "seat1:tok1,seat2:tok2"})
        # Mapping is token -> seat so a presented token resolves to its seat.
        self.assertEqual(tokens, {"tok1": "seat1", "tok2": "seat2"})

    def test_single_pair(self):
        self.assertEqual(load_tokens({"LEASE_TOKENS": "alpha:secretA"}), {"secretA": "alpha"})

    def test_tolerates_surrounding_whitespace(self):
        tokens = load_tokens({"LEASE_TOKENS": " seat1 : tok1 , seat2 : tok2 "})
        self.assertEqual(tokens, {"tok1": "seat1", "tok2": "seat2"})

    def test_missing_env_secret_aborts_startup(self):
        # Absent variable must raise (fail-fast), never silently default to {}.
        with self.assertRaises(RuntimeError):
            load_tokens({})

    def test_empty_env_secret_aborts_startup(self):
        with self.assertRaises(RuntimeError):
            load_tokens({"LEASE_TOKENS": ""})

    def test_whitespace_only_aborts_startup(self):
        with self.assertRaises(RuntimeError):
            load_tokens({"LEASE_TOKENS": "   "})

    def test_malformed_pairs_yielding_nothing_aborts(self):
        # No colon -> no valid pair -> nothing to authenticate -> fail-fast.
        with self.assertRaises(RuntimeError):
            load_tokens({"LEASE_TOKENS": "noseparator"})


class TestSeatForToken(unittest.TestCase):
    def setUp(self):
        self.tokens = {"tok1": "seat1", "tok2": "seat2"}

    def test_valid_token_returns_seat(self):
        self.assertEqual(seat_for_token(self.tokens, "tok1"), "seat1")
        self.assertEqual(seat_for_token(self.tokens, "tok2"), "seat2")

    def test_unknown_token_returns_none(self):
        self.assertIsNone(seat_for_token(self.tokens, "nope"))

    def test_blank_token_returns_none(self):
        self.assertIsNone(seat_for_token(self.tokens, ""))

    def test_none_token_returns_none(self):
        self.assertIsNone(seat_for_token(self.tokens, None))

    def test_no_partial_or_prefix_match(self):
        # A token that is a prefix/substring of a real one must not authenticate.
        self.assertIsNone(seat_for_token(self.tokens, "tok"))
        self.assertIsNone(seat_for_token(self.tokens, "tok11"))


if __name__ == "__main__":
    unittest.main()
