"""Offline platform fixtures exercise real paging/upserts and manual API scope."""
from contextlib import asynccontextmanager
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException
from sqlalchemy import BigInteger, create_engine, select
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from app.api import api_router
from app.api.routes import orders
from app.mcp.catalog import build_catalog
from common.models.user import User
from common.models.xy_order import XYOrder
from common.services.order_service import OrderService


@compiles(BigInteger, "sqlite")
def bigint_sqlite(type_, compiler, **kw):
    return "INTEGER"


class Db:
    def __init__(self):
        self.engine = create_engine("sqlite://")
        XYOrder.__table__.create(self.engine)
        self.db = Session(self.engine, expire_on_commit=False)

    def add(self, row): self.db.add(row)
    def expunge(self, row): self.db.expunge(row)
    async def execute(self, *args, **kwargs): return self.db.execute(*args, **kwargs)
    async def commit(self): self.db.commit()
    async def rollback(self): self.db.rollback()


class FullOrderSyncTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = Db()
        self.account = SimpleNamespace(account_id="fixture-account", owner_id=1, cookie="fixture-cookie")
        self.service = OrderService(self.db)
        self.service._parse_sold_order_item = lambda item: item
        for i in range(60):
            self.db.add(XYOrder(owner_id=1, account_id=self.account.account_id, order_no=f"order-{i}",
                                status="shipped", quantity=1, delivery_content="saved-credential"))
        self.db.db.commit()
        self.pages = []

        async def fetch(cookie, page, **kwargs):
            self.pages.append(page)
            start = (page - 1) * 30
            return {"total_count":61, "next_page":False,
                    "items":[{"order_no":f"order-{i}", "status":"shipped", "quantity":1}
                             for i in range(start, min(start + 30, 61))]}

        self.service._fetch_sold_orders_page = fetch

    def tearDown(self):
        self.db.db.close()
        self.db.engine.dispose()

    async def sync(self, **kwargs):
        with patch("asyncio.sleep", new=AsyncMock()):
            return await self.service._fetch_xianyu_orders_impl(self.account, **kwargs)

    async def test_full_scan_reaches_missing_order_after_unchanged_pages_and_false_next(self):
        result = await self.sync(force_full_scan=True)
        self.assertEqual(self.pages, [1,2,3])
        self.assertTrue(result["scan_complete"])
        self.assertEqual((result["pages_fetched"],result["pages_expected"]), (3,3))
        self.assertEqual(result["new_inserted"], 1)
        self.assertEqual(self.db.db.scalar(select(XYOrder).where(XYOrder.order_no=="order-0")).delivery_content, "saved-credential")
        self.assertIsNotNone(self.db.db.scalar(select(XYOrder).where(XYOrder.order_no=="order-60")))
        again = await self.sync(force_full_scan=True)
        self.assertEqual(again["new_inserted"], 0)
        self.assertEqual(len(self.db.db.scalars(select(XYOrder)).all()), 61)

    async def test_scheduled_incremental_early_stop_is_preserved(self):
        result = await self.sync()
        self.assertEqual(self.pages, [1])
        self.assertEqual(result["scan_mode"], "incremental")
        self.assertEqual(result["new_inserted"], 0)

    async def test_explicit_page_limit_is_not_overridden(self):
        result = await self.sync(force_full_scan=True, max_pages=1)
        self.assertEqual(self.pages, [1])
        self.assertFalse(result["scan_complete"])
        self.assertEqual(result["pages_expected"], 3)

    async def test_empty_middle_page_reports_incomplete_without_deleting_history(self):
        fetch = self.service._fetch_sold_orders_page
        async def empty(cookie, page, **kwargs):
            result = await fetch(cookie,page,**kwargs)
            if page==2: result["items"]=[]
            return result
        self.service._fetch_sold_orders_page=empty
        result=await self.sync(force_full_scan=True)
        self.assertFalse(result["scan_complete"])
        self.assertTrue(result["errors"])
        self.assertEqual(len(self.db.db.scalars(select(XYOrder)).all()),60)

    async def test_page_failure_reports_partial_and_keeps_prior_commits(self):
        fetch=self.service._fetch_sold_orders_page
        async def broken(cookie,page,**kwargs):
            if page==2: raise RuntimeError("offline fixture failure")
            return await fetch(cookie,page,**kwargs)
        self.service._fetch_sold_orders_page=broken
        result=await self.sync(force_full_scan=True)
        self.assertFalse(result["scan_complete"])
        self.assertEqual(result["pages_fetched"],1)
        self.assertIn("第2页",result["errors"][0])

    async def test_parse_failure_is_not_a_complete_scan(self):
        self.service._parse_sold_order_item=lambda item: None
        result=await self.sync(force_full_scan=True)
        self.assertFalse(result["scan_complete"])
        self.assertEqual(result["failed"],61)

    async def test_empty_account_is_a_successful_empty_scan(self):
        self.service._fetch_sold_orders_page=AsyncMock(return_value={"total_count":0,"items":[],"next_page":False})
        result=await self.sync(force_full_scan=True)
        self.assertTrue(result["scan_complete"])
        self.assertEqual(result["total_fetched"],0)

    async def test_row_write_failure_is_partial_and_other_rows_survive_rollback(self):
        upsert=self.service._upsert_order
        async def fail_once(parsed,account,existing=None):
            if parsed['order_no']=='order-0':raise RuntimeError('offline row failure')
            return await upsert(parsed,account,existing)
        self.service._upsert_order=fail_once
        result=await self.sync(force_full_scan=True)
        self.assertFalse(result['scan_complete'])
        self.assertEqual(result['failed'],1)
        self.assertIsNotNone(self.db.db.scalar(select(XYOrder).where(XYOrder.order_no=='order-60')))

    async def test_refreshed_cookie_is_used_on_later_pages(self):
        fetch=self.service._fetch_sold_orders_page
        cookies=[]
        async def refreshed(cookie,page,**kwargs):
            cookies.append(cookie)
            result=await fetch(cookie,page,**kwargs)
            if page==1:result['cookies_str']='fresh-fixture-cookie'
            return result
        self.service._fetch_sold_orders_page=refreshed
        await self.sync(force_full_scan=True)
        self.assertEqual(cookies,['fixture-cookie','fresh-fixture-cookie','fresh-fixture-cookie'])

    async def test_full_scan_flag_survives_lock_and_redis_fallback(self):
        @asynccontextmanager
        async def lock(*args,**kwargs): yield SimpleNamespace(is_locked=True)
        self.service._fetch_xianyu_orders_impl=AsyncMock(return_value={"scan_complete":True})
        with patch("common.db.redis_client.distributed_lock",lock):
            await self.service.fetch_xianyu_orders(self.account,force_full_scan=True)
        self.service._fetch_xianyu_orders_impl.assert_awaited_once_with(self.account,"ALL",None,True)
        self.service._fetch_xianyu_orders_impl.reset_mock()
        with patch("common.db.redis_client.distributed_lock",side_effect=RuntimeError("offline redis")):
            await self.service.fetch_xianyu_orders(self.account,force_full_scan=True)
        self.service._fetch_xianyu_orders_impl.assert_awaited_once_with(self.account,"ALL",None,True)

    async def test_lock_occupied_is_not_reported_as_complete(self):
        @asynccontextmanager
        async def lock(*args,**kwargs): yield SimpleNamespace(is_locked=False)
        with patch("common.db.redis_client.distributed_lock",lock):
            result=await self.service.fetch_xianyu_orders(self.account,force_full_scan=True)
        self.assertFalse(result["scan_complete"])
        self.assertTrue(result["errors"])


class ManualOrderApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_manual_route_forces_full_scan_and_exposes_account_partial_results(self):
        account=SimpleNamespace(account_id="fixture",status="active")
        service=SimpleNamespace(fetch_xianyu_orders=AsyncMock(return_value={"scan_complete":False,"pages_fetched":1,"pages_expected":2,"errors":["page failure"],"failed":0}))
        accounts=SimpleNamespace(get_account_for_user=AsyncMock(return_value=account))
        request=orders.FetchXianyuOrdersRequest(cookie_id="fixture")
        with patch.object(orders,"resolve_owner_scope",return_value=(7,False)):
            result=await orders.fetch_xianyu_orders(request,SimpleNamespace(id=7),accounts,service)
        accounts.get_account_for_user.assert_awaited_once_with(7,"fixture")
        service.fetch_xianyu_orders.assert_awaited_once_with(account,force_full_scan=True)
        self.assertFalse(result["data"]["scan_complete"])
        self.assertEqual(result["data"]["account_results"][0]["pages_expected"],2)

    async def test_other_owner_cannot_sync_account(self):
        accounts=SimpleNamespace(get_account_for_user=AsyncMock(return_value=None))
        service=SimpleNamespace(fetch_xianyu_orders=AsyncMock())
        with patch.object(orders,"resolve_owner_scope",return_value=(7,False)):
            with self.assertRaises(HTTPException) as caught:
                await orders.fetch_xianyu_orders(orders.FetchXianyuOrdersRequest(cookie_id="foreign"),SimpleNamespace(id=7),accounts,service)
        self.assertEqual(caught.exception.status_code,404)
        service.fetch_xianyu_orders.assert_not_awaited()

    def test_mcp_retains_existing_read_scope_and_real_route(self):
        app=FastAPI();app.include_router(api_router,prefix="/api/v1")
        spec=build_catalog(app.routes)["orders_fetch_xianyu_orders"]
        self.assertEqual(spec.scope,"delivery:read")
        self.assertTrue(spec.readonly)
        self.assertIs(spec.route.endpoint,orders.fetch_xianyu_orders)
        self.assertIn("scan_complete",spec.description)
        self.assertNotIn("operation_id",spec.schema["properties"])


class PlatformOrderPageTests(unittest.IsolatedAsyncioTestCase):
    async def test_platform_next_page_boolean_and_legacy_strings(self):
        class Response:
            async def __aenter__(self):return self
            async def __aexit__(self,*args):return None
            async def json(self,**kwargs):return self.payload
        response=Response()
        class Http:
            async def __aenter__(self):return self
            async def __aexit__(self,*args):return None
            def post(self,*args,**kwargs):return response
        service=OrderService(SimpleNamespace())
        with patch('aiohttp.ClientSession',return_value=Http()), \
             patch('common.services.order_service.get_goofish_connector',return_value=None), \
             patch('common.utils.cookie_refresh.extract_cookies_from_response',return_value={}):
            for raw,expected in [(True,True),('true',True),('TRUE',True),('1',True),(1,True),
                                 (False,False),('false',False),('0',False),(0,False),(None,False)]:
                with self.subTest(raw=raw):
                    response.payload={'ret':['SUCCESS::offline'],'data':{'module':{'items':[], 'totalCount':'0','nextPage':raw}}}
                    result=await service._fetch_sold_orders_page('fixture-cookie',1)
                    self.assertIs(result['next_page'],expected)


if __name__=="__main__": unittest.main()
