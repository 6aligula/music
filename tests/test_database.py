import unittest

from app.database import (
    PostgresStore,
    hash_password,
    normalize_email,
    validate_new_password,
    verify_password,
)


class PasswordTests(unittest.TestCase):
    def test_store_exposes_only_atomic_authenticated_session_creation(self):
        self.assertFalse(hasattr(PostgresStore, "create_session"))

    def test_hashes_password_with_random_salt_and_verifies_it(self):
        first = hash_password("BailaConmigo-2026")
        second = hash_password("BailaConmigo-2026")

        self.assertNotEqual(first, second)
        self.assertTrue(verify_password("BailaConmigo-2026", first))
        self.assertFalse(verify_password("incorrecta", first))
        self.assertNotIn("BailaConmigo-2026", first)

    def test_normalizes_email_and_rejects_invalid_values(self):
        self.assertEqual(normalize_email("  Carlota@GMAIL.com "), "carlota@gmail.com")
        for value in ("", "sin-arroba", "a@b", "x" * 250 + "@example.com"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_email(value)

    def test_requires_a_reasonable_new_password(self):
        self.assertEqual(validate_new_password("BailaConmigo-2026"), "BailaConmigo-2026")
        for value in ("corta", " ", "x" * 129):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_new_password(value)


if __name__ == "__main__":
    unittest.main()
