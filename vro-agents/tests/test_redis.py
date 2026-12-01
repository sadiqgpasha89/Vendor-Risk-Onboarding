"""Shared rate limiting against a real Redis. Set VRO_TEST_REDIS_URL, e.g. redis://localhost:6379/0."""
import os
import unittest
import uuid

from vro.security import RedisRateLimiter

URL = os.environ.get("VRO_TEST_REDIS_URL")


@unittest.skipUnless(URL, "set VRO_TEST_REDIS_URL to run Redis tests")
class SharedRateLimit(unittest.TestCase):
    def test_limit_is_shared_between_replicas(self):
        errors: list[int] = []
        a, b = (RedisRateLimiter(URL, errors=lambda: errors.append(1)) for _ in range(2))
        key = "test:" + uuid.uuid4().hex
        allowed = [(a if i % 2 else b).hit(key, 4)[0] for i in range(10)]
        self.assertEqual(errors, [])                      # the limiter fails open, so prove Redis really answered
        # a fixed window may roll over mid-test, which allows at most one more full window
        self.assertTrue(4 <= sum(allowed) <= 8, allowed)
        self.assertFalse(allowed[-1] and sum(allowed) == 10)


if __name__ == "__main__":
    unittest.main()
