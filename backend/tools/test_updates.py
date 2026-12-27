import asyncio
import os
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from app import updates


class ReleaseChecks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, ASSETREALM_UPDATE_CHECK="1"))
        self.enterContext(patch.multiple(updates, _lock=asyncio.Lock(), _cached=None, _expires=0))
        self.get = self.enterContext(patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock))

    def respond(self, data, status=200):
        self.get.return_value = httpx.Response(
            status, json=data, request=httpx.Request("GET", updates.RELEASE_API)
        )

    async def test_stable_tags(self):
        with patch.object(updates, "__version__", "1.0.9"):
            for tag, newer in [("1.0.9", False), ("v1.0.8", False), ("v1.0.10", True), ("2.0.0", True)]:
                self.respond({"tag_name": tag})
                result = await updates._fetch()
                self.assertEqual(result.update_available, newer)
                self.assertEqual(result.latest_tag, tag)

    async def test_unpublished_and_invalid_tags(self):
        for data in [{"tag_name": "9.0.0", "prerelease": True}, {"tag_name": "9.0.0", "draft": True},
                     {"tag_name": "v9.0.0-rc.1"}, {"tag_name": "latest"}, {"tag_name": "../9.0.0"}]:
            self.respond(data)
            self.assertFalse((await updates._fetch()).update_available)
        self.respond({}, 404)
        self.assertEqual((await updates.check_version()).status, "no_release")

    async def test_shared_cache_and_refresh(self):
        self.respond({"tag_name": updates.__version__})
        results = await asyncio.gather(*(updates.check_version() for _ in range(10)))
        self.get.assert_awaited_once()
        self.assertFalse(any(r.update_available for r in results))
        self.assertEqual(results[0].check_after_seconds, updates.CHECK_INTERVAL)
        updates._expires = 0
        self.respond({"tag_name": "99.0.0"})
        self.assertTrue((await updates.check_version()).update_available)
        self.assertEqual(self.get.await_count, 2)

    async def test_network_failure(self):
        self.get.side_effect = httpx.ReadTimeout("offline")
        result = await updates.check_version()
        self.assertEqual(result.status, "unavailable")
        self.assertFalse(result.update_available)
        self.assertEqual(result.check_after_seconds, updates.RETRY_INTERVAL)
        await updates.check_version()
        self.get.assert_awaited_once()

    async def test_disabled(self):
        os.environ["ASSETREALM_UPDATE_CHECK"] = "0"
        result = await updates.check_version()
        self.assertEqual(result.status, "disabled")
        self.get.assert_not_awaited()
