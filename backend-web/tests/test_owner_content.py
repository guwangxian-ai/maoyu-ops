"""Public content must be owned locally and must never fetch upstream marketing."""
from __future__ import annotations

import unittest
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from fastapi import FastAPI
from app.api.deps import get_db_session
from app.api.routes import advertisements, announcements, popup_announcements
from common.models.advertisement import AdStatus, AdType


class OwnerContentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = FastAPI()
        self.db = AsyncMock()
        self.app.dependency_overrides[get_db_session] = lambda: self.db
        self.app.include_router(advertisements.router, prefix='/api/v1/advertisements')
        self.app.include_router(announcements.router, prefix='/api/v1/announcements')
        self.app.include_router(popup_announcements.router, prefix='/api/v1/popup-announcements')
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url='http://local.test')
        self.network = patch('aiohttp.ClientSession').start()
        self.addCleanup(patch.stopall)

    async def asyncTearDown(self):
        await self.client.aclose()
        self.network.assert_not_called()

    def rows(self, values):
        result = MagicMock()
        result.scalars.return_value.all.return_value = values
        self.db.execute.return_value = result

    async def test_empty_installation_has_no_ads_or_announcements(self):
        self.rows([])
        for headers in [{}, {'User-Agent': 'XianyuBackend-Remote/1.0'}]:
            for path, expected in [('advertisements', {'carousel': [], 'text': []}), ('announcements', {'items': []}), ('popup-announcements', {'items': []})]:
                with self.subTest(path=path, headers=headers):
                    response = await self.client.get('/api/v1/'+path+'/public', headers=headers)
                    self.assertEqual(response.status_code, 200)
                    self.assertTrue(response.json()['success'])
                    self.assertEqual(response.json()['data'], expected)

    async def test_owner_can_still_publish_both_ad_types(self):
        now = datetime(2026, 11, 17)
        common = dict(user_id=1, content='owner content', link='https://owner.invalid/', expire_date=date(2099, 1, 1), image_url=None, months=1, total_amount='0', status=AdStatus.APPROVED, created_at=now, updated_at=now)
        self.rows([SimpleNamespace(id=101, title='Owner banner', ad_type=AdType.CAROUSEL, **common), SimpleNamespace(id=102, title='Owner text', ad_type=AdType.TEXT, **common)])
        response = await self.client.get('/api/v1/advertisements/public')
        self.assertEqual(response.status_code, 200)
        data = response.json()['data']
        self.assertEqual([row['id'] for row in data['carousel']], [101])
        self.assertEqual([row['id'] for row in data['text']], [102])
        self.assertTrue(all(row['source']=='local' for group in data.values() for row in group))

    async def test_owner_announcements_keep_their_content_and_ids(self):
        now = datetime(2026, 11, 17)
        self.rows([SimpleNamespace(id=201, title='Owner notice', content='Maintenance window', created_at=now, updated_at=now)])
        response = await self.client.get('/api/v1/announcements/public')
        row = response.json()['data']['items'][0]
        self.assertEqual((row['id'], row['source'], row['content']), (201, 'local', 'Maintenance window'))

    async def test_owner_popup_keeps_its_enabled_state_and_link(self):
        now = datetime(2026, 11, 17)
        self.rows([SimpleNamespace(id=301, title='Owner popup', content='Owner message', link='/help', is_enabled=True, created_at=now, updated_at=now)])
        response = await self.client.get('/api/v1/popup-announcements/public')
        row = response.json()['data']['items'][0]
        self.assertEqual((row['id'], row['source'], row['link'], row['is_enabled']), (301, 'local', '/help', True))


if __name__ == '__main__':
    unittest.main()
