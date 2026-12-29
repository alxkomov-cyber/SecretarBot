"""Тесты main: fail-closed доступ и тихие уведомления."""
import types
import unittest
from unittest import mock

import config
import main


def make_update(user_id):
    return types.SimpleNamespace(
        effective_user=types.SimpleNamespace(id=user_id),
        effective_chat=types.SimpleNamespace(id=user_id),
    )


class AccessTests(unittest.TestCase):
    def test_fail_closed_when_allowed_user_not_set(self):
        with mock.patch.object(config, "ALLOWED_USER_ID", None):
            self.assertFalse(main.is_allowed(make_update(123)))

    def test_allows_owner_only(self):
        with mock.patch.object(config, "ALLOWED_USER_ID", "123"):
            self.assertTrue(main.is_allowed(make_update(123)))
            self.assertFalse(main.is_allowed(make_update(456)))

    def test_denies_when_no_effective_user(self):
        update = types.SimpleNamespace(effective_user=None)
        with mock.patch.object(config, "ALLOWED_USER_ID", "123"):
            self.assertFalse(main.is_allowed(update))

    def test_denies_empty_allowed_user_string(self):
        with mock.patch.object(config, "ALLOWED_USER_ID", "   "):
            self.assertFalse(main.is_allowed(make_update(123)))


class NotificationTests(unittest.TestCase):
    def test_silent_notification_skipped_without_allowed_user(self):
        with mock.patch.object(config, "ALLOWED_USER_ID", None), \
             mock.patch.object(main.requests, "post") as post:
            main.send_silent_notification("test")
        post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
